"""LiteLLM OpenAI-compatible model gateway, bounded tool loop, and JSON output parsing."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import BaseModel

from vibefab.config import GuardrailsConfig, RoleModelConfig
from vibefab.coordination import (
    ResumeCheckpointBox,
    check_pause_or_cancel,
    get_current_execution_control,
    run_execution_control,
)
from vibefab.models import RoleName, TokenUsage
from vibefab.safety import CostBudgetTracker
from vibefab.tools import WorkspaceToolbox

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], None]
StreamTokenRateCallback = Callable[[float, int, float], None]


def _emit_progress(
    on_event: ProgressCallback | None,
    event_type: str,
    **payload: Any,
) -> None:
    if on_event is None:
        return
    try:
        on_event(
            {
                "type": event_type,
                "timestamp": datetime.now(UTC).isoformat(),
                **payload,
            }
        )
    except Exception:  # noqa: BLE001
        logger.debug("Ignoring progress callback error for %s", event_type, exc_info=True)


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _estimate_delta_tokens(text: str) -> int:
    """Estimate token count for a single streamed text delta."""
    if not text:
        return 0
    return max(1, (len(text) + 2) // 4)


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
    finish_reason: str = ""
    generation_seconds: float = 0.0
    peak_tokens_per_second: float = 0.0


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


def _extract_token_usage(
    usage_obj: Any,
    *,
    raw_response: Any = None,
    api_base: str | None = None,
) -> TokenUsage:
    prompt_tokens = int(_get_field(usage_obj, "prompt_tokens", 0) or 0)
    completion_tokens = int(_get_field(usage_obj, "completion_tokens", 0) or 0)
    cached_tokens = 0
    details = _get_field(usage_obj, "prompt_tokens_details", None)
    if details is not None:
        cached_tokens = int(_get_field(details, "cached_tokens", 0) or 0)
    else:
        cache_hit = _get_field(usage_obj, "prompt_cache_hit_tokens", None)
        if cache_hit is not None:
            cached_tokens = int(cache_hit or 0)

    cost = _estimate_cost_usd(
        raw_response=raw_response,
        api_base=api_base,
    )
    return TokenUsage(
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
        estimated_cost_usd=cost,
    )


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

    @staticmethod
    def _build_kwargs(
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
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
        return kwargs

    def complete(
        self,
        role: RoleName,
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        import litellm

        litellm.suppress_debug_info = True
        kwargs = self._build_kwargs(model_config, messages, tools)

        t0 = time.monotonic()
        response = litellm.completion(**kwargs)
        elapsed = max(0.0, time.monotonic() - t0)
        choice = response.choices[0]
        message = choice.message

        content = getattr(message, "content", None) or ""
        reasoning = getattr(message, "reasoning_content", None) or ""
        finish_reason = str(getattr(choice, "finish_reason", None) or "")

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

        usage = _extract_token_usage(
            getattr(response, "usage", None),
            raw_response=response,
            api_base=model_config.api_base,
        )
        return LLMResponse(
            content=content,
            tool_calls=parsed_calls,
            usage=usage,
            reasoning_content=reasoning,
            finish_reason=finish_reason,
            generation_seconds=round(elapsed, 3),
        )

    def complete_stream(
        self,
        role: RoleName,
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_token_rate: StreamTokenRateCallback | None = None,
    ) -> LLMResponse:
        """Stream a completion to emit live tok/s updates, falling back cleanly if unsupported."""
        import litellm

        litellm.suppress_debug_info = True
        base_kwargs = self._build_kwargs(model_config, messages, tools)

        t_start = time.monotonic()
        stream: Any = None
        try:
            stream = litellm.completion(
                **base_kwargs,
                stream=True,
                stream_options={"include_usage": True},
            )
        except Exception:  # noqa: BLE001
            try:
                stream = litellm.completion(**base_kwargs, stream=True)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "Streaming completion unavailable for %s; falling back to non-streaming",
                    model_config.model,
                    exc_info=True,
                )
                return self.complete(
                    role=role,
                    model_config=model_config,
                    messages=messages,
                    tools=tools,
                )

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_acc: dict[int, dict[str, Any]] = {}
        finish_reason = ""
        final_usage_obj: Any = None
        raw_last_chunk: Any = None

        t_first_token: float | None = None
        last_emit_at = 0.0
        streamed_tokens = 0
        stream_chunks = 0
        max_chunk_tokens = 0
        peak_live_tps = 0.0
        rate_window: deque[tuple[float, int]] = deque()
        received_any_chunk = False

        try:
            for chunk in stream:
                received_any_chunk = True
                raw_last_chunk = chunk
                now = time.monotonic()

                chunk_usage = _get_field(chunk, "usage", None)
                if chunk_usage is not None:
                    final_usage_obj = chunk_usage

                choices = _get_field(chunk, "choices", None) or []
                delta_tokens = 0
                if choices:
                    choice0 = choices[0]
                    chunk_finish = _get_field(choice0, "finish_reason", None)
                    if chunk_finish:
                        finish_reason = str(chunk_finish)
                    delta = _get_field(choice0, "delta", None)
                    if delta is not None:
                        c_part = _get_field(delta, "content", None)
                        if isinstance(c_part, str) and c_part:
                            content_parts.append(c_part)
                            delta_tokens += _estimate_delta_tokens(c_part)

                        r_part = _get_field(delta, "reasoning_content", None)
                        if isinstance(r_part, str) and r_part:
                            reasoning_parts.append(r_part)
                            delta_tokens += _estimate_delta_tokens(r_part)

                        raw_tcs = _get_field(delta, "tool_calls", None) or []
                        for tc_delta in raw_tcs:
                            tc_idx = int(_get_field(tc_delta, "index", 0) or 0)
                            entry = tool_calls_acc.setdefault(
                                tc_idx,
                                {"id": "", "name": "", "arguments_parts": []},
                            )
                            tc_id = _get_field(tc_delta, "id", None)
                            if tc_id:
                                entry["id"] = str(tc_id)
                            fn = _get_field(tc_delta, "function", None)
                            if fn is not None:
                                fn_name = _get_field(fn, "name", None)
                                if isinstance(fn_name, str) and fn_name:
                                    entry["name"] += fn_name
                                    delta_tokens += _estimate_delta_tokens(fn_name)
                                fn_args = _get_field(fn, "arguments", None)
                                if isinstance(fn_args, str) and fn_args:
                                    entry["arguments_parts"].append(fn_args)
                                    delta_tokens += _estimate_delta_tokens(fn_args)

                if delta_tokens > 0:
                    if t_first_token is None:
                        t_first_token = now
                        last_emit_at = now
                    streamed_tokens += delta_tokens
                    stream_chunks += 1
                    if delta_tokens > max_chunk_tokens:
                        max_chunk_tokens = delta_tokens
                    rate_window.append((now, delta_tokens))
                    cutoff = now - 2.5
                    while rate_window and rate_window[0][0] < cutoff:
                        rate_window.popleft()

                    gen_elapsed = now - t_first_token
                    if (
                        on_token_rate is not None
                        and gen_elapsed >= 0.25
                        and (now - last_emit_at) >= 0.35
                    ):
                        win_tokens = sum(t for _, t in rate_window)
                        win_max_chunk = max((t for _, t in rate_window), default=0)
                        win_span = (now - rate_window[0][0]) if rate_window else 0.0
                        is_genuine_stream = (
                            len(rate_window) >= 4
                            and win_span >= 0.5
                            and win_tokens > 0
                            and win_max_chunk <= win_tokens * 0.5
                        )
                        if is_genuine_stream:
                            live_tps = round(win_tokens / win_span, 2)
                        elif stream_chunks >= 4 and max_chunk_tokens <= streamed_tokens * 0.5:
                            live_tps = round(streamed_tokens / gen_elapsed, 2)
                        else:
                            # Buffered server burst (e.g. Ollama tool-call dump): fall back to wall elapsed
                            wall_elapsed = max(0.05, now - t_start)
                            live_tps = round(streamed_tokens / wall_elapsed, 2)
                        if (
                            is_genuine_stream
                            and streamed_tokens >= 8
                            and gen_elapsed >= 0.5
                            and live_tps <= 2500.0
                            and live_tps > peak_live_tps
                        ):
                            peak_live_tps = live_tps
                        last_emit_at = now
                        try:
                            on_token_rate(live_tps, streamed_tokens, round(gen_elapsed, 2))
                        except Exception:  # noqa: BLE001
                            logger.debug("Ignoring stream token_rate callback error", exc_info=True)
        except Exception:  # noqa: BLE001
            if not received_any_chunk:
                logger.debug(
                    "Streaming failed before first chunk for %s; falling back to non-streaming",
                    model_config.model,
                    exc_info=True,
                )
                return self.complete(
                    role=role,
                    model_config=model_config,
                    messages=messages,
                    tools=tools,
                )
            raise

        t_end = time.monotonic()
        # Only use post-first-token span when tokens genuinely streamed across multiple chunks;
        # buffered tool-call dumps (e.g. Ollama emitting 5,000 JSON tokens in 1 chunk 50ms before
        # [DONE]) otherwise inflate tok/s to tens of thousands.
        streamed_genuinely = (
            t_first_token is not None
            and stream_chunks >= 4
            and streamed_tokens > 0
            and max_chunk_tokens <= streamed_tokens * 0.5
            and (t_end - t_first_token) >= 0.4
        )
        if streamed_genuinely and t_first_token is not None:
            gen_seconds = round(t_end - t_first_token, 3)
        else:
            gen_seconds = round(max(0.0, t_end - t_start), 3)

        parsed_calls: list[ToolCallRequest] = []
        for idx in sorted(tool_calls_acc.keys()):
            entry = tool_calls_acc[idx]
            name = str(entry["name"] or "")
            if not name:
                continue
            tc_id = str(entry["id"] or f"call_{idx}")
            arguments = "".join(entry["arguments_parts"]) or "{}"
            parsed_calls.append(ToolCallRequest(id=tc_id, name=name, arguments=arguments))

        usage = _extract_token_usage(
            final_usage_obj,
            raw_response=raw_last_chunk,
            api_base=model_config.api_base,
        )
        if usage.completion_tokens == 0 and streamed_tokens > 0:
            usage = usage.model_copy(update={"completion_tokens": streamed_tokens})

        return LLMResponse(
            content="".join(content_parts),
            tool_calls=parsed_calls,
            usage=usage,
            reasoning_content="".join(reasoning_parts),
            finish_reason=finish_reason,
            generation_seconds=gen_seconds,
            peak_tokens_per_second=round(peak_live_tps, 2),
        )



def _normalize_tool_sig(tool_name: str, arguments: dict[str, Any] | str) -> tuple[str, str]:
    """Normalize a tool call into a canonical signature for loop detection."""
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments, sort_keys=True)
    # Collapse whitespace and truncate long commands so minor cosmetic tweaks still match.
    collapsed = " ".join(raw.split())
    return (tool_name, collapsed[:140])


CompletionGate = Callable[[], str | None]


_COMPACTED_MARKER = "[compacted "
_COMPACT_ERROR_LINE_RE = re.compile(
    r"(?:^|\b)(?:error(?:\[E\d+\])?:|FAILED\b|SAFETY_ERROR:|ERROR:|panicked at|AssertionError|TypeError|SyntaxError|exit_code=[1-9])",
    re.IGNORECASE,
)


def _compact_older_tool_messages(
    messages: list[dict[str, Any]],
    *,
    keep_recent_tool_messages: int = 10,
    min_chars_to_compact: int = 600,
) -> tuple[int, int]:
    """Replace bulky older tool outputs with concise stubs preserving first, error, and last lines.

    Returns `(compacted_count, chars_saved)`. Leaves the most recent `keep_recent_tool_messages`
    tool outputs intact so active multi-file editing context is preserved without re-read thrashing.
    """
    tool_indices = [idx for idx, msg in enumerate(messages) if msg.get("role") == "tool"]
    if len(tool_indices) <= keep_recent_tool_messages:
        return 0, 0

    compactable = tool_indices[:-keep_recent_tool_messages]
    compacted = 0
    chars_saved = 0
    for idx in compactable:
        msg = messages[idx]
        content = str(msg.get("content") or "")
        if len(content) < min_chars_to_compact or _COMPACTED_MARKER in content:
            continue
        non_empty_lines = [ln.rstrip() for ln in content.splitlines() if ln.strip()]
        first_line = non_empty_lines[0][:140] if non_empty_lines else ""
        last_line = non_empty_lines[-1][:140] if len(non_empty_lines) > 1 else ""
        error_lines: list[str] = []
        for ln in non_empty_lines[1:-1]:
            if _COMPACT_ERROR_LINE_RE.search(ln):
                cleaned = ln.strip()[:140]
                if cleaned not in error_lines and cleaned != first_line and cleaned != last_line:
                    error_lines.append(cleaned)
                    if len(error_lines) >= 2:
                        break
        tool_name = str(msg.get("name") or "tool")
        stub_parts: list[str] = []
        if first_line:
            stub_parts.append(first_line)
        for err_ln in error_lines:
            stub_parts.append(f"  {err_ln}")
        stub_parts.append(
            f"... [compacted {len(content)} chars from earlier `{tool_name}` output to preserve "
            "context window; avoid re-reading entire files—only read a narrow line range if "
            "needed for your next edit]"
        )
        if last_line and last_line != first_line:
            stub_parts.append(last_line)
        stub = "\n".join(stub_parts)
        chars_saved += max(0, len(content) - len(stub))
        messages[idx] = {**msg, "content": stub}
        compacted += 1
    return compacted, chars_saved


def _resolve_context_compaction_threshold(
    model_config: RoleModelConfig,
    guardrails: GuardrailsConfig | None = None,
) -> int:
    """Return prompt-token threshold at which older tool results should be compacted.

    Defaults to 48,000 tokens (or `min(default_tokens, int(num_ctx * 0.65))` when `num_ctx` is
    configured), honoring explicit per-role `context_compaction_tokens` and
    `guardrails.default_context_compaction_tokens`.
    """
    if model_config.context_compaction_tokens is not None:
        return max(1000, int(model_config.context_compaction_tokens))

    default_tokens = (
        int(guardrails.default_context_compaction_tokens)
        if guardrails is not None
        else 48_000
    )
    raw_ctx = (model_config.extra_body or {}).get("num_ctx")
    if isinstance(raw_ctx, int) and raw_ctx >= 4096:
        return max(1000, min(default_tokens, int(raw_ctx * 0.65)))
    return max(1000, default_tokens)


_TRANSIENT_RETRY_DELAYS: tuple[float, ...] = (1.5, 3.0, 6.0)
_TOOL_PARSE_RETRY_TEMPERATURES: tuple[float, ...] = (0.2, 0.35, 0.5)

_NON_RETRYABLE_ERROR_NAMES: frozenset[str] = frozenset(
    {
        "AuthenticationError",
        "PermissionDeniedError",
        "NotFoundError",
        "ContextWindowExceededError",
        "ContentPolicyViolationError",
        "BudgetExceededError",
    }
)

_TRANSIENT_ERROR_NAMES: frozenset[str] = frozenset(
    {
        "MidStreamFallbackError",
        "APIConnectionError",
        "APITimeoutError",
        "Timeout",
        "InternalServerError",
        "ServiceUnavailableError",
        "BadGatewayError",
        "RateLimitError",
        "APIError",
        "RemoteProtocolError",
        "ReadError",
        "ReadTimeout",
        "ConnectError",
        "ConnectTimeout",
        "PoolTimeout",
        "ChunkedEncodingError",
        "IncompleteRead",
    }
)

_TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504, 520, 522, 524})
_NON_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({401, 403, 404, 422})


def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    """Walk `__cause__`, `__context__`, and LiteLLM `original_exception` safely."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen and len(chain) < 8:
        seen.add(id(cur))
        chain.append(cur)
        nxt = (
            getattr(cur, "original_exception", None)
            or cur.__cause__
            or cur.__context__
        )
        cur = nxt if isinstance(nxt, BaseException) else None
    return chain


