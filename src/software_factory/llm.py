"""LiteLLM OpenAI-compatible model gateway, bounded tool loop, and JSON output parsing."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel

from software_factory.config import RoleModelConfig
from software_factory.models import RoleName, TokenUsage
from software_factory.safety import CostBudgetTracker
from software_factory.tools import WorkspaceToolbox

logger = logging.getLogger(__name__)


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
    raw_response: Any = None,
    api_base: str | None = None,
) -> float:
    # Local / custom OpenAI-compatible endpoints (Ollama, MLX, llama-server) have $0 cloud cost
    # and trigger noisy LiteLLM "Provider List" stdout messages when looked up in cloud pricing.
    if api_base:
        return 0.0
    try:
        import litellm

        if raw_response is not None:
            cost = litellm.completion_cost(completion_response=raw_response)
            if isinstance(cost, (int, float)) and cost >= 0:
                return round(float(cost), 6)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def _format_tool_args_preview(tool_name: str, arguments: dict[str, Any] | str) -> str:
    """Format concise, readable tool call arguments for live logs."""
    parsed: dict[str, Any] | None = None
    if isinstance(arguments, dict):
        parsed = arguments
    elif isinstance(arguments, str):
        try:
            loaded = json.loads(arguments)
            if isinstance(loaded, dict):
                parsed = loaded
        except json.JSONDecodeError:
            parsed = None

    if parsed is not None:
        if tool_name == "write_file" and "path" in parsed:
            size = len(str(parsed.get("content", "")))
            return f"path={parsed['path']!r}, {size} bytes"
        if tool_name == "edit_file" and "path" in parsed:
            return f"path={parsed['path']!r}"
        if tool_name == "read_file" and "path" in parsed:
            start = parsed.get("start_line")
            end = parsed.get("end_line")
            span = f" L{start}-{end}" if (start or end) else ""
            return f"path={parsed['path']!r}{span}"
        if tool_name == "run_command" and "command" in parsed:
            cmd = str(parsed["command"]).replace("\n", " ; ")
            return cmd if len(cmd) <= 120 else cmd[:117] + "..."

    preview = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return preview if len(preview) <= 120 else preview[:117] + "..."


class LiteLLMGateway:
    """Production LLM gateway backed by LiteLLM targeting a local AI server (OpenAI-compatible)."""

    def complete(
        self,
        role: RoleName,
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        import litellm

        litellm.suppress_debug_info = True

        kwargs: dict[str, Any] = {
            "model": model_config.model,
            "messages": messages,
            "max_tokens": model_config.max_tokens,
            "timeout": model_config.request_timeout_seconds,
        }
        if model_config.temperature is not None:
            kwargs["temperature"] = model_config.temperature
        if model_config.reasoning_effort:
            kwargs["reasoning_effort"] = model_config.reasoning_effort
        if model_config.extra_body:
            kwargs["extra_body"] = dict(model_config.extra_body)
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
            raw_response=response,
            api_base=model_config.api_base,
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


def _normalize_tool_sig(tool_name: str, arguments: dict[str, Any] | str) -> tuple[str, str]:
    """Normalize a tool call into a canonical signature for loop detection."""
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments, sort_keys=True)
    # Collapse whitespace and truncate long commands so minor cosmetic tweaks still match.
    collapsed = " ".join(raw.split())
    return (tool_name, collapsed[:140])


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
    recent_signatures: list[tuple[tuple[str, str], ...]] = []
    for step in range(max_steps):
        # On the final allowed turn, disable tools and tell the model explicitly to emit JSON.
        is_final_turn = toolbox is not None and step == max_steps - 1
        if is_final_turn and step > 0:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "[Final Turn Notice] Tool calls are now disabled. "
                        "Emit ONLY your final structured JSON response now."
                    ),
                }
            )
        active_tools = tool_schemas if (toolbox is not None and not is_final_turn) else None
        t0 = time.monotonic()
        response = gateway.complete(
            role=role,
            model_config=model_config,
            messages=messages,
            tools=active_tools,
        )
        elapsed = time.monotonic() - t0
        role_usage = role_usage.add(response.usage)
        budget.record(response.usage)
        last_content = response.content

        if response.tool_calls and toolbox is not None and not is_final_turn:
            logger.info(
                "[%s] step %d/%d (%.1fs, +%d tok): %d tool call(s)",
                role.value,
                step + 1,
                max_steps,
                elapsed,
                response.usage.total_tokens,
                len(response.tool_calls),
            )
            step_sig = tuple(
                _normalize_tool_sig(tc.name, tc.arguments) for tc in response.tool_calls
            )
            recent_signatures.append(step_sig)
            exact_repeat_count = sum(1 for sig in recent_signatures[-6:] if sig == step_sig)
            loop_detected = exact_repeat_count >= 3 or (
                len(recent_signatures) >= 4
                and recent_signatures[-1] == recent_signatures[-3]
                and recent_signatures[-2] == recent_signatures[-4]
            )
            hard_block_duplicate = exact_repeat_count >= 4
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
            for idx, tc in enumerate(response.tool_calls):
                args_preview = _format_tool_args_preview(tc.name, tc.arguments)
                if hard_block_duplicate:
                    logger.warning(
                        "[%s] blocking repeated duplicate tool call: %s", role.value, tc.name
                    )
                    tool_result = (
                        "ERROR [LOOP DETECTOR]: Blocked duplicate tool call because you already "
                        "ran this exact command/call multiple times. Do NOT repeat it again — "
                        "either edit the file directly, try a fundamentally different command, "
                        "or finalize your structured JSON output."
                    )
                else:
                    tool_result = toolbox.execute(tc.name, tc.arguments)
                    if loop_detected and idx == len(response.tool_calls) - 1:
                        logger.warning(
                            "[%s] loop detected on repeated tool call(s); injecting nudge",
                            role.value,
                        )
                        tool_result += (
                            "\n\n[LOOP DETECTOR WARNING] You have repeated the exact same tool call "
                            "pattern multiple times without making progress. Stop repeating it, "
                            "inspect whether a test script or side effect is reverting your files "
                            "(e.g., `git checkout -- .`), and try a different approach."
                        )
                first_line = tool_result.splitlines()[0][:120] if tool_result else ""
                logger.info("  -> tool %s(%s) => %s", tc.name, args_preview, first_line)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": tool_result,
                    }
                )
            continue

        logger.info(
            "[%s] final turn step %d/%d (%.1fs, +%d tok)",
            role.value,
            step + 1,
            max_steps,
            elapsed,
            response.usage.total_tokens,
        )
        messages.append({"role": "assistant", "content": response.content})
        break

    return last_content, messages, role_usage


def run_structured_role_loop[TModel: BaseModel](
    gateway: LLMGateway,
    role: RoleName,
    model_config: RoleModelConfig,
    system_prompt: str,
    user_prompt: str,
    budget: CostBudgetTracker,
    schema_cls: type[TModel],
    toolbox: WorkspaceToolbox | None = None,
    max_parse_retries: int = 1,
) -> tuple[TModel, list[dict[str, Any]], TokenUsage]:
    """Run a bounded tool loop and parse its structured output with a bounded JSON-repair retry."""
    raw, messages, role_usage = run_bounded_tool_loop(
        gateway=gateway,
        role=role,
        model_config=model_config,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        budget=budget,
        toolbox=toolbox,
    )

    last_error: Exception | None = None
    for attempt in range(max_parse_retries + 1):
        try:
            return parse_structured_output(raw, schema_cls), messages, role_usage
        except ValueError as exc:
            last_error = exc
            if attempt >= max_parse_retries:
                raise
            logger.warning(
                "[%s] structured JSON parse failed (%s); requesting repair turn %d/%d",
                role.value,
                exc,
                attempt + 1,
                max_parse_retries,
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Your previous response could not be parsed as valid `{schema_cls.__name__}` JSON.\n"
                        f"Error: {exc}\n"
                        "Respond ONLY with a single valid JSON object matching the required schema "
                        "(no prose or extra markdown outside the JSON)."
                    ),
                }
            )
            response = gateway.complete(
                role=role,
                model_config=model_config,
                messages=messages,
                tools=None,
            )
            role_usage = role_usage.add(response.usage)
            budget.record(response.usage)
            raw = response.content
            messages.append({"role": "assistant", "content": raw})

    raise ValueError(f"Failed to parse {schema_cls.__name__}: {last_error}")


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def parse_structured_output[TModel: BaseModel](raw_text: str, schema_cls: type[TModel]) -> TModel:
    """Extract and validate a Pydantic JSON payload from an LLM response."""
    text = _THINK_BLOCK_RE.sub("", raw_text).strip()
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
