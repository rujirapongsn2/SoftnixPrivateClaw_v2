"""LiteLLM-backed provider with true token streaming and prompt caching."""

import asyncio
import re
import secrets
import string
from collections.abc import AsyncIterator
from typing import Any

import json_repair
from loguru import logger

from claw.providers.base import (
    ChatResult,
    LLMProvider,
    ProviderError,
    ProviderEvent,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    unlisted_tool_names,
)
from claw.providers.registry import apply_model_overrides, supports_prompt_caching

_ALNUM = string.ascii_letters + string.digits
_ALLOWED_MSG_KEYS = frozenset({"role", "content", "tool_calls", "tool_call_id", "name"})

# Degeneration guard: some models (seen with qwen builds) fall into a repetition
# loop and emit the same glyph until they hit max_tokens (e.g. "ณณณณ…"×3600),
# producing a garbage answer that also poisons the next turn's context. If a
# single character repeats this many times in a row we cut the stream off and
# drop the runaway tail. The bound is far above anything real prose produces
# (a markdown rule is ~3–80 chars), so normal output is never affected.
_MAX_CHAR_RUN = 300

# ---- text tool-call fallback -------------------------------------------------
# Some open models (gemma, some Qwen/Hermes builds) don't populate the OpenAI
# `tool_calls` field even when tools are advertised — they emit the call as a
# JSON blob in the text content (optionally fenced or wrapped in <tool_call>
# tags). Without normalization that JSON leaks to the user as the final answer
# and the tool never runs. We detect and convert those below.
_FENCE_OPEN_RE = re.compile(r"^```[a-zA-Z_]*\s*")
_FENCE_CLOSE_RE = re.compile(r"\s*```$")
_TOOLCALL_TAG_RE = re.compile(r"</?tool_call>", re.IGNORECASE)
# Markers that betray a text-encoded tool call within a leading JSON-ish blob.
_TOOL_MARKERS = ('"tool_calls"', '"name"', '"function"', '"arguments"', '"parameters"')
# How many chars to inspect before deciding a leading structured blob is a real
# answer (e.g. a JSON sample or fenced code) rather than a tool call.
_DECISION_WINDOW = 200


def _short_id() -> str:
    return "".join(secrets.choice(_ALNUM) for _ in range(9))


# Placeholder key _effective_credentials() substitutes for keyless local
# servers (see its docstring). Shared so callers that must reject it (e.g.
# _cloudflare_chat, which always needs a real bearer token) don't duplicate
# the literal and risk drifting out of sync with it.
_LOCAL_KEY_PLACEHOLDER = "sk-local"


# ---- Cloudflare AI (Workers AI / AI Gateway) --------------------------------
# Cloudflare's /accounts/{id}/ai/run endpoint doesn't speak the wire format
# LiteLLM/OpenAI clients expect: the request nests messages under `input`, the
# response wraps an OpenAI-shaped completion in a `{success, result, errors}`
# envelope, and `input.stream=true` doesn't actually stream (confirmed live
# against the real API with a throwaway diagnostic script, since removed: it
# returns HTTP 200 with an empty `result: {}`). So models under this prefix bypass
# litellm.acompletion entirely; see LiteLLMProvider._cloudflare_chat.
_CLOUDFLARE_PREFIX = "cloudflare/"