def _is_tool_parse_glitch_message(msg_lower: str) -> bool:
    if "xml syntax error" in msg_lower:
        return True
    if any(
        needle in msg_lower
        for needle in (
            "error parsing tool call",
            "failed to parse tool call",
            "invalid tool call",
            "malformed tool call",
        )
    ):
        return True
    return "tool_call" in msg_lower and any(
        k in msg_lower for k in ("parse", "syntax", "unterminated", "malformed")
    )


def _classify_transient_llm_error(exc: Exception) -> tuple[bool, bool]:
    """Classify an LLM exception as `(is_retryable, is_tool_parse_glitch)`.

    Non-transient errors (auth, permissions, missing model, context overflow, budget caps)
    fail fast. Transient network/HTTP/mid-stream errors and provider-side XML/JSON tool-call
    parser glitches (e.g. Ollama's streaming XML parser aborting on a stray tag) are retried
    a bounded number of times before escalating.
    """
    chain = _iter_exception_chain(exc)
    combined_msg = " ".join(str(e) for e in chain).lower()
    is_tool_parse_glitch = _is_tool_parse_glitch_message(combined_msg)

    for item in chain:
        cls_name = type(item).__name__
        if cls_name in _NON_RETRYABLE_ERROR_NAMES:
            return False, False
        status = getattr(item, "status_code", None)
        if isinstance(status, int) and status in _NON_RETRYABLE_STATUS_CODES:
            return False, False

    if is_tool_parse_glitch:
        return True, True

    for item in chain:
        cls_name = type(item).__name__
        if cls_name in _TRANSIENT_ERROR_NAMES:
            return True, False
        if isinstance(item, (TimeoutError, ConnectionError)):
            return True, False
        status = getattr(item, "status_code", None)
        if isinstance(status, int) and status in _TRANSIENT_STATUS_CODES:
            return True, False

    if any(
        needle in combined_msg
        for needle in (
            "midstreamfallbackerror",
            "apiconnectionerror",
            "connection reset",
            "broken pipe",
            "server disconnected",
            "temporarily unavailable",
            "timed out",
            "502 bad gateway",
            "503 service unavailable",
            "504 gateway timeout",
            "overloaded",
        )
    ):
        return True, False

    return False, False


