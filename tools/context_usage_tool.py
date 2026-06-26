#!/usr/bin/env python3
"""
Context Usage & Agent-Triggered Compression Tool Module

Provides two tools the agent can call to monitor and manage context usage:

1. ``context_status()`` — reports current context window usage (tokens used,
   percent consumed, context length, compression threshold, etc.) without
   side effects.

2. ``request_compression(reason)`` — requests the runtime to trigger context
   compression now, with a human-readable reason the agent provides.  Gated
   by config (``compression.allow_agent_trigger``) and an optional minimum
   usage threshold (``compression.agent_suggest_threshold``).

Design:
- Tools are lightweight read / request — no state of their own.
- ``request_compression`` delegates to the agent's ``_compress_context()``
  which already exists for ``/compress`` slash commands and auto-compression.
- Safety: tool is opt-in via config, runtime may reject if already in
  progress or cooldown is active.
"""

import json
import logging
from typing import Any, Dict


logger = logging.getLogger(__name__)


# --- Schema ---

CONTEXT_STATUS_SCHEMA = {
    "name": "context_status",
    "description": (
        "Read the current context window usage for this session. "
        "Returns tokens used, percent of context consumed, the model's "
        "maximum context length, the compression threshold, whether "
        "compression is enabled, and whether the agent is allowed to "
        "request compression.  No side effects."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

COMPRESS_SCHEMA = {
    "name": "request_compression",
    "description": (
        "Request context compression to free up space in the current "
        "conversation window.  Middle turns are summarized by a fast "
        "auxiliary model while head and tail context are preserved.  "
        "Gated by configuration — the runtime may reject the request "
        "if compression is already in progress, too recent, or usage "
        "is below the agent-suggest threshold.  Provide a reason so "
        "the runtime can log why compression was requested.  "
        "Pass force=true to bypass the agent_suggest_threshold gate "
        "and use aggressive message-count-based tail protection for "
        "maximum compression at any context percentage."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": (
                    "Why compression is needed.  Examples: "
                    "\"approaching context limit in long PM workflow\", "
                    "\"about to receive large tool result\""
                ),
            },
            "force": {
                "type": "boolean",
                "description": (
                    "When true, bypass the agent_suggest_threshold gate "
                    "and use aggressive message-count-based tail "
                    "protection (protect_last_n) instead of the default "
                    "token-budget tail.  Use this when the agent knows "
                    "it is entering an idle/poll loop and can safely "
                    "compress most context away."
                ),
            },
        },
        "required": ["reason"],
    },
}


# --- Handler used by tool_executor (receives agent reference via kwargs) ---

def context_status_handler(args: Dict[str, Any], **kw: Any) -> str:
    """
    Handler for ``context_status`` tool.

    Expects ``kw['agent']`` — the AIAgent instance whose context to inspect.
    """
    agent = kw.get("agent")
    if agent is None:
        return (
            '{"error": "context_status requires agent reference", '
            '"available": false}'
        )

    prompt_tokens = getattr(agent, "session_prompt_tokens", 0)
    total_tokens = getattr(agent, "session_total_tokens", 0)

    # Read context length from the context compressor, falling back to the
    # model metadata helper if the compressor is not yet initialised.
    context_length = _resolve_context_length(agent)

    # Current actual prompt tokens (from context compressor, NOT session cumul)
    compressor = getattr(agent, "context_compressor", None)
    last_prompt_tokens = 0
    if compressor is not None:
        lp = getattr(compressor, "last_prompt_tokens", None)
        awaiting_after_compression = bool(
            getattr(compressor, "awaiting_real_usage_after_compression", False)
        )
        if lp == -1 and awaiting_after_compression:
            # Compression just ran; no provider-reported post-compression
            # prompt count exists yet. Report the rough compressed estimate
            # instead of falling back to the stale pre-compression real usage.
            lct = getattr(compressor, "last_compression_rough_tokens", None)
            if lct is not None and lct > 0:
                last_prompt_tokens = int(lct)
        elif lp is not None and lp >= 0:
            last_prompt_tokens = lp
        if not last_prompt_tokens:
            lrp = getattr(compressor, "last_real_prompt_tokens", None)
            if lrp is not None and lrp > 0:
                last_prompt_tokens = lrp

    # Read compression config from agent or reach into agent's config store.
    compression_config = _read_compression_config(agent)
    threshold = compression_config.get("threshold", 0.50)
    enabled = compression_config.get("enabled", True)
    agent_suggest = compression_config.get("agent_suggest_threshold", None)
    allow_agent_trigger = compression_config.get("allow_agent_trigger", False)

    percent_used = round(last_prompt_tokens / context_length * 100, 1) if context_length > 0 else 0.0
    threshold_pct = round(threshold * 100, 1)
    session_percent = round(last_prompt_tokens / context_length * 100, 1) if context_length > 0 else 0.0

    return (
        "{"
        f'"tokens_used": {last_prompt_tokens},'
        f'"session_prompt_tokens": {prompt_tokens},'
        f'"total_tokens_this_session": {total_tokens},'
        f'"context_length": {context_length},'
        f'"percent_used": {percent_used},'
        f'"session_percent": {session_percent},'
        f'"compression_threshold_pct": {threshold_pct},'
        f'"compression_enabled": {json.dumps(enabled)},'
        f'"allow_agent_trigger": {json.dumps(allow_agent_trigger)},'
        f'"agent_suggest_threshold": {json.dumps(agent_suggest)},'
        '"tool": "context_status"'
        "}"
    )


