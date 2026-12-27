"""LiteLLM OpenAI-compatible model gateway, bounded tool loop, and JSON output parsing."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel

from software_factory.config import RoleModelConfig
from software_factory.models import RoleName, TokenUsage
from software_factory.safety import CostBudgetTracker
from software_factory.tools import WorkspaceToolbox

# Approximate fallback USD/1M token pricing for DeepSeek if LiteLLM cost lookup is unavailable.
_FALLBACK_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}


@dataclass
class ToolCallRequest:
    """Normalized tool call emitted by an LLM response."""

    id: str
    name: str
    arguments: dict[str, Any] | str


@dataclass
class LLMResponse:
    """Normalized single-turn LLM completion result."""

    content: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)
    reasoning_content: str = ""


class LLMGateway(Protocol):
    """Protocol implemented by LiteLLMGateway and deterministic test/sandbox fakes."""

    def complete(
        self,
        role: RoleName,
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse: ...


def _estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    raw_response: Any = None,
) -> float:
    try:
        import litellm

        if raw_response is not None:
            cost = litellm.completion_cost(completion_response=raw_response)
            if isinstance(cost, (int, float)) and cost >= 0:
                return round(float(cost), 6)
    except Exception:  # noqa: BLE001
        pass

    lower = model.lower()
    for key, (in_rate, out_rate) in _FALLBACK_PRICING_PER_1M.items():
        if key in lower:
            cost = (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0
            return round(cost, 6)
    return 0.0


class LiteLLMGateway:
    """Production LLM gateway backed by LiteLLM (DeepSeek API today, Ollama/MLX/vLLM later)."""

    def complete(
        self,
        role: RoleName,
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        import litellm

        kwargs: dict[str, Any] = {
            "model": model_config.model,
            "messages": messages,
            "max_tokens": model_config.max_tokens,
        }
        if model_config.temperature is not None:
            kwargs["temperature"] = model_config.temperature
        if model_config.api_base:
            kwargs["api_base"] = model_config.api_base
        if model_config.api_key_env:
            env_key = os.environ.get(model_config.api_key_env)
            if env_key:
                kwargs["api_key"] = env_key
            elif model_config.api_base:
                # Local OpenAI-compatible endpoints (Ollama/MLX/llama-server) often require a dummy key.
                kwargs["api_key"] = "local-llm"
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        response = litellm.completion(**kwargs)
        choice = response.choices[0]
        message = choice.message

        content = getattr(message, "content", None) or ""
        reasoning = getattr(message, "reasoning_content", None) or ""

        raw_tool_calls = getattr(message, "tool_calls", None) or []
        parsed_calls: list[ToolCallRequest] = []
        for idx, tc in enumerate(raw_tool_calls):
            fn = getattr(tc, "function", None)
            if fn is None:
                continue
            tc_id = getattr(tc, "id", None) or f"call_{idx}"
            name = getattr(fn, "name", "") or ""
            arguments = getattr(fn, "arguments", "{}") or "{}"
            parsed_calls.append(ToolCallRequest(id=tc_id, name=name, arguments=arguments))

        usage_obj = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage_obj, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage_obj, "completion_tokens", 0) or 0)
        cached_tokens = 0
        details = getattr(usage_obj, "prompt_tokens_details", None)
        if details is not None:
            cached_tokens = int(getattr(details, "cached_tokens", 0) or 0)
        elif hasattr(usage_obj, "prompt_cache_hit_tokens"):
            cached_tokens = int(getattr(usage_obj, "prompt_cache_hit_tokens", 0) or 0)

        cost = _estimate_cost_usd(
            model_config.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            raw_response=response,
        )
        return LLMResponse(
            content=content,
            tool_calls=parsed_calls,
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                completion_tokens=completion_tokens,
                estimated_cost_usd=cost,
            ),
            reasoning_content=reasoning,
        )


def run_bounded_tool_loop(
    gateway: LLMGateway,
    role: RoleName,
    model_config: RoleModelConfig,
    system_prompt: str,
    user_prompt: str,
    budget: CostBudgetTracker,
    toolbox: WorkspaceToolbox | None = None,
) -> tuple[str, list[dict[str, Any]], TokenUsage]:
    """Execute a fresh-context role conversation with bounded tool steps and budget checks."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    tool_schemas = toolbox.schemas() if toolbox is not None else None
    role_usage = TokenUsage()
    max_steps = max(1, model_config.max_tool_steps)

    last_content = ""
    for step in range(max_steps):
        # On the final allowed turn, disable tools so the model must emit its final JSON verdict.
        active_tools = tool_schemas if (toolbox is not None and step < max_steps - 1) else None
        response = gateway.complete(
            role=role,
            model_config=model_config,
            messages=messages,
            tools=active_tools,
        )
        role_usage = role_usage.add(response.usage)
        budget.record(response.usage)
        last_content = response.content

        if response.tool_calls and toolbox is not None and step < max_steps - 1:
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": response.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": (
                                tc.arguments
                                if isinstance(tc.arguments, str)
                                else json.dumps(tc.arguments)
                            ),
                        },
                    }
                    for tc in response.tool_calls
                ],
            }
            messages.append(assistant_msg)
            for tc in response.tool_calls:
                tool_result = toolbox.execute(tc.name, tc.arguments)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": tool_result,
                    }
                )
            continue

        messages.append({"role": "assistant", "content": response.content})
        break

    return last_content, messages, role_usage


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def parse_structured_output[TModel: BaseModel](raw_text: str, schema_cls: type[TModel]) -> TModel:
    """Extract and validate a Pydantic JSON payload from an LLM response."""
    text = raw_text.strip()
    candidates: list[str] = []

    for match in _JSON_FENCE_RE.finditer(text):
        candidates.append(match.group(1))

    if text.startswith("{") and text.endswith("}"):
        candidates.append(text)

    # Also try locating the outermost `{ ... }` object if prose surrounds it.
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            data = json.loads(candidate)
            return schema_cls.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            last_error = exc

    raise ValueError(
        f"Failed to parse {schema_cls.__name__} JSON from model output: {last_error}\n"
        f"Raw output preview: {text[:400]}"
    )