def _invoke_gateway(
    *,
    gateway: LLMGateway,
    role: RoleName,
    model_config: RoleModelConfig,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    budget: CostBudgetTracker,
    on_event: ProgressCallback | None,
    step: int,
    max_steps: int,
) -> LLMResponse:
    """Call `complete_stream` (when attached) or `complete`, with bounded transient-error retries."""
    stream_fn = getattr(gateway, "complete_stream", None)
    use_stream = on_event is not None and callable(stream_fn)
    max_retries = len(_TRANSIENT_RETRY_DELAYS)
    max_attempts = max_retries + 1

    def _on_rate(tps: float, streamed_tokens: int, gen_secs: float) -> None:
        if streamed_tokens >= 8 and gen_secs >= 0.4:
            budget.record_live_peak(tps)
        _emit_progress(
            on_event,
            "token_rate",
            role=role.value,
            step=step,
            max_steps=max_steps,
            model=model_config.model,
            tokens_per_second=tps,
            streamed_tokens=streamed_tokens,
            generation_seconds=gen_secs,
            throughput=budget.throughput.model_dump(),
        )

    attempt_config = model_config
    force_non_stream = False

    for attempt in range(max_attempts):
        try:
            if use_stream and not force_non_stream and callable(stream_fn):
                streamed: LLMResponse = stream_fn(
                    role=role,
                    model_config=attempt_config,
                    messages=messages,
                    tools=tools,
                    on_token_rate=_on_rate,
                )
                return streamed
            return gateway.complete(
                role=role,
                model_config=attempt_config,
                messages=messages,
                tools=tools,
            )
        except Exception as exc:  # noqa: BLE001
            retryable, is_tool_parse_glitch = _classify_transient_llm_error(exc)
            if not retryable or attempt >= max_retries:
                raise

            budget.check()
            delay = _TRANSIENT_RETRY_DELAYS[attempt]

            # If deterministic greedy decoding triggered a provider-side XML/JSON tool-call
            # syntax glitch, nudge temperature slightly so the model samples a clean call.
            if is_tool_parse_glitch:
                current_temp = (
                    attempt_config.temperature if attempt_config.temperature is not None else 0.0
                )
                bumped_temp = max(
                    current_temp,
                    _TOOL_PARSE_RETRY_TEMPERATURES[
                        min(attempt, len(_TOOL_PARSE_RETRY_TEMPERATURES) - 1)
                    ],
                )
                attempt_config = attempt_config.model_copy(update={"temperature": bumped_temp})

            # On the final retry after repeated streaming errors, fall back to non-streaming
            # in case the provider's streaming parser specifically is tripping.
            if use_stream and attempt == max_retries - 1:
                force_non_stream = True

            logger.warning(
                "[%s] transient LLM API error on step %d/%d (attempt %d/%d); retrying in %.1fs%s: %s",
                role.value,
                step,
                max_steps,
                attempt + 1,
                max_attempts,
                delay,
                (
                    f" [temp={attempt_config.temperature:.2f}, non-stream={force_non_stream}]"
                    if is_tool_parse_glitch or force_non_stream
                    else ""
                ),
                str(exc)[:240],
            )
            _emit_progress(
                on_event,
                "llm_retry",
                role=role.value,
                step=step,
                max_steps=max_steps,
                model=attempt_config.model,
                attempt=attempt + 1,
                max_attempts=max_attempts,
                backoff_seconds=delay,
                tool_parse_glitch=is_tool_parse_glitch,
                fallback_non_stream=force_non_stream,
                reason=str(exc)[:300],
            )
            if delay > 0:
                time.sleep(delay)

    raise RuntimeError("Unreachable: _invoke_gateway exhausted retries without raising")


