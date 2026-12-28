"""Shared helpers for the vep-link MCP tool layer.

Small, dependency-light utilities the six tool modules reuse so each tool file
stays focused on its own argument schema and service call:

* :func:`new_request_id` -- a short, stable per-call id for ``_meta.request_id``.
* :func:`validate_vep_options` -- enforce the caller-supplied VEP flag allowlist,
  raising :class:`~vep_link.exceptions.UpstreamInputError` (-> ``invalid_input``)
  on any disallowed key.
* :func:`plugin_note` -- the note surfaced when a caller requests a plugin that
  yields nothing here: dbNSFP (not surfaced) or NMD on GRCh37 (not run).
* ``next_command`` helpers -- ready-to-call follow-up steps embedded in
  ``_meta.next_commands`` so a client can chain the canonical workflow.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from vep_link.config import VEP_OPTION_ALLOWLIST
from vep_link.exceptions import EnsemblApiError, UpstreamBlockedError, UpstreamInputError

if TYPE_CHECKING:
    from vep_link.api.health import UpstreamHealth

# Plugins the public Ensembl REST runs but whose output vep-link does not shape
# (dbNSFP field names are caller-chosen). Requesting one yields a note rather
# than a silent drop. LoF, NMD and SpliceAI ARE surfaced per transcript (#151).
_UNSURFACED_PLUGINS: frozenset[str] = frozenset({"dbNSFP"})
# Plugins grch37.rest.ensembl.org does not run (checked 2026-12-07).
_NOT_ON_GRCH37: frozenset[str] = frozenset({"NMD"})


def new_request_id() -> str:
    """Return a short (12 hex char) request id for ``_meta.request_id``."""
    return uuid.uuid4().hex[:12]


def validate_vep_options(vep_options: dict[str, str] | None) -> None:
    """Reject any caller-supplied VEP flag key outside :data:`VEP_OPTION_ALLOWLIST`.

    ``vep_options`` is advertised as a free ``dict[str, str]``, but the runtime
    honours only the closed allowlist of KEYS -- an out-of-allowlist key would be
    a schema-wider-than-runtime gap, so it is rejected here (never silently
    dropped). Raises :class:`~vep_link.exceptions.UpstreamInputError` (which the
    error module maps to ``invalid_input``) NAMING ``vep_options``, the offending
    key(s), and the allowed set so the client can self-correct.
    """
    if not vep_options:
        return
    bad = set(vep_options) - VEP_OPTION_ALLOWLIST
    if bad:
        raise UpstreamInputError(
            f"unknown 'vep_options' key(s) {sorted(bad)}; allowed keys are "
            f"{sorted(VEP_OPTION_ALLOWLIST)} (see get_capabilities.vep_option_allowlist)"
        )


def plugin_note(vep_options: dict[str, str] | None, assembly: str) -> str | None:
    """Return a note when a requested plugin yields no fields here, else None."""
    if not vep_options:
        return None
    notes = []
    unsurfaced = sorted(set(vep_options) & _UNSURFACED_PLUGINS)
    if unsurfaced:
        notes.append(
            f"VEP plugin(s) {unsurfaced} are forwarded to Ensembl REST, but vep-link "
            "does not surface their output. REVEL, CADD, SIFT, PolyPhen and "
            "AlphaMissense are available as dedicated toggles."
        )
    absent = sorted(set(vep_options) & _NOT_ON_GRCH37) if assembly == "GRCh37" else []
    if absent:
        notes.append(f"VEP plugin(s) {absent} are not run by the GRCh37 Ensembl REST; use GRCh38.")
    return " ".join(notes) or None


def next_command(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Build one ready-to-call follow-up step for ``_meta.next_commands``."""
    return {"tool": tool, "arguments": arguments}


def ensure_upstream_available(health: UpstreamHealth | None, assembly: str) -> None:
    """Fail fast when the circuit breaker for ``assembly`` is open.

    Raises :class:`~vep_link.exceptions.EnsemblApiError` (-> ``upstream_unavailable``)
    *before* any upstream call when the host is known-degraded, so the consumer
    gets an instant, clearly-advised error instead of waiting out a timeout.
    """
    if health is not None and not health.allow(assembly):
        if health.status_for(assembly) == "blocked":
            raise UpstreamBlockedError(
                f"Ensembl {assembly} REST is currently refusing this server (HTTP 401/403; "
                "circuit open); failing fast without calling upstream. Do not reword the "
                "input; retry much later."
            )
        raise EnsemblApiError(
            f"Ensembl {assembly} REST is currently degraded (circuit open); failing "
            "fast without calling upstream. Retry after the cooldown."
        )