_ERROR_TYPE_RE = re.compile(r"['\"]error_type['\"]\s*:\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)
_UPSTREAM_PROVIDER_RE = re.compile(
    r"upstream error from\s+([^:\n,]+)",
    re.IGNORECASE,
)


def _exception_chain(exc: Exception) -> list[Exception]:
    """Return LiteLLM's wrapped exception chain without following cycles."""
    chain: list[Exception] = []
    current: Exception | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        chain.append(current)
        seen.add(id(current))
        nested = getattr(current, "original_exception", None) or current.__cause__
        current = nested if isinstance(nested, Exception) else None
    return chain


def _provider_error(exc: Exception, model: str, transport_stream_started: bool) -> ProviderError:
    """Preserve safe routing metadata that LiteLLM normally hides in str(exc)."""
    detail = str(exc)
    chain = _exception_chain(exc)
    for item in chain:
        is_pre_first_chunk = getattr(item, "is_pre_first_chunk", None)
        if is_pre_first_chunk is False:
            transport_stream_started = True
            break
    error_type: str | None = None
    error_types: list[str] = []
    status_code: int | None = None
    for item in chain:
        candidate = getattr(item, "error_type", None)
        if isinstance(candidate, str) and candidate:
            error_types.append(candidate.strip().lower())
        metadata = getattr(item, "metadata", None)
        if isinstance(metadata, dict) and isinstance(metadata.get("error_type"), str):
            error_types.append(metadata["error_type"].strip().lower())
    if error_types:
        error_type = (
            "provider_unavailable"
            if "provider_unavailable" in error_types
            else error_types[0]
        )
    if error_type is None:
        match = _ERROR_TYPE_RE.search(detail)
        if match:
            error_type = match.group(1).strip().lower()
    for item in chain:
        candidate = getattr(item, "status_code", None)
        if isinstance(candidate, int):
            status_code = candidate
            break
    if error_type is None and status_code in {502, 503, 504}:
        error_type = "provider_unavailable"
    upstream_match = _UPSTREAM_PROVIDER_RE.search(detail)
    upstream_provider = upstream_match.group(1).strip() if upstream_match else None
    lowered = detail.lower()
    retryable = bool(
        error_type == "provider_unavailable"
        or "upstream error from" in lowered
        or "h2 protocol error" in lowered
        or "error reading a body from connection" in lowered
        or "timeout" in lowered
        or "timed out" in lowered
        or status_code in {408, 500, 502, 503, 504}
    )
    return ProviderError(
        detail,
        error_type=error_type,
        gateway=model.split("/", 1)[0] if "/" in model else None,
        upstream_provider=upstream_provider,
        status_code=status_code,
        transport_stream_started=transport_stream_started,
        retryable=retryable,
    )


def _parse_cloudflare_base(api_base: str) -> tuple[str, str]:
    """Split the configured base URL from an optional ``?gateway=<id>`` query
    param. There's no dedicated "gateway id" column on the provider row, so
    the admin encodes it directly in the base URL; it defaults to "default"
    (Cloudflare's own example value) when omitted."""
    from urllib.parse import parse_qs, urlsplit, urlunsplit

    parts = urlsplit(api_base)
    gateway_id = (parse_qs(parts.query).get("gateway") or ["default"])[0] or "default"
    url = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    return url, gateway_id


def _cloudflare_error_detail(data: dict[str, Any]) -> str:
    errors = data.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict) and first.get("message"):
            return str(first["message"])
    return "Cloudflare AI request failed"


_MIME_EXT = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "webp": "webp", "gif": "gif"}


def _ext_from_mime(header: str) -> str:
    """'data:image/jpeg;base64' -> 'jpg'. Defaults to png."""
    m = re.search(r"image/([a-z0-9.+-]+)", header.lower())
    return _MIME_EXT.get(m.group(1), "png") if m else "png"


def _ext_from_url(url: str) -> str:
    """Guess an extension from a URL path. Clamped to the same known-image
    allowlist as _ext_from_mime — the URL is provider-controlled (including a
    user's own BYOK api_base), so an unrecognized extension (.svg, .htm) must
    never pass through unchanged: the workspace file-serving route renders
    files inline with no Content-Disposition, so echoing an arbitrary
    extension would let a malicious/compromised provider land a stored-XSS
    payload. Defaults to png like _ext_from_mime."""
    m = re.search(r"\.([a-z0-9]{3,4})(?:[?#]|$)", url.lower())
    return _MIME_EXT.get(m.group(1), "png") if m else "png"