def run_bounded_tool_loop(
    gateway: LLMGateway,
    role: RoleName,
    model_config: RoleModelConfig,
    system_prompt: str,
    user_prompt: str,
    budget: CostBudgetTracker,
    toolbox: WorkspaceToolbox | None = None,
    on_event: ProgressCallback | None = None,
    completion_gate: CompletionGate | None = None,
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
    consecutive_empty_turns = 0
    max_empty_turn_retries = 3
    last_prompt_tokens = 0
    can_edit_files = bool(
        toolbox is not None
        and role in {RoleName.BUILD, RoleName.DEVELOPER}
        and ({"edit_file", "write_file"} & set(toolbox.allowed_tools))
        and max_steps >= 16
    )
    last_file_mutation_count = getattr(toolbox, "file_mutation_count", 0) if toolbox is not None else 0
    steps_since_file_edit = 0
    last_progress_nudge_step = -100
    compact_token_threshold = _resolve_context_compaction_threshold(
        model_config,
        guardrails=budget.guardrails,
    )
    compact_char_threshold = compact_token_threshold * 4

    ctrl = get_current_execution_control()
    start_step = 0
    resume_phase = "before_turn"
    resume_pending_tools: list[ToolCallRequest] = []
    resume_pending_tool_index = 0
    resume_loop_detected = False
    resume_hard_block_duplicate = False
    resume_response_content = ""
    resume_nested_cp: dict[str, Any] | None = None

    if ctrl.resume_checkpoint is not None:
        saved_cp = ctrl.resume_checkpoint.consume(
            "tool_loop",
            role=role.value,
            build_step_id=ctrl.active_build_step_id,
        )
        if saved_cp is not None:
            saved_messages = saved_cp.get("messages")
            if isinstance(saved_messages, list) and saved_messages:
                messages = [dict(m) for m in saved_messages if isinstance(m, dict)]
            start_step = max(0, min(max_steps, int(saved_cp.get("step", 0))))
            raw_usage = saved_cp.get("role_usage")
            if isinstance(raw_usage, dict):
                with contextlib.suppress(Exception):
                    role_usage = TokenUsage.model_validate(raw_usage)
            last_content = str(saved_cp.get("last_content") or "")
            raw_sigs = saved_cp.get("recent_signatures")
            if isinstance(raw_sigs, list):
                recent_signatures = [
                    tuple((str(pair[0]), str(pair[1])) for pair in sig if isinstance(pair, (list, tuple)) and len(pair) == 2)
                    for sig in raw_sigs
                    if isinstance(sig, list)
                ]
            consecutive_empty_turns = max(0, int(saved_cp.get("consecutive_empty_turns", 0)))
            last_prompt_tokens = max(0, int(saved_cp.get("last_prompt_tokens", 0)))
            steps_since_file_edit = max(0, int(saved_cp.get("steps_since_file_edit", 0)))
            last_progress_nudge_step = int(saved_cp.get("last_progress_nudge_step", -100))
            resume_phase = str(saved_cp.get("phase") or "before_turn")
            resume_loop_detected = bool(saved_cp.get("loop_detected", False))
            resume_hard_block_duplicate = bool(saved_cp.get("hard_block_duplicate", False))
            resume_response_content = str(saved_cp.get("response_content") or last_content)
            raw_nested = saved_cp.get("nested_checkpoint")
            resume_nested_cp = dict(raw_nested) if isinstance(raw_nested, dict) else None
            raw_pending = saved_cp.get("pending_tool_calls")
            if isinstance(raw_pending, list):
                resume_pending_tools = [
                    ToolCallRequest(
                        id=str(item.get("id") or ""),
                        name=str(item.get("name") or ""),
                        arguments=item.get("arguments", {}),
                    )
                    for item in raw_pending
                    if isinstance(item, dict) and item.get("name")
                ]
            resume_pending_tool_index = max(0, int(saved_cp.get("pending_tool_index", 0)))
            logger.info(
                "[%s] resuming tool loop from durable pause checkpoint (phase=%s, step=%d/%d, messages=%d)",
                role.value,
                resume_phase,
                start_step + 1,
                max_steps,
                len(messages),
            )

    def _build_loop_checkpoint(
        *,
        phase: str,
        step_idx: int,
        pending_tools: list[ToolCallRequest] | None = None,
        pending_tool_index: int = 0,
        loop_detected_flag: bool = False,
        hard_block_dup_flag: bool = False,
        response_content: str = "",
        nested_checkpoint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "checkpoint_kind": "tool_loop",
            "role": role.value,
            "phase": phase,
            "step": int(step_idx),
            "messages": [dict(m) for m in messages],
            "role_usage": role_usage.model_dump(),
            "last_content": last_content,
            "recent_signatures": [
                [[a, b] for a, b in sig]
                for sig in recent_signatures[-8:]
            ],
            "consecutive_empty_turns": consecutive_empty_turns,
            "last_prompt_tokens": last_prompt_tokens,
            "steps_since_file_edit": steps_since_file_edit,
            "last_progress_nudge_step": last_progress_nudge_step,
        }
        if pending_tools is not None:
            payload["pending_tool_calls"] = [
                {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                for tc in pending_tools
            ]
            payload["pending_tool_index"] = int(pending_tool_index)
            payload["loop_detected"] = bool(loop_detected_flag)
            payload["hard_block_duplicate"] = bool(hard_block_dup_flag)
        if response_content:
            payload["response_content"] = response_content
        if nested_checkpoint is not None:
            payload["nested_checkpoint"] = dict(nested_checkpoint)
        return payload

    def _execute_tool_calls(
        *,
        step_idx: int,
        tool_calls: list[ToolCallRequest],
        start_idx: int,
        loop_detected_flag: bool,
        hard_block_dup_flag: bool,
    ) -> None:
        nonlocal last_file_mutation_count, steps_since_file_edit, last_progress_nudge_step
        assert toolbox is not None
        for idx in range(start_idx, len(tool_calls)):
            tc = tool_calls[idx]

            def _make_tool_cp(tool_index: int = idx) -> dict[str, Any]:
                return _build_loop_checkpoint(
                    phase="before_tool",
                    step_idx=step_idx,
                    pending_tools=tool_calls,
                    pending_tool_index=tool_index,
                    loop_detected_flag=loop_detected_flag,
                    hard_block_dup_flag=hard_block_dup_flag,
                )

            check_pause_or_cancel(
                stage=role.value,
                detail=(
                    f"Paused before tool {tc.name} "
                    f"({idx + 1}/{len(tool_calls)}, turn {step_idx + 1}/{max_steps})"
                ),
                budget=budget,
                turn_checkpoint_fn=_make_tool_cp,
            )
            args_preview = _format_tool_args_preview(tc.name, tc.arguments)
            _emit_progress(
                on_event,
                "tool_started",
                role=role.value,
                step=step_idx + 1,
                max_steps=max_steps,
                tool=tc.name,
                args_preview=args_preview,
                index=idx + 1,
                total_in_step=len(tool_calls),
            )
            tool_t0 = time.monotonic()
            hard_block_recon = (
                can_edit_files
                and last_file_mutation_count == 0
                and steps_since_file_edit >= 16
                and tc.name not in {"write_file", "edit_file", "delete_file"}
            )
            hard_block_focus_drift = (
                can_edit_files
                and last_file_mutation_count > 0
                and steps_since_file_edit >= 12
                and tc.name in {"read_file", "search_code", "list_files"}
            )
            if hard_block_dup_flag:
                logger.warning(
                    "[%s] blocking repeated duplicate tool call: %s", role.value, tc.name
                )
                tool_result = (
                    "ERROR [LOOP DETECTOR]: Blocked duplicate tool call because you already "
                    "ran this exact command/call multiple times. Do NOT repeat it again — "
                    "either edit the file directly, try a fundamentally different command, "
                    "or finalize your structured JSON output."
                )
            elif hard_block_recon:
                logger.warning(
                    "[%s] reconnaissance cap reached (%d steps with 0 edits); blocking non-edit tool %s",
                    role.value,
                    steps_since_file_edit,
                    tc.name,
                )
                tool_result = (
                    f"ERROR [RECONNAISSANCE CAP]: You have spent {steps_since_file_edit} "
                    "consecutive tool steps inspecting without making a single file edit. "
                    "Read-only inspection and shell exploration are paused until you apply "
                    "your first concrete `edit_file` or `write_file` change using the context "
                    "you already gathered. All tools unlock automatically after your first edit."
                )
            elif hard_block_focus_drift:
                logger.warning(
                    "[%s] focus guard reached (%d consecutive steps since last edit); blocking read-only tool %s",
                    role.value,
                    steps_since_file_edit,
                    tc.name,
                )
                tool_result = (
                    f"ERROR [FOCUS GUARD]: You have spent {steps_since_file_edit} "
                    "consecutive tool steps reading/searching without making a file edit. "
                    "Stop re-reading files — apply your next concrete `edit_file` or "
                    "`write_file` change (or run your verification command / finalize JSON "
                    "if edits are already complete). Read tools unlock after your next edit."
                )
            else:
                tool_result = toolbox.execute(tc.name, tc.arguments)
                if loop_detected_flag and idx == len(tool_calls) - 1:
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
            if idx == len(tool_calls) - 1 and can_edit_files:
                cur_file_mutations = getattr(toolbox, "file_mutation_count", 0)
                if cur_file_mutations > last_file_mutation_count:
                    last_file_mutation_count = cur_file_mutations
                    steps_since_file_edit = 0
                else:
                    steps_since_file_edit += 1
                    if (
                        steps_since_file_edit >= 12
                        and (step_idx - last_progress_nudge_step) >= 8
                    ):
                        last_progress_nudge_step = step_idx
                        logger.warning(
                            "[%s] %d consecutive tool steps without any file edit; injecting progress guard",
                            role.value,
                            steps_since_file_edit,
                        )
                        tool_result += (
                            f"\n\n[PROGRESS GUARD] You have spent {steps_since_file_edit} "
                            "consecutive tool steps inspecting without editing any files. "
                            "Stop re-reading files — apply your next concrete `edit_file` or "
                            "`write_file` change now, one file at a time."
                        )
            tool_elapsed = time.monotonic() - tool_t0
            first_line = tool_result.splitlines()[0][:120] if tool_result else ""
            _emit_progress(
                on_event,
                "tool_completed",
                role=role.value,
                step=step_idx + 1,
                max_steps=max_steps,
                tool=tc.name,
                args_preview=args_preview,
                elapsed_seconds=round(tool_elapsed, 2),
                ok=not tool_result.startswith("ERROR"),
                loop_warning=loop_detected_flag,
                blocked_loop=hard_block_dup_flag,
                output_preview=first_line,
            )
            logger.info("  -> tool %s(%s) => %s", tc.name, args_preview, first_line)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": tc.name,
                    "content": tool_result,
                }
            )

    def _run_completion_gate_with_checkpoints(
        *,
        step_idx: int,
        resp_content: str,
        nested_cp: dict[str, Any] | None = None,
    ) -> str | None:
        assert completion_gate is not None
        outer_saver = get_current_execution_control().checkpoint_saver

        def _nested_saver(
            parked_stage: str,
            parked_detail: str,
            inner_cp: dict[str, Any] | None,
        ) -> None:
            if outer_saver is None:
                return
            outer_saver(
                parked_stage,
                parked_detail,
                _build_loop_checkpoint(
                    phase="before_completion_gate",
                    step_idx=step_idx,
                    response_content=resp_content,
                    nested_checkpoint=inner_cp,
                ),
            )

        nested_box = ResumeCheckpointBox(nested_cp) if nested_cp is not None else None
        with run_execution_control(
            checkpoint_saver=_nested_saver if outer_saver is not None else None,
            resume_checkpoint=nested_box,
        ):
            return completion_gate()

    # If resumed mid-tool or mid-completion-gate from a server restart, finish that exact boundary first.
    if resume_phase == "before_tool" and toolbox is not None and resume_pending_tools:
        _execute_tool_calls(
            step_idx=start_step,
            tool_calls=resume_pending_tools,
            start_idx=resume_pending_tool_index,
            loop_detected_flag=resume_loop_detected,
            hard_block_dup_flag=resume_hard_block_duplicate,
        )
        start_step += 1
    elif resume_phase == "before_completion_gate":
        if completion_gate is not None and toolbox is not None:
            if resume_nested_cp is None:
                check_pause_or_cancel(
                    stage=role.value,
                    detail=f"Paused before local verification (turn {start_step + 1}/{max_steps})",
                    budget=budget,
                    turn_checkpoint_fn=lambda: _build_loop_checkpoint(
                        phase="before_completion_gate",
                        step_idx=start_step,
                        response_content=resume_response_content,
                    ),
                )
            gate_feedback = _run_completion_gate_with_checkpoints(
                step_idx=start_step,
                resp_content=resume_response_content,
                nested_cp=resume_nested_cp,
            )
            if gate_feedback:
                logger.info(
                    "[%s] completion gate rejected finish at resumed step %d/%d; continuing in-context",
                    role.value,
                    start_step + 1,
                    max_steps,
                )
                messages.append({"role": "assistant", "content": resume_response_content})
                messages.append({"role": "user", "content": gate_feedback})
                start_step += 1
            else:
                messages.append({"role": "assistant", "content": resume_response_content})
                return last_content, messages, role_usage
        else:
            messages.append({"role": "assistant", "content": resume_response_content})
            return last_content, messages, role_usage

    for step in range(start_step, max_steps):

        def _make_turn_cp(cur_step: int = step) -> dict[str, Any]:
            return _build_loop_checkpoint(phase="before_turn", step_idx=cur_step)

        check_pause_or_cancel(
            stage=role.value,
            detail=f"Paused before turn {step + 1}/{max_steps} ({role.value})",
            budget=budget,
            turn_checkpoint_fn=_make_turn_cp,
        )
        budget.check()
        # Compact bulky older tool results only when approaching the context ceiling so normal
        # turns preserve full KV-cache prefix hits while long Build loops never hit num_ctx.
        total_msg_chars = sum(len(str(m.get("content") or "")) for m in messages)
        if (
            toolbox is not None
            and (
                last_prompt_tokens >= compact_token_threshold
                or total_msg_chars >= compact_char_threshold
            )
        ):
            compacted_count, chars_saved = _compact_older_tool_messages(messages)
            if compacted_count > 0:
                logger.info(
                    "[%s] compacted %d older tool result(s) before step %d/%d "
                    "(saved %d chars; prev_prompt_tokens=%d)",
                    role.value,
                    compacted_count,
                    step + 1,
                    max_steps,
                    chars_saved,
                    last_prompt_tokens,
                )
                _emit_progress(
                    on_event,
                    "context_compacted",
                    role=role.value,
                    step=step + 1,
                    max_steps=max_steps,
                    compacted_messages=compacted_count,
                    chars_saved=chars_saved,
                    prev_prompt_tokens=last_prompt_tokens,
                )
                last_prompt_tokens = 0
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
        _emit_progress(
            on_event,
            "step_started",
            role=role.value,
            step=step + 1,
            max_steps=max_steps,
            model=model_config.model,
            is_final_turn=is_final_turn,
        )
        t0 = time.monotonic()
        response = _invoke_gateway(
            gateway=gateway,
            role=role,
            model_config=model_config,
            messages=messages,
            tools=active_tools,
            budget=budget,
            on_event=on_event,
            step=step + 1,
            max_steps=max_steps,
        )
        elapsed = time.monotonic() - t0
        role_usage = role_usage.add(response.usage)
        budget.record(response.usage)
        effective_gen = response.generation_seconds if response.generation_seconds > 0 else elapsed
        step_tps = budget.record_throughput(
            response.usage.completion_tokens,
            effective_gen,
            peak_tokens_per_second=response.peak_tokens_per_second,
        )
        last_content = response.content
        if response.usage.prompt_tokens > 0:
            last_prompt_tokens = response.usage.prompt_tokens
        _emit_progress(
            on_event,
            "step_completed",
            role=role.value,
            step=step + 1,
            max_steps=max_steps,
            model=model_config.model,
            elapsed_seconds=round(elapsed, 2),
            generation_seconds=round(effective_gen, 3),
            tokens_per_second=step_tps,
            throughput=budget.throughput.model_dump(),
            usage=response.usage.model_dump(),
            total_usage=budget.usage.model_dump(),
            tool_call_count=len(response.tool_calls),
            is_final_turn=is_final_turn,
        )

        if response.tool_calls and toolbox is not None and not is_final_turn:
            consecutive_empty_turns = 0
            tps_note = f", {step_tps:.1f} tok/s" if step_tps > 0 else ""
            logger.info(
                "[%s] step %d/%d (%.1fs, +%d tok%s): %d tool call(s)",
                role.value,
                step + 1,
                max_steps,
                elapsed,
                response.usage.total_tokens,
                tps_note,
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
            _execute_tool_calls(
                step_idx=step,
                tool_calls=response.tool_calls,
                start_idx=0,
                loop_detected_flag=loop_detected,
                hard_block_dup_flag=hard_block_duplicate,
            )
            continue

        # Thinking/reasoning models can exhaust `max_tokens` inside reasoning (leaving
        # empty visible content), get cut off mid-generation (`finish_reason="length"`),
        # or narrate their next edit ("Writing foo.rs:") without emitting a tool call
        # or JSON object. Recover in-context instead of mistaking that turn for a final exit.
        visible_content = _THINK_BLOCK_RE.sub("", response.content or "").strip()
        is_empty_turn = not visible_content
        is_truncated_length = (response.finish_reason or "").lower() == "length"
        is_narration_without_json = (
            toolbox is not None
            and bool(visible_content)
            and "{" not in visible_content
        )
        if (
            not response.tool_calls
            and (is_empty_turn or is_truncated_length or is_narration_without_json)
            and not is_final_turn
            and step < max_steps - 1
            and consecutive_empty_turns < max_empty_turn_retries
        ):
            consecutive_empty_turns += 1
            recovery_reason = (
                "empty"
                if is_empty_turn
                else ("truncated_length" if is_truncated_length else "narration_no_json")
            )
            logger.warning(
                "[%s] recoverable non-tool turn (%s) at step %d/%d "
                "(finish_reason=%s, visible_chars=%d, reasoning_chars=%d); "
                "injecting recovery nudge (%d/%d)",
                role.value,
                recovery_reason,
                step + 1,
                max_steps,
                response.finish_reason or "unknown",
                len(visible_content),
                len(response.reasoning_content or ""),
                consecutive_empty_turns,
                max_empty_turn_retries,
            )
            _emit_progress(
                on_event,
                "empty_turn_retry",
                role=role.value,
                step=step + 1,
                max_steps=max_steps,
                attempt=consecutive_empty_turns,
                max_attempts=max_empty_turn_retries,
                finish_reason=response.finish_reason,
                reason=recovery_reason,
            )
            messages.append(
                {
                    "role": "assistant",
                    "content": (
                        response.content
                        if (response.content or "").strip()
                        else "(response truncated before emitting a tool call or output)"
                    ),
                }
            )
            if recovery_reason == "empty":
                nudge_detail = (
                    "Your previous turn produced no tool calls and no visible output "
                    "(this typically happens when internal reasoning hits the max_tokens "
                    "output limit before emitting an action)."
                )
            elif recovery_reason == "truncated_length":
                nudge_detail = (
                    "Your previous turn was truncated at the max_tokens limit before "
                    "emitting a complete tool call or JSON response."
                )
            else:
                nudge_detail = (
                    "Your previous turn emitted prose narration without calling a tool "
                    "or returning a structured JSON object."
                )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"[Empty / Truncated Turn Recovery] {nudge_detail} "
                        "Keep your reasoning very brief and immediately emit a small, "
                        "incremental tool call (e.g., `write_file` or `edit_file` on one file "
                        "at a time — for large files, write a compact skeleton first and "
                        "expand it incrementally with `edit_file`) — or if all work is "
                        "already complete and verified, output ONLY your final JSON object."
                    ),
                }
            )
            continue

        consecutive_empty_turns = 0

        # Before allowing the role to exit early, run any completion gate (e.g. Developer
        # self-verification) while at least one tool turn + one final turn remain.
        if (
            completion_gate is not None
            and toolbox is not None
            and not is_final_turn
            and step < max_steps - 2
        ):

            def _make_gate_cp(
                cur_step: int = step,
                resp_text: str = response.content or "",
            ) -> dict[str, Any]:
                return _build_loop_checkpoint(
                    phase="before_completion_gate",
                    step_idx=cur_step,
                    response_content=resp_text,
                )

            check_pause_or_cancel(
                stage=role.value,
                detail=f"Paused before local verification (turn {step + 1}/{max_steps})",
                budget=budget,
                turn_checkpoint_fn=_make_gate_cp,
            )
            gate_feedback = _run_completion_gate_with_checkpoints(
                step_idx=step,
                resp_content=response.content or "",
            )
            if gate_feedback:
                logger.info(
                    "[%s] completion gate rejected finish at step %d/%d; continuing in-context",
                    role.value,
                    step + 1,
                    max_steps,
                )
                messages.append({"role": "assistant", "content": response.content or ""})
                messages.append({"role": "user", "content": gate_feedback})
                continue

        tps_note = f", {step_tps:.1f} tok/s" if step_tps > 0 else ""
        logger.info(
            "[%s] final turn step %d/%d (%.1fs, +%d tok%s)",
            role.value,
            step + 1,
            max_steps,
            elapsed,
            response.usage.total_tokens,
            tps_note,
        )
        messages.append({"role": "assistant", "content": response.content or ""})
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
    on_event: ProgressCallback | None = None,
    completion_gate: CompletionGate | None = None,
) -> tuple[TModel, list[dict[str, Any]], TokenUsage]:
    """Run a bounded tool loop and parse its structured output with a bounded JSON-repair retry."""
    ctrl = get_current_execution_control()
    resumed_repair_attempt: int | None = None
    saved_repair = (
        ctrl.resume_checkpoint.consume(
            "json_repair",
            role=role.value,
            build_step_id=ctrl.active_build_step_id,
        )
        if ctrl.resume_checkpoint is not None
        else None
    )

    if saved_repair is not None:
        raw = str(saved_repair.get("raw") or "")
        saved_msgs = saved_repair.get("messages")
        messages = (
            [dict(m) for m in saved_msgs if isinstance(m, dict)]
            if isinstance(saved_msgs, list)
            else []
        )
        raw_usage = saved_repair.get("role_usage")
        role_usage = TokenUsage()
        if isinstance(raw_usage, dict):
            with contextlib.suppress(Exception):
                role_usage = TokenUsage.model_validate(raw_usage)
        resumed_repair_attempt = max(0, int(saved_repair.get("attempt", 0)))
        logger.info(
            "[%s] resuming structured loop from JSON repair checkpoint (attempt %d/%d)",
            role.value,
            resumed_repair_attempt + 1,
            max_parse_retries,
        )
    else:
        raw, messages, role_usage = run_bounded_tool_loop(
            gateway=gateway,
            role=role,
            model_config=model_config,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            budget=budget,
            toolbox=toolbox,
            on_event=on_event,
            completion_gate=completion_gate,
        )

    def _run_repair_turn(attempt_idx: int) -> None:
        nonlocal raw, role_usage
        # Lower reasoning effort on JSON-repair turns so thinking models don't exhaust
        # max_tokens inside reasoning and return empty content a second time.
        repair_config = (
            model_config.model_copy(update={"reasoning_effort": "low"})
            if (model_config.reasoning_effort or "").lower() in {"medium", "high", "xhigh", "max"}
            else model_config
        )

        def _make_repair_cp(att: int = attempt_idx) -> dict[str, Any]:
            return {
                "checkpoint_kind": "json_repair",
                "role": role.value,
                "attempt": int(att),
                "raw": raw,
                "messages": [dict(m) for m in messages],
                "role_usage": role_usage.model_dump(),
            }

        check_pause_or_cancel(
            stage=role.value,
            detail=(
                f"Paused before JSON repair turn {attempt_idx + 1}/{max_parse_retries} "
                f"({role.value})"
            ),
            budget=budget,
            turn_checkpoint_fn=_make_repair_cp,
        )
        t0 = time.monotonic()
        response = _invoke_gateway(
            gateway=gateway,
            role=role,
            model_config=repair_config,
            messages=messages,
            tools=None,
            budget=budget,
            on_event=on_event,
            step=model_config.max_tool_steps,
            max_steps=model_config.max_tool_steps,
        )
        elapsed = time.monotonic() - t0
        role_usage = role_usage.add(response.usage)
        budget.record(response.usage)
        effective_gen = response.generation_seconds if response.generation_seconds > 0 else elapsed
        repair_tps = budget.record_throughput(
            response.usage.completion_tokens,
            effective_gen,
            peak_tokens_per_second=response.peak_tokens_per_second,
        )
        _emit_progress(
            on_event,
            "step_completed",
            role=role.value,
            step=model_config.max_tool_steps,
            max_steps=model_config.max_tool_steps,
            model=model_config.model,
            elapsed_seconds=round(elapsed, 2),
            generation_seconds=round(effective_gen, 3),
            tokens_per_second=repair_tps,
            throughput=budget.throughput.model_dump(),
            usage=response.usage.model_dump(),
            total_usage=budget.usage.model_dump(),
            tool_call_count=0,
            is_final_turn=True,
            is_json_repair=True,
        )
        raw = response.content
        messages.append({"role": "assistant", "content": raw})

    start_attempt = 0
    if resumed_repair_attempt is not None:
        _run_repair_turn(resumed_repair_attempt)
        start_attempt = resumed_repair_attempt + 1

    last_error: Exception | None = None
    for attempt in range(start_attempt, max_parse_retries + 1):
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
            _emit_progress(
                on_event,
                "json_repair_started",
                role=role.value,
                attempt=attempt + 1,
                max_attempts=max_parse_retries,
                model=model_config.model,
                error=str(exc)[:180],
            )
            empty_hint = (
                " Your previous turn was empty (likely truncated during long reasoning); "
                "skip extended thinking and emit the JSON immediately."
                if not (raw or "").strip()
                else ""
            )
            schema_keys = ", ".join(schema_cls.model_fields.keys())
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Your previous response could not be parsed as valid `{schema_cls.__name__}` JSON.\n"
                        f"Error: {exc}\n"
                        f"Required top-level JSON keys: {schema_keys}\n"
                        "Respond ONLY with a single valid JSON object matching the required schema "
                        f"(no prose or extra markdown outside the JSON).{empty_hint}"
                    ),
                }
            )
            _run_repair_turn(attempt)

    raise StructuredOutputParseError(f"Failed to parse {schema_cls.__name__}: {last_error}")


class StructuredOutputParseError(ValueError):
    """Raised when an LLM response cannot be parsed into the required structured schema."""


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

    if not text:
        raise StructuredOutputParseError(
            f"Failed to parse {schema_cls.__name__} JSON from model output: "
            "empty response (model emitted no visible text outside thinking tags)"
        )

    raise StructuredOutputParseError(
        f"Failed to parse {schema_cls.__name__} JSON from model output: {last_error}\n"
        f"Raw output preview: {text[:400]}"
    )
