"""Resilient async HTTP base client for the Ensembl REST API.

A single lazily-built :class:`httpx.AsyncClient` is shared across all requests
and guarded by an :class:`asyncio.Semaphore` so a fan-out of concurrent calls
cannot overwhelm the upstream (or get the whole process rate-limited). Each
request runs through a jittered exponential-backoff retry loop that:

- retries transient transport faults and ``{408, 429, 500, 502, 503, 504}`` statuses;
- honors ``Retry-After`` (integer seconds *or* HTTP-date) on 429s, waiting at
  least that long; a backoff or ``Retry-After`` longer than the call's remaining
  deadline is not slept -- the call fails at once;
- waits on a per-host client-side rate limit (:mod:`vep_link.api.rate_limit`)
  before each attempt, adapted from Ensembl's ``Retry-After`` / ``X-RateLimit-*``;
- fails fast (no retry) on a 401/403 (Ensembl refusing this deployment, #129), on
  any other unexpected 4xx (an upstream fault, never ``invalid_input``), and on
  deterministic input errors ``{400, 404, 410, 422}``,
  except a 400 that carries no Ensembl ``{"error": ...}`` body, which is an
  upstream flake (retried, then ``upstream_unavailable``);
- maps every terminal outcome onto the vep-link exception taxonomy so the MCP
  error layer can classify deterministically.

The fault taxonomy mirrors the rest of the fleet (gnomad-link / litvar-link /
spliceailookup-link). ``_sleep`` is an instance method wrapping
:func:`asyncio.sleep` so tests can monkeypatch it to a no-op for determinism.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog

from vep_link.api.rate_limit import TokenBucket
from vep_link.api.url_guard import OUTBOUND_POLICY_ERROR, build_allowed_origins, make_url_guard
from vep_link.config import Settings
from vep_link.exceptions import (
    DisallowedURLError,
    EnsemblApiError,
    RateLimitedError,
    ResponseTooLargeError,
    UpstreamBlockedError,
    UpstreamInputError,
    UpstreamTimeoutError,
)
from vep_link.observability.telemetry import record_upstream

# Bounded number of redirect hops httpx will auto-follow; each hop is still
# validated by the URL guard event-hook. Small on purpose (Ensembl REST paths do
# not redirect in normal operation).
_MAX_REDIRECTS = 5

logger = logging.getLogger(__name__)
_upstream_log = structlog.get_logger("vep_link.api.upstream")
# Leading path segments that name an endpoint; the first segment that is not
# [a-z_] (a variant, region, or assembly) ends it, so no input value is logged.
_ENDPOINT_SEGMENT_RE = re.compile(r"^[a-z_]+$")

# Transient upstream faults worth retrying (rate limit + 5xx gateway errors).
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
# Deterministic client errors: the request shape is wrong and will never succeed.
_INPUT_ERROR_STATUS = frozenset({400, 404, 410, 422})
# Bounded read of a 400 body: matched against fixed patterns only, never surfaced.
_MAX_400_BODY_BYTES = 64 * 1024
# (substring of Ensembl's 400 ``error`` text, fixed caller-facing message).
_KNOWN_400_MESSAGES: tuple[tuple[str, str], ...] = (
    (
        "Could not get a Transcript object",
        "Ensembl does not know this transcript accession/version (Ensembl usually "
        "carries only the current RefSeq version). Retry with the current transcript "
        "version, a genomic HGVS (NC_...:g.), or CHR-POS-REF-ALT.",
    ),
    (
        "does not match reference allele",
        "The reference allele in the input does not match the reference sequence at "
        "that position; check REF and the assembly.",
    ),
    (
        "No variant found with ID",
        "Ensembl found no variant for this identifier; check the rsID/HGVS spelling.",
    ),
)


class _TransientBadRequestError(httpx.TransportError):
    """A 400 without Ensembl's JSON error body: an upstream flake, retried (#51)."""