def _image_part_url(img: Any) -> str:
    """Pull the url out of an MCP-style image content part, tolerating both
    dict and pydantic-object shapes (litellm's message.images entries)."""
    if isinstance(img, dict):
        iu = img.get("image_url") or {}
    else:
        iu = getattr(img, "image_url", None) or {}
    if isinstance(iu, dict):
        return iu.get("url") or ""
    return getattr(iu, "url", "") or ""


def _tool_names(tools: list[dict[str, Any]] | None) -> set[str]:
    names: set[str] = set()
    for t in tools or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            names.add(fn["name"])
    return names


def _hold_decision(prefix: str) -> bool | None:
    """Should streaming of `prefix` be withheld pending a tool-call check?

    Returns True (withhold — looks like a text tool call), False (stream — it's
    a normal answer), or None (undecided — need more tokens). Only leading
    structured blobs are ever held; prose streams immediately.
    """
    s = prefix.lstrip()
    if not s:
        return None
    low = s[:_DECISION_WINDOW].lower()
    structured = s[0] in "{[" or low.startswith("<tool_call") or s.startswith("```")
    if not structured:
        return False
    if any(m in low for m in _TOOL_MARKERS) or "tool_call" in low or "tool_code" in low:
        return True
    if len(s) >= _DECISION_WINDOW:
        return False  # structured but no tool markers in the window → real content
    return None


def _extract_text_tool_calls(content: str, valid_names: set[str]) -> list[ToolCall]:
    """Parse tool calls a non-native model encoded as text. [] if none valid.

    Guarded by `valid_names`: a call is only accepted when its name matches a
    real tool, so a legitimate JSON answer is never mistaken for a tool call.
    """
    if not content or not valid_names:
        return []
    text = _TOOLCALL_TAG_RE.sub("", content.strip()).strip()
    if text.startswith("```"):
        text = _FENCE_CLOSE_RE.sub("", _FENCE_OPEN_RE.sub("", text)).strip()
    if not text or text[0] not in "{[":
        return []
    try:
        parsed = json_repair.loads(text)
    except Exception:
        return []
    if isinstance(parsed, dict):
        raw = parsed["tool_calls"] if isinstance(parsed.get("tool_calls"), list) else [parsed]
    elif isinstance(parsed, list):
        raw = parsed
    else:
        return []
    calls: list[ToolCall] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = fn.get("name") or item.get("name")
        if not isinstance(name, str) or name not in valid_names:
            continue
        args = fn.get("arguments")
        if args is None:
            args = fn.get("parameters")
        if isinstance(args, str):
            args = json_repair.loads(args) if args.strip() else {}
        if not isinstance(args, dict):
            args = {}
        calls.append(ToolCall(id=_short_id(), name=name, arguments=args))
    return calls


