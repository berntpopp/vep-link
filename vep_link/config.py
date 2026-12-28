"""Configuration settings for the vep-link server.

Settings are read from the environment with the ``VEP_LINK_`` prefix (and an
optional ``.env`` file). Build-aware URL helpers select the correct Ensembl REST
host for each assembly: GRCh38 -> ``rest.ensembl.org``,
GRCh37 -> ``grch37.rest.ensembl.org``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .models.enums import GenomeBuild

# Ensembl REST endpoint paths (host-independent; combined with a build base URL).
RECODER_GET_PATH = "/variant_recoder/human"
RECODER_POST_PATH = "/variant_recoder/homo_sapiens"
VEP_REGION_PATH = "/vep/homo_sapiens/region"
VEP_HGVS_PATH = "/vep/human/hgvs"
VEP_ID_PATH = "/vep/human/id"
ASSEMBLY_MAP_PATH = "/map/human"
SEQUENCE_REGION_PATH = "/sequence/region/human"

# VEP query profile applied by default (variant-linker's proven set + the
# precomputed pathogenicity/conservation predictors that the public Ensembl REST
# *does* serve as dedicated toggles). Values of "1" enable the flag per Ensembl
# REST convention. CADD/REVEL/AlphaMissense are the headline missense
# pathogenicity scores; Conservation is the GERP score. They only populate for
# applicable (e.g. missense/coding) variants, so they cost nothing on others.
DEFAULT_VEP_OPTIONS: dict[str, str] = {
    "CADD": "1",
    "REVEL": "1",
    "AlphaMissense": "1",
    "Conservation": "1",
    "hgvs": "1",
    "mane": "1",
    "numbers": "1",
    "canonical": "1",
    "domains": "1",
}

# Caller-supplied VEP flags are validated against this allowlist. Every key is
# served by the public Ensembl REST (checked 2026-12-07, issue #151):
# transcript/identifier annotation, the precomputed predictor scores, and the
# LoF (LOFTEE), NMD (GRCh38 only), SpliceAI and dbNSFP plugins. dbNSFP output
# is not surfaced by vep-link (see ``vep_link.mcp.tools._common.plugin_note``).
VEP_OPTION_ALLOWLIST: frozenset[str] = frozenset(
    {
        # transcript / identifier annotation
        "hgvs",
        "hgvsg",
        "mane",
        "mane_select",
        "numbers",
        "canonical",
        "domains",
        "merged",
        "refseq",
        "protein",
        "uniprot",
        "ccds",
        "tsl",
        "appris",
        "biotype",
        "symbol",
        "xref_refseq",
        "transcript_version",
        "variant_class",
        "var_synonyms",
        "mirna",
        "gene_phenotype",
        "regulatory",
        "shift_3prime",
        "pick",
        "pick_allele",
        "per_gene",
        "flag_pick",
        "minimal",
        "vcf_string",
        # precomputed predictor scores served by the public REST
        "CADD",
        "REVEL",
        "AlphaMissense",
        "Conservation",
        "Blosum62",
        "EVE",
        "dbscSNV",
        "MaxEntScan",
        "GeneSplicer",
        "Phenotypes",
        # plugins the public REST runs on request
        "SpliceAI",
        "dbNSFP",
        "LoF",
        "NMD",
    }
)


def _build_value(build: GenomeBuild | str) -> str:
    """Normalize a build to its canonical assembly string."""
    return build.value if isinstance(build, GenomeBuild) else str(build)


@dataclass
class ServerConfig:
    """Transport-level server configuration."""

    transport: Literal["unified", "http"] = "unified"
    host: str = "127.0.0.1"
    port: int = 8000
    mcp_path: str = "/mcp"
    enable_docs: bool = False
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> ServerConfig:
        return cls(
            transport=settings.MCP_TRANSPORT,
            host=settings.MCP_HOST,
            port=settings.MCP_PORT,
            mcp_path=settings.MCP_PATH,
            log_level=settings.LOG_LEVEL,
        )


class Settings(BaseSettings):
    """Application settings (env prefix ``VEP_LINK_``)."""

    # Build-specific Ensembl REST hosts.
    VEP_GRCH38_URL: str = "https://rest.ensembl.org"
    VEP_GRCH37_URL: str = "https://grch37.rest.ensembl.org"
    DEFAULT_ASSEMBLY: Literal["GRCh38", "GRCh37"] = "GRCh38"

    # Request handling / resilience.
    #
    # Defaults are tuned so a *synchronous* MCP tool call fails fast and cleanly
    # when Ensembl is unhealthy (e.g. an upstream 500/hang) instead of stacking
    # up retries past the client's tool-call timeout. ``CONNECT_TIMEOUT`` fails
    # fast on connection-level stalls; ``REQUEST_TIMEOUT`` bounds a single
    # attempt's read; ``OVERALL_DEADLINE_SECONDS`` is a hard wall-clock cap on
    # one logical request *across all retries* (each attempt's timeout is capped
    # to the remaining budget), so total time can never exceed it.
    REQUEST_TIMEOUT: int = 30
    CONNECT_TIMEOUT: float = 10.0
    OVERALL_DEADLINE_SECONDS: float = 45.0
    # Cap for the Variant Recoder step on HGVS inputs before falling back to VEP's
    # own HGVS endpoint (#140): keeps a dead/slow recoder well below 30 s.
    HGVS_RECODER_DEADLINE_SECONDS: float = Field(default=8.0, gt=0)
    # Slice of OVERALL_DEADLINE_SECONDS reserved for the VEP-HGVS fallback when the
    # recoder fails (#111): recoder + fallback never exceed the overall deadline.
    HGVS_FALLBACK_DEADLINE_SECONDS: float = 15.0
    # Wall-clock budget for a whole batch, every phase included (#114, D3). It must
    # end before vep_link.mcp.errors.TOOL_DEADLINE_SECONDS (55 s, the hard cap that
    # would discard finished results), leaving room to shape the response.
    BATCH_DEADLINE_SECONDS: float = Field(default=48.0, gt=0, lt=55.0)
    MAX_CONCURRENCY: int = 5
    QUEUE_WAIT_TIMEOUT: int = 20
    MAX_RETRIES: int = 2
    BACKOFF_BASE_SECONDS: float = 1.0
    BACKOFF_MAX_SECONDS: float = 20.0

    # Batch POST chunking (Ensembl region/recoder POST limits). CHUNK_SIZE is also
    # the most items one coalesced POST carries; 200 is Ensembl's documented max.
    CHUNK_SIZE: int = Field(default=200, ge=1, le=200)
    BATCH_MAX: int = 200
    INTER_CHUNK_DELAY_MS: int = 100
    # Concurrent single-variant calls arriving within this window share one VEP
    # region / Variant Recoder POST (#130). Also the added latency of a lone call.
    COALESCE_WINDOW_MS: int = Field(default=50, ge=0, le=1000)
    # Client-side rate limit per Ensembl host, well under Ensembl's 15 req/s;
    # 0 disables it. Adapted at runtime from Retry-After / X-RateLimit-* headers.
    RATE_LIMIT_PER_SECOND: float = Field(default=8.0, ge=0)
    RATE_LIMIT_BURST: int = Field(default=4, ge=1)

    # Hard cap on a single upstream response's DECODED body size (bytes). The
    # capped read fails closed (raises ``ResponseTooLargeError``, never truncates)
    # so a partial JSON is never parsed. httpx auto-decompresses gzip, so the cap
    # bounds decoded bytes -- Content-Length alone is insufficient. Sized well
    # above a 200-variant fully-annotated VEP ``region`` chunk (tens of MB); it is
    # per-response, above the 200-result max, so chunk aggregation is unaffected.
    MAX_RESPONSE_BYTES: int = 50 * 1024 * 1024

    # In-process cache. VEP/Recoder results are deterministic per
    # (input, assembly, options) so a long TTL is safe.
    CACHE_SIZE: int = 1024
    CACHE_TTL_SECONDS: int = 86400

    # Liftover. When true, the lifted REF base is validated against the target
    # assembly reference (via /sequence/region); a mismatch downgrades the result
    # to coordinate-only + a ``ref_not_validated`` warning instead of emitting a
    # possibly-wrong CHR-POS-REF-ALT.
    LIFTOVER_VALIDATE_REF: bool = True

    # Upstream health monitoring. A per-assembly circuit breaker (fed by real
    # call outcomes + a cheap background /info/ping probe) lets the server warn
    # the LLM consumer early and fail fast when an Ensembl host is degraded.
    HEALTH_PROBE_ENABLED: bool = True
    HEALTH_PROBE_INTERVAL_SECONDS: float = 60.0
    HEALTH_PROBE_TIMEOUT: float = 8.0
    # While a host refuses this server (HTTP 401/403), probe it only this often:
    # frequent pings can prolong a volume block (#129).
    HEALTH_BLOCKED_PROBE_INTERVAL_SECONDS: float = 600.0
    CIRCUIT_FAILURE_THRESHOLD: int = 3
    CIRCUIT_COOLDOWN_SECONDS: float = 30.0

    # Transport.
    MCP_TRANSPORT: Literal["unified", "http"] = "unified"
    MCP_HOST: str = "127.0.0.1"
    MCP_PORT: int = 8000
    MCP_PATH: str = "/mcp"
    MCP_ALLOWED_HOSTS: list[str] = ["localhost", "127.0.0.1", "::1"]
    MCP_ALLOWED_ORIGINS: list[str] = []

    # Logging.
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: Literal["json", "console"] = "json"

    # Server.
    CORS_ORIGINS: str = "*"
    USER_AGENT: str = "vep-link/0.1 (research MCP; +https://github.com/berntpopp/vep-link)"

    model_config = SettingsConfigDict(
        env_prefix="VEP_LINK_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @field_validator("MCP_PATH")
    @classmethod
    def _validate_mcp_path(cls, v: str) -> str:
        return v if v.startswith("/") else f"/{v}"

    @field_validator("MCP_ALLOWED_HOSTS", "MCP_ALLOWED_ORIGINS")
    @classmethod
    def _reject_allowlist_wildcards(cls, values: list[str]) -> list[str]:
        if any(character in entry for entry in values for character in "*?[]"):
            raise ValueError("wildcard entries are not permitted in MCP allowlists")
        return values

    def base_url(self, build: GenomeBuild | str) -> str:
        """Return the Ensembl REST base URL for an assembly."""
        return self.VEP_GRCH37_URL if _build_value(build) == "GRCh37" else self.VEP_GRCH38_URL

    # The Ensembl host is identical for VEP and Recoder; the distinct helpers
    # exist for call-site readability. Liftover (map and REF check) always uses the main host.
    def vep_url(self, build: GenomeBuild | str) -> str:
        return self.base_url(build)

    def recoder_url(self, build: GenomeBuild | str) -> str:
        return self.base_url(build)

    def map_url(self, build: GenomeBuild | str) -> str:
        # The main host maps both directions; grch37.rest.ensembl.org returned HTTP 500 for /map.
        return self.VEP_GRCH38_URL

    @property
    def cors_origins_list(self) -> list[str]:
        if self.CORS_ORIGINS == "*":
            return ["*"]
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]


settings = Settings()