class BaseHTTPClient:
    """Shared async httpx client with bounded concurrency and jittered retry."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # Split timeout: a short connect timeout fails fast on a stalled TCP/TLS
        # handshake, while the (longer) read timeout tolerates legitimately slow
        # batch responses.
        self._timeout = httpx.Timeout(settings.REQUEST_TIMEOUT, connect=settings.CONNECT_TIMEOUT)
        self._semaphore = asyncio.Semaphore(max(1, settings.MAX_CONCURRENCY))
        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()
        # Exact outbound-host allowlist DERIVED from the (operator-overridable)
        # Ensembl base URLs -- never hardcoded, so an override moves it too.
        self._allowed_origins = build_allowed_origins(
            settings.VEP_GRCH38_URL, settings.VEP_GRCH37_URL
        )
        self._max_response_bytes = settings.MAX_RESPONSE_BYTES
        self._buckets: dict[str, TokenBucket] = {}

    def _bucket(self, url: str) -> TokenBucket:
        """The rate-limit bucket for ``url``'s host (one per Ensembl host)."""
        host = urlsplit(url).netloc
        if host not in self._buckets:
            self._buckets[host] = TokenBucket(
                self._settings.RATE_LIMIT_PER_SECOND,
                self._settings.RATE_LIMIT_BURST,
                sleep=lambda seconds: self._sleep(seconds),
            )
        return self._buckets[host]

    def _attempt_timeout(self, remaining: float) -> httpx.Timeout:
        """Per-attempt timeout, capped to the remaining overall-deadline budget."""
        budget = max(0.5, remaining)
        return httpx.Timeout(
            min(float(self._settings.REQUEST_TIMEOUT), budget),
            connect=min(float(self._settings.CONNECT_TIMEOUT), budget),
        )

    # -- lifecycle ---------------------------------------------------------

    async def _ensure_client(self) -> httpx.AsyncClient:
        """Return the shared client, building it once under a lock."""
        if self._client is None:
            async with self._client_lock:
                if self._client is None:
                    self._client = httpx.AsyncClient(
                        timeout=self._timeout,
                        headers={
                            "Accept": "application/json",
                            "User-Agent": self._settings.USER_AGENT,
                        },
                        # Keep httpx's redirect machinery, but validate every hop
                        # (incl. auto-followed redirects) against the exact host
                        # allowlist; a bad hop raises DisallowedURLError (NON-
                        # RETRYABLE). Bound the hop count defensively.
                        follow_redirects=True,
                        max_redirects=_MAX_REDIRECTS,
                        event_hooks={"request": [make_url_guard(self._allowed_origins)]},
                    )
        return self._client

    async def aclose(self) -> None:
        """Close the shared client. Idempotent."""
        if self._client is not None:
            client, self._client = self._client, None
            await client.aclose()

    async def __aenter__(self) -> BaseHTTPClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # -- injectable sleep --------------------------------------------------

    async def _sleep(self, seconds: float) -> None:
        """Wrap :func:`asyncio.sleep`; monkeypatched to a no-op in tests."""
        await asyncio.sleep(seconds)

    # -- concurrency bounding ---------------------------------------------

    async def _acquire_slot(self, timeout: float) -> None:
        """Acquire a concurrency permit, or raise on a bounded wait timeout."""
        try:
            await asyncio.wait_for(self._semaphore.acquire(), timeout=max(0.0, timeout))
        except TimeoutError as exc:
            raise RateLimitedError(
                f"Local concurrency limit saturated (max "
                f"{max(1, self._settings.MAX_CONCURRENCY)} concurrent upstream requests). "
                "Retry with exponential backoff or fan out fewer calls at once."
            ) from exc

    # -- public API --------------------------------------------------------

    async def get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> Any:
        """GET ``url`` with ``params``, returning parsed JSON (dict or list).

        ``deadline`` overrides ``OVERALL_DEADLINE_SECONDS`` for this call.
        """

        def _send(client: httpx.AsyncClient, timeout: httpx.Timeout) -> Any:
            return client.stream("GET", url, params=params, headers=headers, timeout=timeout)

        return await self._request(url, _send, deadline)

    async def post_json(
        self,
        url: str,
        json_body: Any,
        params: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> Any:
        """POST ``json_body`` as JSON to ``url``, returning parsed JSON."""
        merged = {"Content-Type": "application/json", **(headers or {})}

        def _send(client: httpx.AsyncClient, timeout: httpx.Timeout) -> Any:
            return client.stream(
                "POST", url, json=json_body, params=params, headers=merged, timeout=timeout
            )

        values = json_body.values() if isinstance(json_body, dict) else []
        items = [len(v) for v in values if isinstance(v, list)]
        return await self._request(url, _send, deadline, batch_size=sum(items) if items else None)

    # -- capped streamed read ---------------------------------------------

    async def _read_capped(
        self,
        send: Any,
        client: httpx.AsyncClient,
        timeout: httpx.Timeout,
        on_response: Callable[[httpx.Response], None],
    ) -> Any:
        """Send (streaming) and return parsed JSON, capping the DECODED body.

        Reads status/headers FIRST: on a ``>=400`` status it calls
        ``raise_for_status`` WITHOUT reading the body (so the caller's fixed,
        body-free ``_safe_upstream_input_message`` handles it and no upstream
        prose is surfaced). A 400 alone gets a bounded body read, matched only
        against fixed patterns to pick a fixed message (never echoed). On
        success it accumulates ``aiter_bytes`` -- httpx auto-decompresses
        gzip, so the running total bounds *decoded* bytes -- and raises :class:`ResponseTooLargeError` (NON-RETRYABLE) the instant the
        total exceeds the cap, failing closed rather than truncating. The URL
        guard runs as the client's request event-hook, so a disallowed hop raises
        ``DisallowedURLError`` here at connect time; neither guard exception is an
        ``httpx`` fault, so :meth:`_request` never retries it.
        """
        async with send(client, timeout) as response:
            on_response(response)
            if response.status_code == 400:
                detail = await _ensembl_error_text(response)
                if detail is None:
                    raise _TransientBadRequestError(
                        "Upstream returned HTTP 400 without an error explanation (transient)."
                    )
                raise UpstreamInputError(_input_error_message(detail))
            if response.status_code >= 400:
                response.raise_for_status()
            total = 0
            parts: list[bytes] = []
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > self._max_response_bytes:
                    raise ResponseTooLargeError(OUTBOUND_POLICY_ERROR)
                parts.append(chunk)
        body = b"".join(parts)
        return json.loads(body) if body else None

    # -- retry loop --------------------------------------------------------

    async def _request(
        self,
        url: str,
        send: Any,
        deadline: float | None = None,
        batch_size: int | None = None,
    ) -> Any:
        """Run ``send`` through the bounded-concurrency, jittered-retry loop.

        A hard wall-clock budget (``OVERALL_DEADLINE_SECONDS``) caps the total
        time across all attempts: each attempt's timeout is shrunk to the
        remaining budget, and once the budget is spent no further attempt is
        started. This guarantees an unhealthy upstream (a 500-storm or a hung
        connection) surfaces a clean ``upstream_unavailable`` quickly instead of
        stacking ``MAX_RETRIES`` full-length timeouts past the caller's deadline.
        """
        client = await self._ensure_client()
        loop = asyncio.get_running_loop()
        op_deadline = loop.time() + (
            self._settings.OVERALL_DEADLINE_SECONDS if deadline is None else deadline
        )
        max_retries = self._settings.MAX_RETRIES
        last_exc: BaseException | None = None
        bucket = self._bucket(url)
        status: list[int | None] = [None]

        def on_response(response: httpx.Response) -> None:
            status[0] = response.status_code
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            bucket.observe(response.status_code, response.headers, retry_after)

        for attempt in range(max_retries + 1):
            remaining = op_deadline - loop.time()
            # No retries left, or the wall-clock budget is spent: this is the
            # final attempt and any fault must propagate.
            is_last = attempt >= max_retries or remaining <= 0
            if attempt > 0 and remaining <= 0:
                _raise_terminal(last_exc, url)
            # The rate-limit wait never outlasts this call's remaining budget.
            wait_start = loop.time()
            await bucket.acquire(max_wait=max(0.0, remaining))
            slot_start = loop.time()
            # Wait for a concurrency slot with a fresh per-attempt budget
            # (backpressure is independent of the read/deadline budget). Using an
            # absolute deadline here would make a retry after a slow first attempt
            # spuriously report saturation.
            await self._acquire_slot(timeout=float(self._settings.QUEUE_WAIT_TIMEOUT))
            retry_after: float | None = None
            attempt_start = loop.time()
            rate_wait_ms = int((slot_start - wait_start) * 1000)
            slot_wait_ms = int((attempt_start - slot_start) * 1000)
            status[0] = None
            attempt_budget = max(0.05, op_deadline - loop.time())
            try:
                async with asyncio.timeout(attempt_budget):
                    return await self._read_capped(
                        send, client, self._attempt_timeout(attempt_budget), on_response
                    )
            except httpx.TooManyRedirects as exc:
                raise DisallowedURLError(OUTBOUND_POLICY_ERROR) from exc
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                code = exc.response.status_code
                if code in (401, 403):
                    # Ensembl refusing this deployment: retrying or rewording the
                    # input cannot help, so never retry it (#129).
                    raise UpstreamBlockedError(_blocked_message(code)) from exc
                if code in _INPUT_ERROR_STATUS:
                    raise UpstreamInputError(_safe_upstream_input_message(code)) from exc
                if code not in _RETRYABLE_STATUS:
                    # Any other 4xx is not the caller's input: an upstream fault.
                    raise EnsemblApiError(f"Upstream HTTP {code} for {url}") from exc
                if is_last:
                    if code == 408:
                        raise UpstreamTimeoutError(f"Upstream request timed out: {url}") from exc
                    if code == 429:
                        raise RateLimitedError(
                            f"Rate limited by upstream (HTTP 429) after retries: {url}"
                        ) from exc
                    raise EnsemblApiError(f"Upstream HTTP {code} for {url}") from exc
                if code == 429:
                    retry_after = _parse_retry_after(exc.response.headers.get("Retry-After"))
            except (httpx.TimeoutException, TimeoutError) as exc:
                last_exc = exc
                if is_last:
                    raise UpstreamTimeoutError(f"Upstream request timed out: {url}") from exc
            except httpx.TransportError as exc:
                last_exc = exc
                if is_last:
                    raise EnsemblApiError(f"Upstream request failed: {exc!s}") from exc
            finally:
                # Accumulate this attempt's upstream wall-time (success or fault)
                # into the request-scoped telemetry, then free the concurrency slot.
                elapsed_ms = (loop.time() - attempt_start) * 1000
                record_upstream(elapsed_ms)
                self._semaphore.release()
                _upstream_log.info(
                    "ensembl_request",
                    host=urlsplit(url).netloc,
                    endpoint=_endpoint(url),
                    batch_size=batch_size,
                    attempt=attempt,
                    status=status[0],
                    elapsed_ms=int(elapsed_ms),
                    rate_wait_ms=rate_wait_ms,
                    slot_wait_ms=slot_wait_ms,
                )

            wait = self._backoff_delay(attempt, retry_after)
            if wait >= op_deadline - loop.time():
                # Sleeping past the deadline only to fail then: fail now.
                _raise_terminal(last_exc, url)
            await self._sleep(wait)

        # Unreachable: the loop either returns or raises on the final attempt.
        raise EnsemblApiError(  # pragma: no cover
            f"Retry loop exhausted for {url}: {last_exc!s}"
        )

    def _backoff_delay(self, attempt: int, retry_after: float | None) -> float:
        """A jittered exponential delay, at least a 429's ``Retry-After``."""
        base = self._settings.BACKOFF_BASE_SECONDS
        cap = self._settings.BACKOFF_MAX_SECONDS
        delay = min(base * (2**attempt), cap)
        wait = random.uniform(0, delay)  # noqa: S311 - jitter, not crypto
        return wait if retry_after is None else max(wait, retry_after)


def _blocked_message(status: int) -> str:
    """Fixed message for a 401/403: Ensembl refusing this deployment, not the input."""
    return (
        f"Ensembl refused this server's request (HTTP {status}). Ensembl answers 403 "
        "when a client address sent too many requests or is blocked; the input is not "
        "the problem. Do not reword it; retry much later."
    )


def _endpoint(url: str) -> str:
    """The endpoint part of ``url``'s path, with any input value cut off."""
    kept: list[str] = []
    for segment in urlsplit(url).path.split("/")[1:]:
        if not _ENDPOINT_SEGMENT_RE.match(segment):
            break
        kept.append(segment)
    return "/" + "/".join(kept)


def _raise_terminal(last_exc: BaseException | None, url: str) -> None:
    """Raise the right vep-link error when the overall deadline is exhausted.

    Maps the most recent caught fault onto the exception taxonomy so the MCP
    layer classifies the budget-exhausted outcome the same as a normal
    retries-exhausted outcome.
    """
    if isinstance(last_exc, (httpx.TimeoutException, TimeoutError)) or (
        isinstance(last_exc, httpx.HTTPStatusError) and last_exc.response.status_code == 408
    ):
        raise UpstreamTimeoutError(f"Upstream deadline exceeded (timeout): {url}") from last_exc
    if isinstance(last_exc, httpx.HTTPStatusError):
        status = last_exc.response.status_code
        if status == 429:
            raise RateLimitedError(
                f"Rate limited by upstream (HTTP 429), deadline exceeded: {url}"
            ) from last_exc
        raise EnsemblApiError(f"Upstream HTTP {status}, deadline exceeded: {url}") from last_exc
    raise EnsemblApiError(f"Upstream unavailable, deadline exceeded: {url}") from last_exc


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a ``Retry-After`` header value (integer seconds or HTTP-date)."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    try:
        return max(0.0, float(int(value)))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    delta = (when - datetime.now(UTC)).total_seconds()
    return max(0.0, delta)


async def _ensembl_error_text(response: httpx.Response) -> str | None:
    """Ensembl's ``{"error": str}`` text from a bounded 400 body read, else ``None``."""
    raw = b""
    async for chunk in response.aiter_bytes():
        raw += chunk
        if len(raw) > _MAX_400_BODY_BYTES:
            return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    error = parsed.get("error") if isinstance(parsed, dict) else None
    return error if isinstance(error, str) and error else None


def _input_error_message(detail: str) -> str:
    """Fixed message for a real Ensembl 400; ``detail`` is matched, NEVER echoed."""
    for needle, message in _KNOWN_400_MESSAGES:
        if needle in detail:
            return message
    return _safe_upstream_input_message(400)


def _safe_upstream_input_message(status: int) -> str:
    """Fixed, body-free message for a non-retryable upstream (4xx) rejection.

    The upstream response BODY is deliberately NOT read or interpolated: a
    caller-influenced query can make Ensembl reflect hostile prose (including
    control / zero-width / bidi / NUL code points) into a 4xx body, and echoing
    it verbatim would smuggle attacker-controlled text into a caller-visible
    error message (a defense-in-depth, secondary-surface leak). The HTTP status
    is a bounded, non-attacker-controlled scalar, so it is safe to key a fixed
    message on; the body is neither surfaced nor logged (no-PII-in-logs invariant).
    """
    return f"Upstream rejected the request (HTTP {status})."