def request_compression_handler(args: Dict[str, Any], **kw: Any) -> str:
    """
    Handler for ``request_compression`` tool.

    Expects ``kw['agent']`` plus, for live tool-loop compression,
    ``kw['messages']`` — the mutable message list currently being sent
    through ``run_conversation``.  Falling back to agent-level snapshots is
    best-effort only; the live list is what makes compression take effect in
    the current turn.
    """
    agent = kw.get("agent")
    if agent is None:
        return '{"error": "request_compression requires agent reference", "compressed": false}'

    reason = args.get("reason", "").strip()
    if not reason:
        return '{"error": "reason is required", "compressed": false}'

    force = bool(args.get("force", False))

    # Gate 1: check config allows agent-triggered compression
    compression_config = _read_compression_config(agent)
    if not compression_config.get("allow_agent_trigger", False):
        return (
            '{"error": "agent-triggered compression is disabled in config '
            '(compression.allow_agent_trigger)", '
            '"compressed": false}'
        )

    if not compression_config.get("enabled", True):
        return '{"error": "compression is disabled in config", "compressed": false}'

    # Gate 2: check agent_suggest_threshold (skip when force=True)
    agent_suggest = compression_config.get("agent_suggest_threshold")
    if agent_suggest is not None and not force:
        context_length = _resolve_context_length(agent)
        # Use current prompt tokens (from compressor), not session cumul
        compressor = getattr(agent, "context_compressor", None)
        current_tokens = 0
        if compressor is not None:
            lp = getattr(compressor, "last_prompt_tokens", None)
            if lp is not None and lp >= 0:
                current_tokens = lp
            if not current_tokens:
                lrp = getattr(compressor, "last_real_prompt_tokens", None)
                if lrp is not None and lrp > 0:
                    current_tokens = lrp
        percent_used = current_tokens / context_length if context_length > 0 else 0.0
        if percent_used < agent_suggest:
            return (
                "{"
                f'"error": "usage below agent_suggest_threshold '
                f'({agent_suggest * 100:.0f}%), currently at '
                f'{percent_used * 100:.1f}%", '
                '"compressed": false, '
                f'"percent_used": {round(percent_used * 100, 1)}'
                "}"
            )

    # Gate 3: check compression lock / cooldown via context_compressor
    compressor = getattr(agent, "context_compressor", None)
    if compressor is not None:
        # The compressor may raise or return a non-None error string
        # if compression is already in progress or locked.
        try:
            can_compress = getattr(compressor, "can_compress", None)
            if callable(can_compress) and not can_compress():
                return (
                    '{"error": "compression is not available right now '
                    '(lock or cooldown active)", '
                    '"compressed": false}'
                )
        except Exception as exc:
            return (
                "{"
                f'"error": "compression check failed: {exc}", '
                '"compressed": false'
                "}"
            )

    # Trigger compression — delegate to the agent's existing method.
    try:
        _compress_context = getattr(agent, "_compress_context", None)
        if _compress_context is None:
            return '{"error": "_compress_context not available on agent", "compressed": false}'

        live_messages = kw.get("messages")
        if live_messages is None:
            live_messages = getattr(agent, "_session_messages", None)
        if live_messages is None:
            live_messages = getattr(agent, "conversation_history", None)
        if not isinstance(live_messages, list):
            return (
                '{"error": "live conversation messages are not available; '
                'request_compression must be called from the tool loop", '
                '"compressed": false}'
            )

        pre_count = len(live_messages)
        if pre_count == 0:
            return '{"error": "no live messages available to compress", "compressed": false}'

        old_session_id = getattr(agent, "session_id", "") or ""
        current_system_prompt = getattr(agent, "_cached_system_prompt", "") or ""
        before_tokens = _estimate_request_tokens(agent, live_messages, current_system_prompt)

        # Pass None as system_message so _compress_context rebuilds from the
        # normal prompt source. Passing the cached full prompt here duplicates
        # identity/instruction blocks on rebuild (same reason /compress passes
        # None in the CLI/TUI manual paths).
        result = _compress_context(
            live_messages,
            None,
            approx_tokens=before_tokens or None,
            task_id=kw.get("task_id") or getattr(agent, "_current_task_id", None) or "default",
            force=True,
            aggressive=force,  # use aggressive tail when caller passes force=True
            focus_topic=f"Agent-requested: {reason}",
        )

        post_messages = []
        new_system_prompt = current_system_prompt
        if result and isinstance(result, (list, tuple)) and len(result) >= 1:
            if isinstance(result[0], list):
                post_messages = result[0]
            if len(result) >= 2 and isinstance(result[1], str):
                new_system_prompt = result[1]

        if not post_messages:
            return (
                "{"
                f'"compressed": false, '
                f'"reason": {json.dumps(reason)}, '
                '"tokens_saved": 0, '
                f'"messages_before": {pre_count}, '
                '"messages_after": 0, '
                '"error": "compression returned no messages"'
                "}"
            )

        # Make the compression effective for the *current* tool loop by
        # replacing the mutable live list in-place. The outer run loop holds
        # this exact list and will append the request_compression tool result
        # after this handler returns.
        if post_messages is not live_messages:
            live_messages[:] = post_messages
        try:
            agent._session_messages = live_messages
        except Exception:
            pass
        try:
            agent.conversation_history = live_messages
        except Exception:
            pass
        if new_system_prompt:
            agent._cached_system_prompt = new_system_prompt

        after_tokens = _estimate_request_tokens(agent, live_messages, new_system_prompt)
        dropped = max(0, pre_count - len(live_messages))
        if before_tokens and after_tokens:
            saved_tokens = max(0, before_tokens - after_tokens)
        else:
            # Fallback only when rough estimator is unavailable.
            saved_tokens = dropped * 150

        new_session_id = getattr(agent, "session_id", "") or ""
        applied = bool(dropped or saved_tokens > 0 or new_session_id != old_session_id)
        if applied:
            # The run loop uses this to clear its caller-history baseline and
            # refresh the active system prompt after tool execution.
            agent._request_compression_applied = True

        return (
            "{"
            f'"compressed": {json.dumps(applied)}, '
            f'"applied": {json.dumps(applied)}, '
            f'"reason": {json.dumps(reason)}, '
            f'"tokens_saved": {saved_tokens}, '
            f'"tokens_before_estimate": {before_tokens}, '
            f'"tokens_after_estimate": {after_tokens}, '
            f'"messages_before": {pre_count}, '
            f'"messages_after": {len(live_messages)}, '
            f'"messages_removed": {dropped}, '
            f'"old_session_id": {json.dumps(old_session_id)}, '
            f'"new_session_id": {json.dumps(new_session_id)}'
            "}"
        )
    except Exception as exc:
        return (
            "{"
            f'"error": "compression failed: {exc}", '
            '"compressed": false'
            "}"
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _resolve_context_length(agent: Any) -> int:
    """Resolve the effective context length for the current model."""
    # Try context_compressor first
    compressor = getattr(agent, "context_compressor", None)
    if compressor is not None:
        cl = getattr(compressor, "context_length", None)
        if cl and isinstance(cl, (int, float)) and cl > 0:
            return int(cl)

    # Fallback: model_metadata helper
    try:
        from agent.model_metadata import get_model_context_length
        model = getattr(agent, "model", None)
        provider = getattr(agent, "provider", None)
        if model:
            return get_model_context_length(model, provider=provider)
    except Exception:
        pass

    return 200_000  # safest fallback — worst case is 200K


def _estimate_request_tokens(agent: Any, messages: list, system_prompt: str = "") -> int:
    """Best-effort rough request token estimate for compression diagnostics."""
    try:
        from agent.model_metadata import estimate_request_tokens_rough

        return int(estimate_request_tokens_rough(
            messages,
            system_prompt=system_prompt or "",
            tools=getattr(agent, "tools", None) or None,
        ))
    except Exception:
        return 0


def _read_compression_config(agent: Any) -> Dict[str, Any]:
    """Read the compression section of the active profile config.

    AIAgent does not expose ``self.config``, so we load it directly
    from ``load_config()`` via the CLI config module.
    """
    try:
        from hermes_cli.config import load_config
        cfg = load_config()
        return dict(cfg.get("compression", {}))
    except Exception:
        return {}


# ============================================================================
# Registry — self-registering module (discovered by tools.registry)
# ============================================================================

from tools.registry import registry  # noqa: E402

# Availability checks are config-gated, not env-var-gated.
def _check_context_status_reqs() -> bool:
    """context_status is safe and read-only, so expose it whenever the toolset is enabled."""
    return True


def _check_request_compression_reqs() -> bool:
    """Expose request_compression only when the user opted into agent-triggered compaction."""
    cfg = _read_compression_config(None)
    return bool(cfg.get("enabled", True) and cfg.get("allow_agent_trigger", False))

# context_status: pure read, no state needed (agent injected at call time)
registry.register(
    name="context_status",
    toolset="context_usage",
    schema=CONTEXT_STATUS_SCHEMA,
    handler=context_status_handler,
    check_fn=_check_context_status_reqs,
    requires_env=[],
    is_async=False,
    description="Check current context window usage for this session",
    emoji="📊",
)

# request_compression: agent can request compression voluntarily
registry.register(
    name="request_compression",
    toolset="context_usage",
    schema=COMPRESS_SCHEMA,
    handler=request_compression_handler,
    check_fn=_check_request_compression_reqs,
    requires_env=[],
    is_async=False,
    description="Request context compression to free up the conversation window",
    emoji="🗜️",
)
