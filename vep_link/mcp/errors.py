"""Structured MCP error envelopes for vep-link.

Implements the ratified **GeneFoundry Response-Envelope Standard v1** (flat
banner; see ``docs/RESPONSE-ENVELOPE-STANDARD-v1.md`` in genefoundry-router) at
this backend's sole MCP error boundary, :func:`run_mcp_tool`:

* **Success**: the tool body's dict is returned with a top-level ``success:
  true`` injected, the payload framed under ``results``/``result`` (v1 §1) and
  the v1.2 provenance stamped into ``_meta``.
* **Failure**: a FLAT in-band frame -- ``{"success": false, "error_code",
  "message", "retryable", "recovery_action", "_meta": {...}}`` -- built by
  :func:`mcp_tool_error`. There is no nested ``error: {...}`` block (OQ4 of the
  ratified standard: the flat contract is the v1 shape; the nested draft was
  deferred to a non-normative v2 appendix). The frame is returned wrapped in a
  :class:`fastmcp.tools.ToolResult` with ``is_error=True`` so the failure ALSO
  sets the MCP-native ``CallToolResult.isError`` wire flag (REQUIRED by v1 §2),
  verified against the installed ``fastmcp==3.4.4``: a tool function returning a
  ``ToolResult`` instance is passed through unchanged by ``Tool.convert_result``
  (``fastmcp/tools/base.py``), and ``ToolResult(structured_content=...,
  is_error=True)`` round-trips to ``CallToolResult.isError``.

The error-code -> recovery mapping is centralized here (mirroring the
``vep_link.exceptions`` docstrings):

* Known :class:`~vep_link.exceptions.VepLinkError` subclasses map to a
  **canonical** ``error_code`` drawn from the closed six-value GeneFoundry
  Response-Envelope enum (``invalid_input``, ``not_found``, ``ambiguous_query``,
  ``upstream_unavailable``, ``rate_limited``, ``internal``) plus a recovery hint.
  Where a finer distinction is useful to an operator, it rides in an ADDITIVE
  ``error_subcode`` field (e.g. an ``upstream_unavailable`` timeout carries
  ``error_subcode: "upstream_timeout"``); a client branches on the six-value
  ``error_code``, telemetry keeps the granularity. Subclass specificity matters --
  :class:`~vep_link.exceptions.UnsupportedContigError` subclasses
  :class:`~vep_link.exceptions.VariantParseError`, so it is checked FIRST and
  classifies with subcode ``unsupported_input`` (canonical ``invalid_input``)
  and its own recovery, rather than the plain-parse-error recovery.
* Anything else (an unmapped ``VepLinkError`` or a stray ``RuntimeError``) becomes
  a sanitized canonical ``internal`` error: the original text is never surfaced to
  the client. Instead a fresh ``correlation_id`` is generated, embedded in the
  client-facing message, and logged alongside the real exception so an operator
  can join the two from logs.

FastMCP argument-validation failures are converted to the same flat
``invalid_input`` frame by ``install_validation_error_handler`` in the sibling
:mod:`vep_link.mcp.validation_errors` module (extracted for the 600-LOC budget).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from fastmcp.tools import ToolResult

if TYPE_CHECKING:
    from vep_link.api.health import UpstreamHealth

from vep_link.exceptions import (
    AmbiguousMappingError,
    DataNotFoundError,
    DisallowedURLError,
    EnsemblApiError,
    RateLimitedError,
    ResponseTooLargeError,
    UnsupportedContigError,
    UpstreamBlockedError,
    UpstreamInputError,
    UpstreamTimeoutError,
    VariantParseError,
    VepLinkError,
)
from vep_link.mcp._sanitize import sanitize_message
from vep_link.mcp.resources import build_meta
from vep_link.observability.metrics import METRICS
from vep_link.observability.telemetry import (
    get_cache_status,
    get_upstream_ms,
    retrieved_at,
)
from vep_link.observability.telemetry import (
    reset as reset_telemetry,
)

logger = structlog.get_logger("vep_link.mcp.errors")

# The CLOSED six-value GeneFoundry Response-Envelope error_code enum. A client
# branches ONLY on these; the capabilities document surfaces exactly this set.
ERROR_CODES: tuple[str, ...] = (
    "invalid_input",
    "not_found",
    "ambiguous_query",
    "upstream_unavailable",
    "rate_limited",
    "internal",
)

# Finer-grained, non-normative classifications carried ADDITIVELY in
# ``error_subcode`` (never in ``error_code``). Preserved so operators/telemetry
# keep the distinction the six-value canon collapses (e.g. a timeout vs a 5xx,
# both canonical ``upstream_unavailable``). Documented in capabilities as
# ``error_subcodes`` so a client MAY use them but is never required to.
ERROR_SUBCODES: tuple[str, ...] = (
    "unsupported_input",
    "build_mismatch",
    "upstream_timeout",
    "upstream_blocked",
    "output_validation_failed",
)

# Always-on safe entry point a confused client can fall back to.
_FALLBACK_TOOL = "get_capabilities"

# Error codes that represent a transient upstream fault: the client should back
# off and retry (or switch assembly), not reformulate its input. These also feed
# the circuit breaker's failure count.
_RETRYABLE_CODES: frozenset[str] = frozenset({"rate_limited", "upstream_unavailable"})
# Wall-clock cap on one tool call. A recode (45 s) + VEP POST (45 s) chain could
# outlast a client's ~60 s read timeout and return nothing; answer with a
# retryable upstream_timeout instead. ponytail: module constant, not a Setting --
# promote it if operators ever need to tune it alongside OVERALL_DEADLINE_SECONDS.
TOOL_DEADLINE_SECONDS = 55.0
_TOOL_DEADLINE_MESSAGE = (
    "Ensembl did not answer within this server's per-call deadline; retry shortly."
)
# Default backoff hint surfaced as the top-level ``retry_after_s`` for retryable faults.
_DEFAULT_RETRY_AFTER_S = 10

# Error codes where the same call will never succeed unchanged -- the client
# must alter its arguments, not retry or switch tools. Feeds
# ``recovery_action``'s "reformulate_input" bucket alongside the retryable set's
# "retry_backoff" bucket; every other code defaults to "switch_tool" (typically
# ``get_capabilities`` or a resolver named in ``recovery``).
_REFORMULATE_CODES: frozenset[str] = frozenset({"invalid_input", "ambiguous_query"})

# Recovery text for the internal_error fallthrough; every mapped exception resolves
# its own recovery from ``_EXCEPTION_MAP`` below.
_INTERNAL_ERROR_RECOVERY = (
    "Unexpected server error; retry later. Reference the correlation id if reporting."
)

# Ordered MOST-SPECIFIC FIRST. UnsupportedContigError subclasses VariantParseError,
# so it must precede VariantParseError or it would be mis-classified. Each row is
# ``(exc_type, canonical_code, error_subcode | None, recovery)``: the canonical
# code is one of the closed six (ERROR_CODES); the subcode (when present) is an
# ADDITIVE finer classification carried in ``error_subcode``.
_EXCEPTION_MAP: tuple[tuple[type[VepLinkError], str, str | None, str], ...] = (
    (
        UnsupportedContigError,
        "invalid_input",
        "unsupported_input",
        "This input/contig is not supported for the requested operation.",
    ),
    (
        VariantParseError,
        "invalid_input",
        None,
        "Check the variant format: coordinate (CHR-POS-REF-ALT), rsID, HGVS, or SPDI.",
    ),
    (
        UpstreamInputError,
        "invalid_input",
        None,
        # UpstreamInputError covers both Ensembl 4xx rejections AND local
        # validation (same-assembly liftover, bad vep_options, oversized batch),
        # so the recovery must stay source-neutral -- never claim Ensembl rejected
        # a call that local validation refused before any request was made.
        "Request rejected: verify the input format and the assembly argument.",
    ),
    (
        DataNotFoundError,
        "not_found",
        None,
        "No data found; try resolve_variant first to validate the input.",
    ),
    (
        AmbiguousMappingError,
        "ambiguous_query",
        None,
        "The liftover is ambiguous (multiple mappings); inspect the region manually.",
    ),
    (
        RateLimitedError,
        "rate_limited",
        None,
        "Upstream rate limit hit; retry with exponential backoff or fewer parallel calls.",
    ),
    (
        UpstreamTimeoutError,
        "upstream_unavailable",
        "upstream_timeout",
        # A timeout is a transient upstream fault, canonically upstream_unavailable.
        # NB: a healthy VEP call can legitimately take ~44s; a timeout here means the
        # request exceeded the server's own deadline, not merely that it was slow.
        "Upstream timed out; retry shortly (VEP calls can legitimately take ~40s).",
    ),
    (
        UpstreamBlockedError,
        "upstream_unavailable",
        "upstream_blocked",
        "Ensembl is refusing requests from this server (HTTP 401/403); the input is fine, "
        "do not reformulate it. Retry much later.",
    ),
    (
        EnsemblApiError,
        "upstream_unavailable",
        None,
        "Ensembl REST is temporarily unavailable; retry shortly.",
    ),
    # Outbound URL-guard / response-cap refusals (F-17). Deterministic and
    # NON-RETRYABLE: a redirect to a non-allowlisted destination, or a response
    # over the decoded-byte cap, will not change on retry. Canonically ``internal``
    # (a server-side refusal to accept the upstream response), with an additive
    # ``output_validation_failed`` subcode; the exceptions carry FIXED, body-free
    # messages so nothing upstream is reflected.
    (
        DisallowedURLError,
        "internal",
        "output_validation_failed",
        "The upstream redirected to a destination the server does not permit; do not retry.",
    ),
    (
        ResponseTooLargeError,
        "internal",
        "output_validation_failed",
        "The upstream response exceeded the server size limit; narrow the query (fewer variants).",
    ),
)


@dataclass
class McpErrorContext:
    """Per-call context so error envelopes can be stamped and made actionable.

    ``next_commands`` are ready-to-call follow-ups (e.g. a ``resolve_variant``
    suggestion); ``assembly`` is echoed into ``_meta`` when present.
    """

    tool_name: str
    variant: str | None = None
    assembly: str | None = None
    next_commands: list | None = None
    # The shared upstream-health monitor. When set, ``run_mcp_tool`` records the
    # call outcome against ``assembly`` and injects ``_meta.upstream`` into every
    # success and error envelope.
    health: UpstreamHealth | None = None


def _classify(exc: BaseException) -> tuple[str, str | None, str] | None:
    """Return ``(canonical_code, subcode, recovery)`` for a known exception, else ``None``.

    Walks ``_EXCEPTION_MAP`` most-specific-first; the first ``isinstance`` match
    wins, so subclass relationships (UnsupportedContigError < VariantParseError)
    are honored. ``canonical_code`` is always one of the closed six
    (:data:`ERROR_CODES`); ``subcode`` is an optional finer classification.
    """
    for exc_type, code, subcode, recovery in _EXCEPTION_MAP:
        if isinstance(exc, exc_type):
            return code, subcode, recovery
    return None


def canonical_error_code(exc: BaseException) -> tuple[str, str | None]:
    """Return the ``(canonical_code, subcode)`` for any exception (never raises).

    The SINGLE source of truth for exception -> error_code classification, shared
    by the MCP error boundary (:func:`run_mcp_tool`) and the batch per-input
    classifier (:mod:`vep_link.services.vep_service`) so the two can never drift
    (e.g. a batch path silently omitting ``DisallowedURLError`` /
    ``ResponseTooLargeError`` and mislabelling them). An unmapped exception is
    ``("internal", None)``.
    """
    classified = _classify(exc)
    if classified is None:
        return "internal", None
    code, subcode, _recovery = classified
    return code, subcode


def _recovery_action(code: str, retryable: bool) -> str:
    """Return the closed-enum ``recovery_action`` for a classified error code.

    Action-typed guidance so an LLM does not have to infer behavior from a bare
    ``retryable`` bool or free-text ``recovery``: ``retry_backoff`` (wait, then
    retry the identical call) | ``reformulate_input`` (fix the variant/argument,
    same tool) | ``switch_tool`` (call ``fallback_tool`` -- typically
    ``get_capabilities`` or a resolver named in ``recovery`` -- then retry).
    """
    if retryable:
        return "retry_backoff"
    if code in _REFORMULATE_CODES:
        return "reformulate_input"
    return "switch_tool"


def mcp_tool_error(
    *,
    code: str,
    message: str,
    recovery: str,
    ctx: McpErrorContext,
    request_id: str | None = None,
    retry_after_s: int | None = None,
    subcode: str | None = None,
) -> dict[str, Any]:
    """Build the FLAT Response-Envelope Standard v1 error frame.

    Shape (ratified standard §2): ``success: false`` plus the flat
    ``error_code``/``message``/``retryable``/``recovery_action`` keys the client
    branches on -- never a nested ``error: {...}`` block -- and a ``_meta`` block
    built by :func:`~vep_link.mcp.resources.build_meta` (which already stamps
    ``capabilities_version`` and ``unsafe_for_clinical_use``, and carries
    ``ctx.next_commands`` as ``_meta.next_commands``). ``request_id`` defaults to
    a fresh 12-hex-char id when not supplied by the caller.

    ``recovery`` (a longer human-readable hint) and ``fallback_tool`` are kept as
    additional flat fields beyond the standard's required set -- extra top-level
    keys are permitted as long as the mandated ones stay flat. Retryable upstream
    faults additionally carry a top-level ``retry_after_s`` backoff hint so an
    LLM can pace a retry instead of giving up.
    """
    retryable = code in _RETRYABLE_CODES
    envelope: dict[str, Any] = {
        "success": False,
        "error_code": code,
        # Additive finer classification (never one of the six canonical codes a
        # client branches on); present only when it adds detail beyond error_code.
        **({"error_subcode": subcode} if subcode else {}),
        # Single choke point for EVERY error path (classified str(exc), the
        # arg-validation frame, and the internal_error fallback all route through
        # here): strip the fence's forbidden control/zero-width/bidi/NUL code
        # points so a hostile upstream can never smuggle them into the frame in
        # either structured_content or the TextContent JSON mirror. Attacker-
        # influenceable upstream response BODIES are additionally severed at the
        # API client, since sanitizing strips code points but not injection prose.
        "message": sanitize_message(message),
        "retryable": retryable,
        "recovery_action": _recovery_action(code, retryable),
        "recovery": recovery,
        "fallback_tool": _FALLBACK_TOOL,
        "_meta": build_meta(
            tool=ctx.tool_name,
            request_id=request_id or uuid.uuid4().hex[:12],
            assembly=ctx.assembly,
            next_commands=ctx.next_commands,
        ),
    }
    if retryable:
        envelope["retry_after_s"] = (
            retry_after_s if retry_after_s is not None else _DEFAULT_RETRY_AFTER_S
        )
    _inject_upstream(envelope, ctx)
    return envelope


def _inject_upstream(envelope: dict[str, Any], ctx: McpErrorContext) -> None:
    """Attach the compact ``_meta.upstream`` health hint, if a monitor is present."""
    if ctx.health is None:
        return
    meta = envelope.get("_meta")
    if isinstance(meta, dict):
        meta.setdefault("upstream", ctx.health.meta_hint())


def _inject_fallback(result: dict[str, Any], meta: dict[str, Any]) -> None:
    """Surface HGVS recoder fallback details in ``_meta.fallback`` when used (#140)."""
    for warning in result.get("warnings") or ():
        if isinstance(warning, dict) and warning.get("code") == "resolved_via_vep_hgvs":
            wctx = warning.get("context") or {}
            fb: dict[str, Any] = {
                "path": wctx.get("resolution_path", "vep_hgvs"),
                "reason": f"{wctx.get('unavailable', 'variant_recoder')}_unavailable",
            }
            for key in ("recoder_elapsed_ms", "fallback_elapsed_ms"):
                if key in wctx:
                    fb[key] = wctx[key]
            meta["fallback"] = fb
            return


def _stamp_elapsed(envelope: dict[str, Any], start: float) -> int:
    """Stamp ``elapsed_ms`` + ``upstream_ms`` + ``cache_status`` into ``_meta.timing``.

    ``build_meta`` seeds ``timing.elapsed_ms`` to ``0`` at construction time
    (before the body has run); this stamps the real elapsed milliseconds once the
    body has completed, on both success and error envelopes, plus the additive
    request-scoped telemetry (Ensembl wall-time issued by this request and the
    miss/hit/coalesced cache classification). Returns the elapsed value.
    """
    elapsed_ms = max(0, int((time.perf_counter() - start) * 1000))
    if isinstance(envelope, dict):
        meta = envelope.get("_meta")
        if isinstance(meta, dict):
            timing = meta.get("timing")
            if not isinstance(timing, dict):
                timing = {}
                meta["timing"] = timing
            timing["elapsed_ms"] = elapsed_ms
            meta["elapsed_ms"] = elapsed_ms  # the v1 §4 location; `timing` keeps its copy
            timing["upstream_ms"] = get_upstream_ms()
            timing["cache_status"] = get_cache_status()
    return elapsed_ms


# Ops/meta tools return no upstream data: no payload key, no provenance (v1.2 carve-out).
_OPS_TOOLS = frozenset({"get_capabilities", "check_upstream_health"})
_FRAME_KEYS = frozenset({"success", "_meta", "warnings"})


def _frame_payload(result: dict[str, Any]) -> dict[str, Any]:
    """Put the payload under ``results`` (array) or ``result`` (object), v1 §1.

    Returns a new dict: the body's dict may be a cached service value and is not edited.
    """
    if "results" in result or "result" in result:
        return result
    if "variants" in result:
        return {("results" if k == "variants" else k): v for k, v in result.items()}
    frame = {k: v for k, v in result.items() if k in _FRAME_KEYS}
    return {"result": {k: v for k, v in result.items() if k not in _FRAME_KEYS}, **frame}


def _internal_error_envelope(exc: BaseException, ctx: McpErrorContext) -> dict[str, Any]:
    """Build a sanitized ``internal_error`` envelope and log the real exception.

    The original exception text is NEVER surfaced to the client -- nor written to
    the log, since it can carry a patient variant string (PII). A fresh
    ``correlation_id`` is generated, embedded in the client-facing message, and
    logged at error level with only the exception CLASS name so an operator can
    correlate the redacted client message with the server log without leaking
    the exception detail.
    """
    correlation_id = uuid.uuid4().hex[:12]
    # Log the exception CLASS name (never ``repr(exc)``/``str(exc)`` nor an
    # ``exc_info`` traceback) under the correlation id: the message text can
    # embed a patient variant string (PII), and the traceback would render it.
    # The operator correlates the redacted client message to this line via the
    # correlation id; the class name is enough to route the failure.
    logger.error(
        "mcp_internal_error",
        tool=ctx.tool_name,
        correlation_id=correlation_id,
        exc_type=type(exc).__name__,
    )
    message = f"Internal error in {ctx.tool_name} (correlation_id={correlation_id}). Retry later."
    return mcp_tool_error(
        code="internal",
        message=message,
        recovery=_INTERNAL_ERROR_RECOVERY,
        ctx=ctx,
        request_id=correlation_id,
    )


async def run_mcp_tool(
    tool_name: str,
    body: Callable[[], Awaitable[dict[str, Any]]],
    ctx: McpErrorContext,
) -> dict[str, Any] | ToolResult:
    """Execute a tool ``body``, converting any exception into a v1 error frame.

    * On success: the body's dict is returned with ``success: true`` injected
      (its own keys, including ``_meta``, are otherwise untouched).
    * On a known :class:`~vep_link.exceptions.VepLinkError` subclass: mapped to
      the matching code + recovery via :func:`_classify`, built into the flat
      frame by :func:`mcp_tool_error`, and returned as an ``is_error=True``
      :class:`~fastmcp.tools.ToolResult` (see :func:`_finalize_error`).
    * On anything else: a sanitized ``internal_error`` frame with a correlation
      id, same wrapping; the original exception text is not leaked.
    """
    start = time.perf_counter()
    # Reset request-scoped telemetry so cache_status/upstream_ms reflect only this
    # call (ContextVars are task-copied, but the cache child-task shares the
    # mutable upstream accumulator -- reset installs a fresh one per request).
    reset_telemetry()
    try:
        try:
            async with asyncio.timeout(TOOL_DEADLINE_SECONDS):
                result = await body()
        except TimeoutError as exc:
            raise UpstreamTimeoutError(_TOOL_DEADLINE_MESSAGE) from exc
    except VepLinkError as exc:
        classified = _classify(exc)
        if classified is None:
            return _finalize_error(_internal_error_envelope(exc, ctx), ctx, start, exc)
        code, subcode, recovery = classified
        # A real upstream fault: feed the breaker and append the fallback-host
        # advice to the recovery. The advice is deliberately endpoint-honest --
        # per-host /info/ping health does NOT prove the specific failed endpoint
        # (e.g. variant_recoder) works on the other build (see meta_hint()).
        if code in _RETRYABLE_CODES and ctx.health is not None:
            if ctx.assembly:
                ctx.health.observe_error(ctx.assembly, exc)
            advice = ctx.health.meta_hint().get("advice")
            if advice:
                recovery = f"{recovery} {advice}"
        message = str(exc) or type(exc).__name__
        envelope = mcp_tool_error(
            code=code, message=message, recovery=recovery, ctx=ctx, subcode=subcode
        )
        return _finalize_error(envelope, ctx, start, exc)
    except Exception as exc:  # error-boundary contract: every other fault -> internal_error
        return _finalize_error(_internal_error_envelope(exc, ctx), ctx, start, exc)

    # Success: record a healthy outcome, stamp the live upstream hint + timing,
    # inject the flat-banner success key, and emit the call metric.
    if ctx.health is not None and isinstance(result, dict):
        if ctx.assembly:
            cached = get_cache_status() == "hit"
            ctx.health.observe_result(ctx.assembly, result, cached=cached)
        _inject_upstream(result, ctx)
    elapsed_ms = 0
    if isinstance(result, dict):
        result.setdefault("success", True)
        # Defense in depth: guarantee the per-call disclaimer at the wrapper
        # boundary regardless of whether the body's own ``_meta`` came from
        # ``build_meta`` (which already sets it) -- every success response MUST
        # carry it (Response-Envelope Standard v1 §6), not just capabilities.
        meta = result.get("_meta")
        if not isinstance(meta, dict):
            meta = {}
            result["_meta"] = meta
        meta["unsafe_for_clinical_use"] = True
        _inject_fallback(result, meta)
        if ctx.tool_name not in _OPS_TOOLS:
            result = _frame_payload(result)
            # Response-Envelope v1.2 provenance, stamped here once for every data tool.
            meta["source"] = "ensembl"
            meta["data_version"] = ctx.health.data_version(ctx.assembly) if ctx.health else "live"
            meta["retrieved_at"] = retrieved_at()
        elapsed_ms = _stamp_elapsed(result, start)
    METRICS.record_tool_call(ctx.tool_name, outcome="success", code=None, elapsed_ms=elapsed_ms)
    log_tool_call(
        ctx.tool_name,
        outcome="success",
        elapsed_ms=elapsed_ms,
        cache_status=get_cache_status(),
    )
    return result


def _upstream_status(exc: BaseException | None) -> int | None:
    """HTTP status of the upstream response behind ``exc`` (walks ``__cause__``), if any."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if isinstance(status, int):
            return status
        exc = exc.__cause__
    return None


def log_tool_call(tool: str, *, outcome: str, elapsed_ms: int, **fields: Any) -> None:
    """Emit the one-per-call outcome line (issue #127). Callers pass NO input values."""
    logger.info("mcp_tool_call", tool=tool, outcome=outcome, elapsed_ms=elapsed_ms, **fields)


def _finalize_error(
    envelope: dict[str, Any],
    ctx: McpErrorContext,
    start: float,
    exc: BaseException | None = None,
) -> ToolResult:
    """Stamp elapsed timing, record the error metric, and set the wire ``isError`` flag.

    Wraps the flat ``envelope`` dict in a :class:`fastmcp.tools.ToolResult` with
    ``is_error=True`` so a tool function returning this value round-trips to
    ``CallToolResult.isError = true`` (MCP-native, REQUIRED by Response-Envelope
    Standard v1 §2) while the flat frame itself still rides as
    ``structured_content`` -- the in-band shape a client branches on.
    ``fastmcp``'s ``Tool.convert_result`` passes a returned ``ToolResult``
    through unchanged (no re-wrapping, no output-schema coercion), verified
    against the installed ``fastmcp==3.4.4``.
    """
    elapsed_ms = _stamp_elapsed(envelope, start)
    code = str(envelope.get("error_code", "internal"))
    METRICS.record_tool_call(ctx.tool_name, outcome="error", code=code, elapsed_ms=elapsed_ms)
    log_tool_call(
        ctx.tool_name,
        outcome="error",
        elapsed_ms=elapsed_ms,
        error_code=code,
        error_subcode=envelope.get("error_subcode"),
        cache_status=get_cache_status(),
        exc_type=type(exc).__name__ if exc is not None else None,
        upstream_status=_upstream_status(exc),
    )
    return ToolResult(structured_content=envelope, is_error=True)