class LiteLLMProvider(LLMProvider):
    def __init__(
        self,
        api_key: str = "",
        api_base: str = "",
        default_model: str = "anthropic/claude-sonnet-4-5",
    ):
        self.api_key = api_key or None
        self.api_base = api_base or None
        self.default_model = default_model

        import litellm

        litellm.suppress_debug_info = True
        litellm.drop_params = True

    def _effective_credentials(
        self, api_key: str | None, api_base: str | None
    ) -> tuple[str | None, str | None]:
        """Resolve the (api_key, api_base) pair to send for one call.

        A per-call ``api_base`` means the caller (AgentRuntime, from an
        admin-configured or BYOK DB provider row) is targeting a *specific*
        endpoint — commonly a self-hosted/local OpenAI-compatible server with
        no authentication at all. In that case the operator's env-configured
        default key (``self.api_key``, e.g. an Anthropic key for the default
        model) must never be sent to it: that would leak an unrelated secret
        to a third-party endpoint and can outright break local servers that
        reject an unexpected Authorization header. So when ``api_base`` is
        set and no ``api_key`` came with it, use a placeholder instead of
        falling back to the environment key — most OpenAI-compatible clients
        require *some* non-empty key to build the Authorization header even
        when the server itself doesn't check it.

        Only when the call has no per-call ``api_base`` (i.e. it's using this
        instance's own default endpoint) does the env-configured key/base
        apply as before.
        """
        if api_base:
            return api_key or _LOCAL_KEY_PLACEHOLDER, api_base
        return api_key or self.api_key, self.api_base

    # -- message preparation ------------------------------------------------

    @staticmethod
    def _sanitize(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Strip internal keys and normalize empty content (strict providers 400 on it)."""
        out: list[dict[str, Any]] = []
        for msg in messages:
            clean = {k: v for k, v in msg.items() if k in _ALLOWED_MSG_KEYS}
            content = clean.get("content")
            if clean.get("role") == "assistant":
                if not content:
                    clean["content"] = None if clean.get("tool_calls") else "(empty)"
            elif isinstance(content, str) and not content:
                clean["content"] = "(empty)"
            out.append(clean)
        return out

    @staticmethod
    def _apply_cache_control(
        messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
        """Cache the static prefix (tools + system) and the conversation tail."""

        def mark(msg: dict[str, Any]) -> dict[str, Any] | None:
            content = msg.get("content")
            if isinstance(content, str) and content:
                return {
                    **msg,
                    "content": [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}],
                }
            if isinstance(content, list) and content:
                new_content = list(content)
                new_content[-1] = {**new_content[-1], "cache_control": {"type": "ephemeral"}}
                return {**msg, "content": new_content}
            return None

        out = list(messages)
        for i, msg in enumerate(out):
            if msg.get("role") == "system":
                out[i] = mark(msg) or msg
                break
        for i in range(len(out) - 1, -1, -1):
            if out[i].get("role") == "system":
                continue
            marked = mark(out[i])
            if marked is not None:
                out[i] = marked
                break
        new_tools = tools
        if tools:
            new_tools = list(tools)
            new_tools[-1] = {**new_tools[-1], "cache_control": {"type": "ephemeral"}}
        return out, new_tools

    # -- streaming ----------------------------------------------------------

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.1,
        api_key: str | None = None,
        api_base: str | None = None,
    ) -> AsyncIterator[ProviderEvent]:
        model = model or self.default_model
        if model.startswith(_CLOUDFLARE_PREFIX):
            async for event in self._cloudflare_chat(
                messages, tools, model, max_tokens, temperature, api_key, api_base
            ):
                yield event
            return

        from litellm import acompletion

        if supports_prompt_caching(model):
            messages, tools = self._apply_cache_control(messages, tools)

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": self._sanitize(messages),
            "max_tokens": max(1, max_tokens),
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        apply_model_overrides(model, kwargs)
        effective_key, effective_base = self._effective_credentials(api_key, api_base)
        if effective_key:
            kwargs["api_key"] = effective_key
        if effective_base:
            kwargs["api_base"] = effective_base
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        valid_names = _tool_names(tools)
        if valid_names:
            valid_names |= unlisted_tool_names.get()
        content_parts: list[str] = []
        # Streaming gate for the text tool-call fallback: while a leading blob
        # might be a text-encoded tool call we withhold deltas (`hold`), only
        # flushing what's past `emit_len` once we're sure it's real content.
        hold: bool | None = None if valid_names else False
        emit_len = 0
        # index -> {"id": str, "name": str, "arguments": str}
        pending_tool_calls: dict[int, dict[str, str]] = {}
        finish_reason = "stop"
        usage: dict[str, int] = {}
        # Trailing single-char run tracker for the degeneration guard.
        run_char = ""
        run_len = 0
        truncated_repeat = False
        degenerate = False

        stream = None
        transport_stream_started = False
        try:
            from claw.jobs.provider import current_execution, foreground_accounting
            if current_execution.get() is not None or foreground_accounting.get() is not None:
                kwargs['num_retries'] = 0  # outer runtime retries each reserve their own usage
            stream = await acompletion(**kwargs)
            async for chunk in stream:
                transport_stream_started = True
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage:
                    usage = {
                        "prompt_tokens": getattr(chunk_usage, "prompt_tokens", 0) or 0,
                        "completion_tokens": getattr(chunk_usage, "completion_tokens", 0) or 0,
                    }
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                choice = choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue

                reasoning = getattr(delta, "reasoning_content", None)
                if reasoning:
                    yield ThinkingDelta(text=reasoning)
                text = getattr(delta, "content", None)
                if text:
                    content_parts.append(text)
                    full = "".join(content_parts)
                    if hold is None:
                        hold = _hold_decision(full)
                    if hold is False and len(full) > emit_len:
                        yield TextDelta(text=full[emit_len:])
                        emit_len = len(full)
                    # Track the trailing run of one character; a huge run means
                    # the model is stuck in a repetition loop — stop consuming.
                    for ch in text:
                        if ch == run_char:
                            run_len += 1
                        else:
                            run_char, run_len = ch, 1
                    if run_len >= _MAX_CHAR_RUN:
                        truncated_repeat = True
                        break
                for tc in getattr(delta, "tool_calls", None) or []:
                    index = getattr(tc, "index", 0) or 0
                    slot = pending_tool_calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if getattr(tc, "id", None):
                        slot["id"] = tc.id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"] += fn.name
                        if getattr(fn, "arguments", None):
                            slot["arguments"] += fn.arguments
        except Exception as exc:
            error = _provider_error(exc, model, transport_stream_started)
            logger.bind(
                model=model,
                gateway=error.gateway,
                upstream_provider=error.upstream_provider,
                error_type=error.error_type,
                status_code=error.status_code,
                transport_stream_started=error.transport_stream_started,
            ).warning("LLM provider stream failed")
            raise error from exc
        finally:
            # Every exit but a clean end-of-stream abandons the response
            # mid-flight: the turn's deadline cancels the `async for`, the
            # degeneration guard breaks out, or the caller stops consuming.
            # Without this the httpx connection is only released whenever the
            # generator is garbage-collected, so a burst of timed-out turns can
            # hold the pool open. litellm's aclose() is cancellation-shielded
            # and swallows its own errors, so it is safe here.
            close = getattr(stream, "aclose", None)
            if close is not None:
                try:
                    await close()
                except (Exception, asyncio.CancelledError):
                    logger.debug("Closing the {} stream failed; leaving it to GC", model)

        tool_calls: list[ToolCall] = []
        for index in sorted(pending_tool_calls):
            slot = pending_tool_calls[index]
            if not slot["name"]:
                continue
            args = json_repair.loads(slot["arguments"]) if slot["arguments"] else {}
            if not isinstance(args, dict):
                args = {}
            tool_calls.append(ToolCall(id=slot["id"] or _short_id(), name=slot["name"], arguments=args))

        full_content = "".join(content_parts)
        if truncated_repeat and run_char:
            # Drop the whole runaway tail so it doesn't persist in history or
            # bloat the next turn's context; keep the good prefix.
            full_content = full_content.rstrip(run_char)
            finish_reason = "length"
            degenerate = True
            logger.warning(
                "Cut a runaway repetition loop from {} (char {!r})", model, run_char
            )
        content: str | None = full_content or None
        # No native tool calls but a model may have encoded them as text — try
        # to recover so the tool actually runs instead of leaking JSON to the UI.
        if not tool_calls:
            text_calls = _extract_text_tool_calls(full_content, valid_names)
            if text_calls:
                logger.info("Recovered {} text-encoded tool call(s) from {}", len(text_calls), model)
                tool_calls = text_calls
                content = None  # consumed the JSON; it was withheld from streaming
                finish_reason = "tool_calls"
        # Flush any withheld text that turned out to be a genuine answer (or that
        # accompanies native tool calls) so the UI isn't left missing content.
        if content is not None and len(full_content) > emit_len:
            yield TextDelta(text=full_content[emit_len:])

        yield ChatResult(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            degenerate=degenerate,
        )

    async def _cloudflare_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        model: str,
        max_tokens: int,
        temperature: float,
        api_key: str | None,
        api_base: str | None,
    ) -> AsyncIterator[ProviderEvent]:
        import httpx

        effective_key, effective_base = self._effective_credentials(api_key, api_base)
        if not effective_base:
            raise ProviderError(
                "Cloudflare provider needs a base URL: "
                "https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/run"
            )
        if not effective_key or effective_key == _LOCAL_KEY_PLACEHOLDER:
            # Cloudflare always requires a real bearer token — sending the
            # keyless-local-server placeholder would silently 401.
            raise ProviderError("Cloudflare provider needs an API key (Cloudflare API token)")
        url, gateway_id = _parse_cloudflare_base(effective_base)
        real_model = model[len(_CLOUDFLARE_PREFIX):]
        body: dict[str, Any] = {
            "model": real_model,
            "input": {
                "messages": self._sanitize(messages),
                "max_tokens": max(1, max_tokens),
                "temperature": temperature,
            },
        }
        if tools:
            body["input"]["tools"] = tools
        headers = {
            "Authorization": f"Bearer {effective_key or ''}",
            "cf-aig-gateway-id": gateway_id,
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(url, headers=headers, json=body)
                data = resp.json()
        except Exception as exc:
            logger.warning("Cloudflare AI request failed for {}: {}", model, exc)
            raise ProviderError(str(exc)) from exc

        if resp.status_code >= 400 or not data.get("success", False):
            raise ProviderError(_cloudflare_error_detail(data))

        result = data.get("result") or {}
        raw_tool_calls = result.get("tool_calls") or []
        tool_calls = [
            ToolCall(id=_short_id(), name=tc["name"], arguments=tc.get("arguments") or {})
            for tc in raw_tool_calls
            if isinstance(tc, dict) and tc.get("name")
        ]
        content = result.get("response")
        if not content and not tool_calls:
            choices = result.get("choices") or []
            if choices:
                content = ((choices[0] or {}).get("message") or {}).get("content")
        usage_raw = result.get("usage") or {}
        usage = {
            "prompt_tokens": int(usage_raw.get("prompt_tokens") or 0),
            "completion_tokens": int(usage_raw.get("completion_tokens") or 0),
        }
        # No real streaming support (see module docstring above) — the whole
        # answer arrives at once, so it's emitted as a single delta.
        if content and not tool_calls:
            yield TextDelta(text=content)
        yield ChatResult(
            content=content if not tool_calls else None,
            tool_calls=tool_calls,
            finish_reason="tool_calls" if tool_calls else "stop",
            usage=usage,
        )

    # -- image generation (separate path, never touches the agent loop) -----

    async def generate_image(
        self,
        prompt: str,
        model: str,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        size: str | None = None,
        mode: str = "chat",
        timeout: float = 120.0,
        explicit_credentials: bool = False,
        request_modalities: tuple[str, ...] | None = None,
        image_options: dict[str, Any] | None = None,
    ) -> list[tuple[bytes, str]]:
        """Generate image(s) from a text prompt. Returns [(bytes, ext), ...].

        Two paths, chosen by the caller via ``mode`` (derived from the
        provider's model_prefix):
          - "images_endpoint": OpenAI/Azure DALL·E-style /images endpoint
            (litellm.aimage_generation), returning b64_json (or a URL we fetch).
          - "chat": OpenRouter/Gemini image models return the image as an image
            content part on the chat message
            (``message.images[*].image_url.url`` data URL) — confirmed by the
            verification spike. NEVER sends tool definitions (sending tools is
            exactly what makes these models 404 as chat models).
          - "openrouter_images": OpenRouter's Image API (POST {base}/images),
            for models its /images/models catalog lists. ``image_options`` are
            the catalog-checked request parameters (n, aspect_ratio, ...).

        Runs entirely outside the agent loop: no tools, no streaming, no
        EventBus. Raises ProviderError on any failure or if no image comes back.
        """
        import base64

        if model.startswith(_CLOUDFLARE_PREFIX):
            # Cloudflare's image models return a raw binary/base64 response
            # shape, not either of the two paths below — unsupported for now
            # rather than silently routed through the wrong dispatcher.
            raise ProviderError("Cloudflare AI image generation is not supported yet")

        if explicit_credentials and not api_key:
            raise ProviderError("Image generation requires a saved provider API key")

        effective_key, effective_base = (
            (api_key or "", api_base or "") if explicit_credentials
            else self._effective_credentials(api_key, api_base)
        )
        try:
            if mode == "images_endpoint":
                results = await self._image_via_images_endpoint(
                    prompt, model, effective_key, effective_base, size, timeout
                )
            elif mode == "openrouter_images":
                results = await _image_via_openrouter_images(
                    prompt, model, effective_key, effective_base, image_options or {}, timeout
                )
            else:
                results = await self._image_via_chat(
                    prompt, model, effective_key, effective_base, timeout, base64, request_modalities
                )
        except ProviderError:
            raise
        except Exception as exc:
            logger.warning("Image generation failed error_type={}", type(exc).__name__)
            raise ProviderError("Image generation failed; check provider configuration and try again") from exc
        if not results:
            raise ProviderError("the model returned no image", error_type="no_image")
        return results

    async def _image_via_images_endpoint(
        self, prompt, model, key, base, size, timeout
    ) -> list[tuple[bytes, str]]:
        import base64

        from litellm import aimage_generation
        from litellm.utils import ProviderConfigManager
        from litellm.types.utils import LlmProviders

        route, separator, bare = model.partition("/")
        provider = route if separator and route in {"openai", "azure"} else "openai"
        adapter = ProviderConfigManager.get_provider_image_generation_config(
            model=bare if separator and route == provider else model,
            provider=LlmProviders(provider),
        )

        kwargs: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "timeout": timeout,
        }
        if adapter is not None and "response_format" in adapter.get_supported_openai_params(model):
            kwargs["response_format"] = "b64_json"
        if size:
            kwargs["size"] = size
        if key:
            kwargs["api_key"] = key
        if base:
            kwargs["api_base"] = base
        resp = await aimage_generation(**kwargs)
        out: list[tuple[bytes, str]] = []
        for item in getattr(resp, "data", None) or []:
            b64 = getattr(item, "b64_json", None) or (item.get("b64_json") if isinstance(item, dict) else None)
            url = getattr(item, "url", None) or (item.get("url") if isinstance(item, dict) else None)
            if b64:
                out.append((base64.b64decode(b64), "png"))
            elif url:
                out.append((await self._fetch_bytes(url, timeout), _ext_from_url(url)))
        return out

    async def _image_via_chat(
        self, prompt, model, key, base, timeout, base64, request_modalities
    ) -> list[tuple[bytes, str]]:
        from litellm import acompletion

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "modalities": list(request_modalities) if request_modalities is not None else ["image", "text"],
            "timeout": timeout,
        }
        if key:
            kwargs["api_key"] = key
        if base:
            kwargs["api_base"] = base
        # Deliberately does NOT call apply_model_overrides: the dashscope qwen3
        # override sets enable_thinking=True, which DashScope only accepts on
        # streaming calls — this path is non-streaming (no image-generation
        # model in practice matches "qwen3" anyway, but don't risk it).
        resp = await acompletion(**kwargs)  # deliberately NO tools / NO stream
        choices = getattr(resp, "choices", None) or []
        if not choices:
            return []
        msg = choices[0].message
        images = getattr(msg, "images", None) or []
        out: list[tuple[bytes, str]] = []
        for img in images:
            url = _image_part_url(img)
            if url.startswith("data:image"):
                header, _, b64 = url.partition(",")
                out.append((base64.b64decode(b64), _ext_from_mime(header)))
            elif url.startswith("http"):
                out.append((await self._fetch_bytes(url, timeout), _ext_from_url(url)))
        return out

    @staticmethod
    async def _fetch_bytes(url: str, timeout: float) -> bytes:
        import httpx

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content

    def count_tokens(self, messages: list[dict[str, Any]], model: str | None = None) -> int:
        try:
            from litellm import token_counter

            return token_counter(model=model or self.default_model, messages=self._sanitize(messages))
        except Exception:
            # Fallback heuristic: ~4 chars per token.
            import json

            return len(json.dumps(messages, ensure_ascii=False, default=str)) // 4


OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"
# A 20 MB image is ~27 MB as base64; anything past this is refused unread.
_MAX_IMAGE_RESPONSE_BYTES = 40_000_000
# Upstream HTTP status -> ProviderError.error_type. The upstream message is
# never forwarded: it is provider-controlled text.
_IMAGE_STATUS_ERRORS = {
    400: "bad_request",
    401: "auth",
    402: "credits",
    403: "auth",
    404: "bad_request",
    413: "bad_request",
    429: "rate_limit",
}


def _sniff_image_ext(data: bytes) -> str | None:
    """Extension from the bytes themselves, never from the provider's label: an
    SVG or HTML payload must not land in the workspace as a renderable file."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def _raise_for_image_status(status: int, what: str) -> None:
    if status < 300:
        return
    if status < 400:
        error_type = "redirect"
    elif what == "download":
        error_type = "download"
    else:
        error_type = _IMAGE_STATUS_ERRORS.get(status, "upstream")
    logger.warning("OpenRouter image {} failed status={} error_type={}", what, status, error_type)
    raise ProviderError(f"image {what} returned HTTP {status}", error_type=error_type, status_code=status)


async def _read_capped(resp: Any) -> bytes:
    raw = bytearray()
    async for chunk in resp.aiter_bytes():
        raw.extend(chunk)
        if len(raw) > _MAX_IMAGE_RESPONSE_BYTES:
            raise ProviderError("image response exceeds the size limit", error_type="too_large")
    return bytes(raw)


def _image_items(raw: bytes) -> list[tuple[str, str]]:
    """``data[]`` as ("b64", value) or ("url", https URL); other items are skipped."""
    import json

    try:
        items = json.loads(raw).get("data")
    except (ValueError, AttributeError) as exc:
        raise ProviderError("image response is not valid JSON", error_type="invalid_response") from exc
    out: list[tuple[str, str]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        b64, url = item.get("b64_json"), item.get("url")
        if isinstance(b64, str) and b64:
            out.append(("b64", b64))
        elif isinstance(url, str) and url.startswith("https://"):
            out.append(("url", url))
    return out


async def _image_via_openrouter_images(
    prompt: str, model: str, key: str, base: str, options: dict[str, Any], timeout: float
) -> list[tuple[bytes, str]]:
    """One POST to OpenRouter's Image API. Never retried: a timed-out request
    may still be generated and billed upstream."""
    import base64
    import binascii

    import httpx

    slug = model.removeprefix("openrouter/")
    url = (base or OPENROUTER_API_BASE).rstrip("/") + "/images"
    body = {**options, "model": slug, "prompt": prompt}
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    out: list[tuple[bytes, str]] = []
    try:
        # httpx's timeout is per read; this bounds the whole exchange.
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                async with client.stream("POST", url, headers=headers, json=body) as resp:
                    _raise_for_image_status(resp.status_code, "request")
                    raw = await _read_capped(resp)
                for kind, value in _image_items(raw):
                    if kind == "url":
                        # No Authorization header: the key belongs to OpenRouter, not the image host.
                        async with client.stream("GET", value) as download:
                            _raise_for_image_status(download.status_code, "download")
                            data = await _read_capped(download)
                    else:
                        try:
                            data = base64.b64decode(value, validate=True)
                        except (binascii.Error, ValueError) as exc:
                            raise ProviderError(
                                "image response has invalid base64", error_type="invalid_response"
                            ) from exc
                    ext = _sniff_image_ext(data)
                    if ext is None:
                        raise ProviderError(
                            "image response is not a supported image format", error_type="unsupported_format"
                        )
                    out.append((data, ext))
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise ProviderError("image generation timed out", error_type="timeout") from exc
    except httpx.HTTPError as exc:
        raise ProviderError("image provider unreachable", error_type="network") from exc
    if not out:
        raise ProviderError("the model returned no image", error_type="no_image")
    return out
