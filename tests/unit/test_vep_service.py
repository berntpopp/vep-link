"""Unit tests for :class:`vep_link.services.vep_service.VepService`.

The orchestration service is exercised against a hand-written fake
``EnsemblClient`` that records calls and returns canned fixtures (or raises).
Upstream HTTP is *not* mocked with respx here -- that is covered at the client
layer; these tests pin the service's parse -> recode -> VEP -> extract wiring,
its batch skip-and-collect-errors behavior, liftover guards, and that caching
prevents a second identical call from hitting the client again.
"""

from __future__ import annotations

import asyncio
import time
from copy import deepcopy
from typing import Any

import pytest

from tests.fixtures import (
    ASSEMBLY_MAP_AMBIGUOUS,
    ASSEMBLY_MAP_NONE,
    ASSEMBLY_MAP_ONE,
    RECODER_GET_RS123,
    RECODER_POST_BATCH,
    VEP_REGION_MISSENSE,
)
from vep_link.config import Settings
from vep_link.exceptions import (
    AmbiguousMappingError,
    DataNotFoundError,
    EnsemblApiError,
    RateLimitedError,
    UnsupportedContigError,
    UpstreamBlockedError,
    UpstreamInputError,
    UpstreamTimeoutError,
)
from vep_link.models.enums import GenomeBuild
from vep_link.services import VepService

GRCH38 = GenomeBuild.GRCH38
GRCH37 = GenomeBuild.GRCH37


# --- Fake client ----------------------------------------------------------


class FakeEnsemblClient:
    """In-memory stand-in for ``EnsemblClient``.

    Each ``*_return`` attribute is the canned payload a method returns; setting
    a corresponding ``*_error`` makes that method raise instead. Call counts and
    argument captures let tests assert which upstream calls were (not) made.
    """

    def __init__(self) -> None:
        self.recoder_get_return: Any = deepcopy(RECODER_GET_RS123)
        self.recoder_post_return: list[dict[str, Any]] = deepcopy(RECODER_POST_BATCH)
        self.vep_region_post_return: list[dict[str, Any]] = deepcopy(VEP_REGION_MISSENSE)
        self.assembly_map_return: dict[str, Any] = deepcopy(ASSEMBLY_MAP_ONE)
        # Default None: "ref unknown" -> liftover keeps alleles (no downgrade).
        self.sequence_region_ref_return: str | None = None

        self.recoder_get_error: Exception | None = None
        self.recoder_post_error: Exception | None = None
        self.vep_region_post_error: Exception | None = None
        self.assembly_map_error: Exception | None = None
        self.sequence_region_ref_error: Exception | None = None

        self.recoder_get_calls: list[dict[str, Any]] = []
        self.recoder_post_calls: list[dict[str, Any]] = []
        self.vep_region_post_calls: list[dict[str, Any]] = []
        self.assembly_map_calls: list[dict[str, Any]] = []
        self.sequence_region_ref_calls: list[dict[str, Any]] = []

        self.vep_hgvs_vcf_return: Any = []
        self.vep_hgvs_vcf_error: Exception | None = None
        self.vep_hgvs_vcf_calls: list[str] = []

        self.closed = False

    async def recoder_get(
        self,
        variant: str,
        build: GenomeBuild,
        *,
        fields: str = "vcf_string",
        deadline: float | None = None,
    ) -> Any:
        self.recoder_get_calls.append(
            {"variant": variant, "build": build, "fields": fields, "deadline": deadline}
        )
        if self.recoder_get_error:
            raise self.recoder_get_error
        return self.recoder_get_return

    async def recoder_post(
        self, ids: list[str], build: GenomeBuild, *, fields: str = "vcf_string"
    ) -> list[dict[str, Any]]:
        self.recoder_post_calls.append({"ids": ids, "build": build, "fields": fields})
        if self.recoder_post_error:
            raise self.recoder_post_error
        return self.recoder_post_return

    async def vep_region_post(
        self,
        lines: list[str],
        build: GenomeBuild,
        *,
        options: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        self.vep_region_post_calls.append(
            {"lines": list(lines), "build": build, "options": options}
        )
        if self.vep_region_post_error:
            raise self.vep_region_post_error
        return self.vep_region_post_return

    async def vep_hgvs_vcf(self, hgvs: str, build: GenomeBuild, *, deadline: float) -> Any:
        self.vep_hgvs_vcf_calls.append(hgvs)
        self.vep_hgvs_vcf_deadline = deadline
        if self.vep_hgvs_vcf_error:
            raise self.vep_hgvs_vcf_error
        return self.vep_hgvs_vcf_return

    async def assembly_map(
        self, region: str, from_build: GenomeBuild, to_build: GenomeBuild
    ) -> dict[str, Any]:
        self.assembly_map_calls.append(
            {"region": region, "from_build": from_build, "to_build": to_build}
        )
        if self.assembly_map_error:
            raise self.assembly_map_error
        return self.assembly_map_return

    async def sequence_region_ref(
        self, chrom: str, pos: int, build: GenomeBuild, *, length: int = 1
    ) -> str | None:
        self.sequence_region_ref_calls.append({"chrom": chrom, "pos": pos, "build": build})
        self.sequence_region_ref_length = length
        if self.sequence_region_ref_error:
            raise self.sequence_region_ref_error
        return self.sequence_region_ref_return

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def client() -> FakeEnsemblClient:
    return FakeEnsemblClient()


@pytest.fixture
def service(client: FakeEnsemblClient, settings: Settings) -> VepService:
    return VepService(client, settings)  # type: ignore[arg-type]


# --- resolve --------------------------------------------------------------


def _vep_record(line: str, gene: str = "GENE1") -> dict[str, Any]:
    """A minimal VEP region record echoing ``line`` as its ``input``."""
    return {
        "input": line,
        "seq_region_name": "1",
        "most_severe_consequence": "missense_variant",
        "transcript_consequences": [
            {"gene_symbol": gene, "consequence_terms": ["missense_variant"], "canonical": 1}
        ],
    }


async def test_resolve_rsid_recodes_then_veps_and_returns_minimal_dict(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # A single-alt rsID -> a variants[] of length 1, no warning.
    client.recoder_get_return = [
        {"id": "rs123", "input": "rs123", "A": {"vcf_string": ["1-1000-A-T"]}}
    ]
    result = await service.resolve("rs123", GRCH38)

    # rsID requires recoding before VEP.
    assert len(client.recoder_get_calls) == 1
    assert client.recoder_get_calls[0]["variant"] == "rs123"
    assert client.vep_region_post_calls[0]["lines"] == ["1 1000 . A T . . ."]
    assert result == {
        "query": "rs123",
        "assembly": "GRCh38",
        "variants": [
            {
                "variant_id": "1-1000-A-T",
                "assembly": "GRCh38",
                "gene_symbol": "GENE1",
                "most_severe_consequence": "missense_variant",
            }
        ],
        "warnings": [],
    }


async def test_resolve_returns_all_alts_with_warning(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # The default rs123 fixture is bi-allelic (alts G and T); both are returned,
    # deterministically sorted, with a multiple_alts warning.
    client.vep_region_post_return = [
        _vep_record("1 1000 . A G . . ."),
        _vep_record("1 1000 . A T . . ."),
    ]
    out = await service.resolve("rs123", GRCH38)
    assert out["query"] == "rs123"
    assert [v["variant_id"] for v in out["variants"]] == ["1-1000-A-G", "1-1000-A-T"]
    assert out["warnings"][0]["code"] == "multiple_alts"
    assert out["warnings"][0]["context"]["count"] == 2


async def test_resolve_allele_filter_selects_one_alt(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.vep_region_post_return = [_vep_record("1 1000 . A T . . .")]
    out = await service.resolve("rs123", GRCH38, allele="T")
    assert [v["variant_id"] for v in out["variants"]] == ["1-1000-A-T"]
    assert out["warnings"] == []  # filtered to a single alt -> no ambiguity
    assert client.vep_region_post_calls[-1]["lines"] == ["1 1000 . A T . . ."]


async def test_resolve_allele_filter_no_match_raises(
    service: VepService, client: FakeEnsemblClient
) -> None:
    with pytest.raises(DataNotFoundError):
        await service.resolve("rs123", GRCH38, allele="C")


async def test_resolve_coordinate_skips_recoder(
    service: VepService, client: FakeEnsemblClient
) -> None:
    result = await service.resolve("1-1000-A-T", GRCH38)

    assert client.recoder_get_calls == []  # coordinate is already canonical
    assert len(client.vep_region_post_calls) == 1
    assert client.vep_region_post_calls[0]["lines"] == ["1 1000 . A T . . ."]
    assert result["query"] == "1-1000-A-T"
    assert result["variants"][0]["variant_id"] == "1-1000-A-T"
    assert result["variants"][0]["gene_symbol"] == "GENE1"
    assert result["warnings"] == []


async def test_resolve_empty_vep_raises_not_found(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.vep_region_post_return = []
    with pytest.raises(DataNotFoundError):
        await service.resolve("1-1000-A-T", GRCH38)


async def test_resolve_unresolvable_recoder_raises_not_found(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # An HGVS whose recoder reply carries no vcf_string anywhere.
    client.recoder_get_return = [{"id": None, "input": "NM_x:c.1A>T", "A": {"hgvsg": []}}]
    with pytest.raises(DataNotFoundError):
        await service.resolve("NM_x:c.1A>T", GRCH38)


# --- annotate -------------------------------------------------------------


async def test_annotate_returns_full_normalized_dict(
    service: VepService, client: FakeEnsemblClient
) -> None:
    result = await service.annotate("1-1000-A-T", GRCH38)

    assert result["query"] == "1-1000-A-T"
    assert result["assembly"] == "GRCh38"
    assert result["warnings"] == []
    v = result["variants"][0]
    assert v["variant_id"] == "1-1000-A-T"
    assert v["assembly"] == "GRCh38"
    assert v["most_severe_consequence"] == "missense_variant"
    assert v["gene_symbol"] == "GENE1"
    # Full shape carries both transcript rows.
    assert len(v["transcript_consequences"]) == 2
    assert v["transcript_consequences"][0]["transcript_id"] == "ENST00000123456"
    assert v["frequencies"]  # gnomAD frequencies flattened


async def test_annotate_forwards_vep_options(
    service: VepService, client: FakeEnsemblClient
) -> None:
    await service.annotate("1-1000-A-T", GRCH38, vep_options={"SpliceAI": "1"})
    assert client.vep_region_post_calls[0]["options"] == {"SpliceAI": "1"}


async def test_annotate_empty_vep_raises_not_found(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.vep_region_post_return = []
    with pytest.raises(DataNotFoundError):
        await service.annotate("1-1000-A-T", GRCH38)


def _protein_record(line: str, consequence: str, hgvsp: str | None) -> dict[str, Any]:
    tc = {"gene_symbol": "FLT3", "consequence_terms": [consequence], "canonical": 1}
    if hgvsp:
        tc["hgvsp"] = hgvsp
    return {"input": line, "most_severe_consequence": consequence, "transcript_consequences": [tc]}


@pytest.mark.parametrize("query", ["FLT3:p.Asp835Tyr", "FLT3 p.D835Y", "FLT3 p.(Asp835Tyr)"])
async def test_annotate_protein_input_puts_matching_allele_first(
    service: VepService, client: FakeEnsemblClient, query: str
) -> None:
    # #136: the recoder sorts a UTR allele first; the one whose representative
    # hgvsp is the requested change must lead, and the warning must name it.
    client.recoder_get_return = [
        {"input": query, "A": {"vcf_string": ["13-28003706-C-A", "13-28018505-C-A"]}}
    ]
    client.vep_region_post_return = [
        _protein_record("13 28003706 . C A . . .", "3_prime_UTR_variant", None),
        _protein_record(
            "13 28018505 . C A . . .", "missense_variant", "ENSP00000241453.7:p.Asp835Tyr"
        ),
    ]
    out = await service.annotate(query, GRCH38)
    ids = [v["variant_id"] for v in out["variants"]]
    assert ids == ["13-28018505-C-A", "13-28003706-C-A"]
    warning = out["warnings"][0]
    assert warning["code"] == "multiple_alts"
    assert warning["context"]["matches_protein_change"] == "13-28018505-C-A"
    assert warning["context"]["variants"] == ids
    assert "13-28018505-C-A" in warning["message"]


async def test_resolve_protein_input_puts_matching_allele_first(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.recoder_get_return = [
        {"input": "FLT3:p.D835Y", "A": {"vcf_string": ["13-28003706-C-A", "13-28018505-C-A"]}}
    ]
    client.vep_region_post_return = [
        _protein_record("13 28003706 . C A . . .", "3_prime_UTR_variant", None),
        _protein_record("13 28018505 . C A . . .", "missense_variant", "ENSP1.7:p.Asp835Tyr"),
    ]
    out = await service.resolve("FLT3:p.D835Y", GRCH38)
    assert [v["variant_id"] for v in out["variants"]] == ["13-28018505-C-A", "13-28003706-C-A"]
    assert out["warnings"][0]["context"]["matches_protein_change"] == "13-28018505-C-A"


async def test_annotate_protein_input_without_match_keeps_order(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.recoder_get_return = [
        {"input": "FLT3:p.D835H", "A": {"vcf_string": ["13-28003706-C-A", "13-28018505-C-A"]}}
    ]
    client.vep_region_post_return = [
        _protein_record("13 28003706 . C A . . .", "3_prime_UTR_variant", None),
        _protein_record("13 28018505 . C A . . .", "missense_variant", "ENSP1.7:p.Asp835Tyr"),
    ]
    out = await service.annotate("FLT3:p.D835H", GRCH38)
    assert [v["variant_id"] for v in out["variants"]] == ["13-28003706-C-A", "13-28018505-C-A"]
    assert "matches_protein_change" not in out["warnings"][0]["context"]


# --- annotate_batch -------------------------------------------------------


async def test_annotate_batch_skips_and_collects_errors(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # One good coordinate + one HGVS the recoder cannot resolve (no vcf_string).
    client.recoder_get_return = [{"id": None, "input": "NM_x:c.1A>T", "A": {"hgvsg": []}}]
    result = await service.annotate_batch(["1-1000-A-T", "NM_x:c.1A>T"], GRCH38)

    assert len(result["results"]) == 1
    assert len(result["errors"]) == 1
    assert result["results"][0]["input"] == "1-1000-A-T"
    assert result["results"][0]["gene_symbol"] == "GENE1"
    assert result["errors"][0]["input"] == "NM_x:c.1A>T"
    assert result["errors"][0]["error_code"] == "not_found"
    assert result["summary"] == {"requested": 2, "annotated": 1, "failed": 1, "result_rows": 1}


async def test_annotate_batch_parse_error_collected_as_invalid_input(
    service: VepService, client: FakeEnsemblClient
) -> None:
    result = await service.annotate_batch(["1-1000-A-T", "   "], GRCH38)
    assert len(result["results"]) == 1
    assert len(result["errors"]) == 1
    assert result["errors"][0]["error_code"] == "invalid_input"
    assert result["summary"]["failed"] == 1


async def test_annotate_batch_enforces_batch_max(
    settings: Settings, client: FakeEnsemblClient
) -> None:
    small = settings.model_copy(update={"BATCH_MAX": 2})
    svc = VepService(client, small)  # type: ignore[arg-type]
    with pytest.raises(UpstreamInputError):
        await svc.annotate_batch(["1-1-A-T", "2-2-A-T", "3-3-A-T"], GRCH38)


async def test_annotate_batch_dedups_identical_inputs(
    service: VepService, client: FakeEnsemblClient
) -> None:
    result = await service.annotate_batch(["1-1000-A-T", "1-1000-A-T"], GRCH38)
    # Both inputs map to one unique vep_line; one record annotates both.
    assert client.vep_region_post_calls[0]["lines"] == ["1 1000 . A T . . ."]
    assert len(result["results"]) == 2
    assert result["summary"] == {"requested": 2, "annotated": 2, "failed": 0, "result_rows": 2}


async def test_annotate_batch_never_raises_on_bad_input(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.recoder_get_return = [{"id": None, "input": "bad", "A": {"hgvsg": []}}]
    # All inputs fail; batch returns empty results, no exception.
    result = await service.annotate_batch(["junkhgvs:c.1A>T"], GRCH38)
    assert result["results"] == []
    assert len(result["errors"]) == 1


async def test_annotate_batch_collects_upstream_fault_without_aborting(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # An rsID whose recoder call faults with an UPSTREAM error (not a parse/
    # not-found) must be collected per-input, not abort the whole batch -- and a
    # good coordinate alongside it must still reach the VEP stage.
    client.recoder_get_error = EnsemblApiError("recoder 502")
    result = await service.annotate_batch(["1-1000-A-T", "rs6025"], GRCH38)
    codes = {e["error_code"] for e in result["errors"]}
    assert codes == {"upstream_unavailable"}
    assert result["summary"]["failed"] == 1
    assert result["summary"]["requested"] == 2
    # The good coordinate still flowed to the VEP region POST (batch not aborted).
    assert client.vep_region_post_calls


async def test_annotate_batch_maps_rate_limit_per_input(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.recoder_get_error = RateLimitedError("429")
    result = await service.annotate_batch(["rs6025"], GRCH38)
    assert result["errors"][0]["error_code"] == "rate_limited"
    assert result["summary"]["failed"] == 1


# --- recode ---------------------------------------------------------------


async def test_recode_aggregates_vcf_strings(
    service: VepService, client: FakeEnsemblClient
) -> None:
    result = await service.recode(["rs123", "NM_004006.2:c.4375C>T"], GRCH38)

    assert len(result) == 2
    assert result[0]["input"] == "rs123"
    assert result[0]["id"] == "rs123"
    assert "1-1000-A-T" in result[0]["vcf_string"]
    assert "1-1000-A-G" in result[0]["vcf_string"]
    assert result[1]["input"] == "NM_004006.2:c.4375C>T"
    assert result[1]["vcf_string"] == ["X-32389644-G-A"]
    # hgvsg aggregated across alleles too.
    assert "NC_000001.11:g.1000A>T" in result[0]["hgvsg"]


async def test_recode_default_fields(service: VepService, client: FakeEnsemblClient) -> None:
    # Omitting `fields` must request the FULL representation set, not vcf_string
    # only: pass "" so the recoder returns its default (all fields).
    await service.recode(["rs123"], GRCH38)
    assert client.recoder_post_calls[0]["fields"] == ""


async def test_recode_explicit_fields_passthrough(
    service: VepService, client: FakeEnsemblClient
) -> None:
    await service.recode(["rs123"], GRCH38, fields="hgvsg,spdi")
    assert client.recoder_post_calls[0]["fields"] == "hgvsg,spdi"


async def test_recode_echoes_inputs_in_order(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # The live recoder POST returns input=None per entry; map the caller's inputs
    # back positionally (request order is preserved upstream).
    client.recoder_post_return = [
        {"input": None, "A": {"hgvsg": ["g.1"]}},
        {"input": None, "A": {"hgvsg": ["g.2"]}},
    ]
    out = await service.recode(["NM_1.1:c.1A>T", "rs2"], GRCH38)
    assert [r["input"] for r in out] == ["NM_1.1:c.1A>T", "rs2"]


async def test_recode_fields_filter_projects_output(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # The default rs123 entry carries hgvsg + vcf_string; an explicit fields
    # filter must trim the OUTPUT to only those keys (+ identity), not just
    # forward the param upstream.
    client.recoder_post_return = [
        {"input": "rs123", "id": "rs123", "A": {"hgvsg": ["g"], "vcf_string": ["1-1-A-T"]}}
    ]
    out = await service.recode(["rs123"], GRCH38, fields="hgvsg")
    assert set(out[0]) == {"input", "id", "hgvsg"}
    assert "vcf_string" not in out[0]


async def test_recode_count_mismatch_falls_back_to_entry_input(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # If upstream returns a different number of entries than requested, do not
    # misalign: fall back to each entry's own input rather than guess.
    client.recoder_post_return = [{"input": "echoed", "A": {"hgvsg": ["g.1"]}}]
    out = await service.recode(["q1", "q2"], GRCH38)
    assert len(out) == 1
    assert out[0]["input"] == "echoed"


# --- liftover -------------------------------------------------------------


async def test_liftover_single_mapping(service: VepService, client: FakeEnsemblClient) -> None:
    result = await service.liftover("1-1000-A-T", GRCH37, GRCH38)

    assert client.assembly_map_calls[0]["region"] == "1:1000..1000"
    assert client.assembly_map_calls[0]["from_build"] == GRCH37
    assert result["lifted"] == "1-1064-A-T"
    assert result["from_assembly"] == "GRCh37"
    assert result["to_assembly"] == "GRCh38"
    assert result["input"] == "1-1000-A-T"
    assert result["mapped_region"] == "1:1064"
    assert result["warnings"] == []


async def test_liftover_keeps_alleles_when_ref_matches(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # Target-assembly REF equals the carried REF (A) -> full CHR-POS-REF-ALT, no warning.
    client.sequence_region_ref_return = "A"
    result = await service.liftover("1-1000-A-T", GRCH37, GRCH38)
    assert result["lifted"] == "1-1064-A-T"
    assert result["warnings"] == []
    # The lifted locus (target build) was the one validated.
    assert client.sequence_region_ref_calls[-1] == {"chrom": "1", "pos": 1064, "build": GRCH38}


async def test_liftover_validates_the_whole_multi_base_ref(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.sequence_region_ref_return = "AT"
    result = await service.liftover("1-1000-AT-A", GRCH37, GRCH38)
    assert client.sequence_region_ref_length == 2
    assert result["lifted"] == "1-1064-AT-A"
    assert result["warnings"] == []


async def test_liftover_drops_alleles_and_warns_on_ref_mismatch(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # Target-assembly REF (C) disagrees with the carried REF (A): the alleles are
    # unverifiable, so return coordinate-only + a ref_not_validated warning.
    client.sequence_region_ref_return = "C"
    result = await service.liftover("1-1000-A-T", GRCH37, GRCH38)
    assert result["lifted"] == "1-1064"  # coordinate-only
    assert result["warnings"][0]["code"] == "ref_not_validated"
    assert result["warnings"][0]["context"] == {"expected_ref": "C", "carried_ref": "A"}


async def test_liftover_skips_validation_when_disabled(
    client: FakeEnsemblClient, settings: Settings
) -> None:
    no_validate = settings.model_copy(update={"LIFTOVER_VALIDATE_REF": False})
    svc = VepService(client, no_validate)  # type: ignore[arg-type]
    client.sequence_region_ref_return = "C"  # would mismatch, but validation is off
    result = await svc.liftover("1-1000-A-T", GRCH37, GRCH38)
    assert result["lifted"] == "1-1064-A-T"
    assert result["warnings"] == []
    assert client.sequence_region_ref_calls == []  # not even queried


async def test_liftover_no_mapping_raises_not_found(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.assembly_map_return = deepcopy(ASSEMBLY_MAP_NONE)
    with pytest.raises(DataNotFoundError):
        await service.liftover("1-1000-A-T", GRCH37, GRCH38)


async def test_liftover_ambiguous_mapping_raises(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.assembly_map_return = deepcopy(ASSEMBLY_MAP_AMBIGUOUS)
    with pytest.raises(AmbiguousMappingError):
        await service.liftover("1-1000-A-T", GRCH37, GRCH38)


async def test_liftover_rsid_raises_unsupported(
    service: VepService, client: FakeEnsemblClient
) -> None:
    with pytest.raises(UnsupportedContigError):
        await service.liftover("rs123", GRCH37, GRCH38)
    assert client.assembly_map_calls == []


async def test_liftover_hgvs_raises_unsupported(
    service: VepService, client: FakeEnsemblClient
) -> None:
    with pytest.raises(UnsupportedContigError):
        await service.liftover("NM_004006.2:c.4375C>T", GRCH37, GRCH38)


# --- caching --------------------------------------------------------------


async def test_resolve_is_cached(service: VepService, client: FakeEnsemblClient) -> None:
    first = await service.resolve("1-1000-A-T", GRCH38)
    second = await service.resolve("1-1000-A-T", GRCH38)
    assert first == second
    # Second identical call must be served from cache (client untouched).
    assert len(client.vep_region_post_calls) == 1


async def test_resolve_sets_cache_status_hit_on_repeat(
    service: VepService, client: FakeEnsemblClient
) -> None:
    from vep_link.observability import telemetry as t

    t.reset()
    await service.resolve("1-1000-A-T", GRCH38)
    assert t.get_cache_status() == "miss"
    t.reset()
    await service.resolve("1-1000-A-T", GRCH38)
    assert t.get_cache_status() == "hit"


async def test_annotate_is_cached(service: VepService, client: FakeEnsemblClient) -> None:
    await service.annotate("1-1000-A-T", GRCH38, vep_options={"CADD": "1"})
    await service.annotate("1-1000-A-T", GRCH38, vep_options={"CADD": "1"})
    assert len(client.vep_region_post_calls) == 1


async def test_recode_is_cached(service: VepService, client: FakeEnsemblClient) -> None:
    await service.recode(["rs123"], GRCH38)
    await service.recode(["rs123"], GRCH38)
    assert len(client.recoder_post_calls) == 1


async def test_cache_distinguishes_options(service: VepService, client: FakeEnsemblClient) -> None:
    await service.annotate("1-1000-A-T", GRCH38, vep_options={"CADD": "1"})
    await service.annotate("1-1000-A-T", GRCH38, vep_options={"SpliceAI": "1"})
    # Different options -> different cache keys -> two upstream calls.
    assert len(client.vep_region_post_calls) == 2


# --- aclose ---------------------------------------------------------------


async def test_aclose_closes_client(service: VepService, client: FakeEnsemblClient) -> None:
    await service.aclose()
    assert client.closed is True


# --- HGVS recoder fallback (#111) ------------------------------------------


async def test_hgvs_resolves_via_vep_when_recoder_unreachable(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.recoder_get_error = UpstreamTimeoutError("recoder timed out")
    client.vep_hgvs_vcf_return = [{"input": "NM_006576.4:c.1273C>A", "vcf_string": "1-1000-A-T"}]
    result = await service.resolve("NM_006576.4:c.1273C>A", GRCH38)
    assert client.vep_hgvs_vcf_calls == ["NM_006576.4:c.1273C>A"]
    assert result["variants"][0]["variant_id"] == "1-1000-A-T"
    # The fixture's transcripts do not include NM_006576.4, so that is flagged too.
    assert [w["code"] for w in result["warnings"]] == [
        "resolved_via_vep_hgvs",
        "requested_transcript_not_found",
    ]


async def test_rsid_recoder_failure_does_not_use_hgvs_fallback(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.recoder_get_error = EnsemblApiError("recoder 500")
    with pytest.raises(EnsemblApiError):
        await service.resolve("rs6025", GRCH38)
    assert client.vep_hgvs_vcf_calls == []


async def test_both_hgvs_paths_failing_names_a_usable_fallback(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.recoder_get_error = UpstreamTimeoutError("recoder timed out")
    client.vep_hgvs_vcf_error = EnsemblApiError("vep 503")
    with pytest.raises(UpstreamTimeoutError, match="clinvar_get_variant"):
        await service.annotate("NM_006576.4:c.1273C>A", GRCH38)


async def test_hgvs_fallback_input_error_is_surfaced(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # VEP can say *why* the HGVS is wrong even when the recoder only timed out.
    client.recoder_get_error = UpstreamTimeoutError("recoder timed out")
    client.vep_hgvs_vcf_error = UpstreamInputError("unknown transcript version")
    with pytest.raises(UpstreamInputError):
        await service.resolve("NM_001256054.2:c.-45+163G>A", GRCH38)


# --- batch concurrency + deadline (#114) -----------------------------------


async def test_batch_of_200_slow_recodes_returns_partial_results_within_deadline(
    settings: Settings, client: FakeEnsemblClient
) -> None:
    fast = settings.model_copy(update={"BATCH_DEADLINE_SECONDS": 0.5})
    svc = VepService(client, fast)  # type: ignore[arg-type]
    client.recoder_get_return = [{"input": "x", "A": {"vcf_string": ["1-1000-A-T"]}}]
    in_flight = peak = 0

    async def slow_recoder(variant: str, build: GenomeBuild, **_: Any) -> Any:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            # Most inputs answer in 10 ms; every 10th hangs like a stalled recoder.
            await asyncio.sleep(30 if int(variant[2:]) % 10 == 0 else 0.01)
        finally:
            in_flight -= 1
        return client.recoder_get_return

    client.recoder_get = slow_recoder  # type: ignore[method-assign]
    inputs = [f"rs{i}" for i in range(1, 201)]
    start = time.perf_counter()
    result = await svc.annotate_batch(inputs, GRCH38)
    assert time.perf_counter() - start < 2.0
    assert result["summary"]["requested"] == 200
    assert result["summary"]["annotated"] > 0
    assert result["summary"]["annotated"] + result["summary"]["failed"] == 200
    late = [e for e in result["errors"] if e.get("error_subcode") == "upstream_timeout"]
    assert late and all(e["error_code"] == "upstream_unavailable" for e in late)
    # Every input starts at once so the client can coalesce them into one POST (#130).
    assert peak == 200
    assert in_flight == 0  # nothing left running after the deadline


async def test_annotate_batch_expands_multi_allelic_input_to_every_alt(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # rs6025 has two ALTs; the batch must not silently keep only the first.
    client.recoder_get_return = [
        {
            "input": "rs6025",
            "A": {"vcf_string": ["1-1000-A-C"]},
            "T": {"vcf_string": ["1-1000-A-T"]},
        }
    ]
    client.vep_region_post_return = [
        _vep_record("1 1000 . A C . . ."),
        _vep_record("1 1000 . A T . . ."),
    ]
    result = await service.annotate_batch(["rs6025", "1-1000-A-T"], GRCH38)
    rs_rows = [r["variant_id"] for r in result["results"] if r["input"] == "rs6025"]
    assert rs_rows == ["1-1000-A-C", "1-1000-A-T"]
    assert result["summary"] == {"requested": 2, "annotated": 2, "failed": 0, "result_rows": 3}


async def test_hgvs_recoder_plus_fallback_stay_within_one_overall_deadline(
    service: VepService, client: FakeEnsemblClient, settings: Settings
) -> None:
    """Recoder uses its short cap and recoder + fallback never exceed one overall budget (#140)."""
    client.recoder_get_error = UpstreamTimeoutError("recoder timed out")
    client.vep_hgvs_vcf_return = [{"vcf_string": "1-1000-A-T"}]
    await service.resolve("NM_006576.4:c.1273C>A", GRCH38)
    overall = settings.OVERALL_DEADLINE_SECONDS
    reserve = settings.HGVS_FALLBACK_DEADLINE_SECONDS
    recoder_cap = settings.HGVS_RECODER_DEADLINE_SECONDS
    assert client.recoder_get_calls[0]["deadline"] == min(recoder_cap, overall - reserve)
    assert client.recoder_get_calls[0]["deadline"] + client.vep_hgvs_vcf_deadline <= overall
    assert reserve <= client.vep_hgvs_vcf_deadline <= overall


async def test_hgvs_recoder_blocked_does_not_call_vep_hgvs_fallback(
    service: VepService, client: FakeEnsemblClient
) -> None:
    """HTTP 401/403 refusal on recoder must not hit the same blocked host again (#129)."""
    client.recoder_get_error = UpstreamBlockedError("Ensembl refused this server (HTTP 403)")
    with pytest.raises(UpstreamBlockedError, match="refused"):
        await service.annotate("NM_006576.4:c.1273C>A", GRCH38)
    assert client.vep_hgvs_vcf_calls == []


async def test_hgvs_fallback_warning_records_elapsed_ms(
    service: VepService, client: FakeEnsemblClient
) -> None:
    """Fallback warning reports recoder and fallback step timings (#140)."""
    client.recoder_get_error = UpstreamTimeoutError("recoder timed out")
    client.vep_hgvs_vcf_return = [{"vcf_string": "1-1000-A-T"}]
    result = await service.annotate("NM_006576.4:c.1273C>A", GRCH38)
    warning = next(w for w in result["warnings"] if w["code"] == "resolved_via_vep_hgvs")
    assert isinstance(warning["context"]["recoder_elapsed_ms"], int)
    assert warning["context"]["recoder_elapsed_ms"] >= 0
    assert isinstance(warning["context"]["fallback_elapsed_ms"], int)
    assert warning["context"]["fallback_elapsed_ms"] >= 0
    assert "ms" in warning["message"]


async def test_recoder_results_are_cached_across_resolve_and_annotate(
    service: VepService, client: FakeEnsemblClient
) -> None:
    """Recoding the same variant for resolve, annotate, and options reuses the recoder cache (#140)."""
    client.recoder_get_return = [
        {"id": "rs123", "input": "rs123", "A": {"vcf_string": ["1-1000-A-T"]}}
    ]
    await service.resolve("rs123", GRCH38)
    await service.annotate("rs123", GRCH38)
    await service.annotate("rs123", GRCH38, vep_options={"SpliceAI": "1"})
    assert len(client.recoder_get_calls) == 1


# --- D3: the batch deadline covers EVERY phase, inside the hard per-call cap ---

_ACCEPTANCE_BATCH = ["rs6025", "rs1799963", "NM_006576.4:c.1273C>A", "GGGGCC[2]", "not-a-variant"]


@pytest.mark.parametrize("slow_phase", ["recode", "vep_post"])
async def test_acceptance_batch_returns_finished_results_when_one_input_hangs(
    settings: Settings, client: FakeEnsemblClient, slow_phase: str
) -> None:
    """The 2026-11-12 acceptance batch: rs1799963 never answers (in either phase).

    Before the fix the final VEP POST ran outside any batch deadline, so the
    hard per-call cap threw the whole batch away. Fake latency only: the stuck
    call waits on an Event that is never set; everything else answers at once.
    """
    deadline = 0.5
    svc = VepService(client, settings.model_copy(update={"BATCH_DEADLINE_SECONDS": deadline}))  # type: ignore[arg-type]
    recoded = {
        "rs6025": [
            {"A": {"vcf_string": ["1-169549811-C-A"]}, "T": {"vcf_string": ["1-169549811-C-T"]}}
        ],
        "rs1799963": [{"A": {"vcf_string": ["11-46739505-G-A"]}}],
        "NM_006576.4:c.1273C>A": [{"T": {"vcf_string": ["12-57807649-G-T"]}}],
    }
    never = asyncio.Event()

    async def fake_recoder(variant: str, build: GenomeBuild, **_: Any) -> Any:
        if variant == "not-a-variant":
            raise UpstreamInputError("Ensembl found no variant for this identifier")
        if variant == "rs1799963" and slow_phase == "recode":
            await never.wait()
        return recoded[variant]

    async def fake_vep_post(lines: list[str], build: GenomeBuild, **_: Any) -> Any:
        if slow_phase == "vep_post" and any(line.startswith("11 46739505") for line in lines):
            await never.wait()
        return [_vep_record(line) for line in lines]

    client.recoder_get = fake_recoder  # type: ignore[method-assign]
    client.vep_region_post = fake_vep_post  # type: ignore[method-assign]

    # Stand-in for the hard per-call cap: must never be what ends the batch.
    async with asyncio.timeout(deadline * 4):
        result = await svc.annotate_batch(_ACCEPTANCE_BATCH, GRCH38)

    assert [r["input"] for r in result["results"]] == [
        "rs6025",
        "rs6025",
        "NM_006576.4:c.1273C>A",
    ]
    errors = {e["input"]: (e["error_code"], e.get("error_subcode")) for e in result["errors"]}
    assert errors["rs1799963"] == ("upstream_unavailable", "upstream_timeout")
    assert errors["GGGGCC[2]"][0] == "invalid_input"
    assert errors["not-a-variant"][0] == "invalid_input"
    assert result["summary"] == {
        "requested": 5,
        "annotated": 2,
        "failed": 3,
        "result_rows": 3,
    }


def test_batch_deadline_must_stay_inside_the_hard_per_call_cap() -> None:
    from pydantic import ValidationError

    from vep_link.mcp.errors import TOOL_DEADLINE_SECONDS

    assert Settings().BATCH_DEADLINE_SECONDS < TOOL_DEADLINE_SECONDS
    with pytest.raises(ValidationError):
        Settings(BATCH_DEADLINE_SECONDS=TOOL_DEADLINE_SECONDS)


# --- requested transcript not among VEP's transcripts --------------------


async def test_annotate_warns_when_requested_transcript_unmatched(
    service: VepService, client: FakeEnsemblClient
) -> None:
    # Non-MANE RefSeq the VEP (Ensembl) transcript set does not carry: never a silent MANE answer.
    client.recoder_get_error = UpstreamTimeoutError("recoder timed out")
    client.vep_hgvs_vcf_return = [{"input": "NM_999999.1:c.1A>T", "vcf_string": "1-1000-A-T"}]
    result = await service.annotate("NM_999999.1:c.1A>T", GRCH38)
    ann = result["variants"][0]
    assert ann["requested_transcript_matched"] is False
    warning = next(w for w in result["warnings"] if w["code"] == "requested_transcript_not_found")
    assert warning["context"]["requested_transcript"] == "NM_999999.1"
    assert warning["context"]["chosen_transcript"] == "ENST00000123456"
    assert warning["context"]["chosen_mane_select"] == "NM_004006.2"


async def test_annotate_no_warning_when_requested_transcript_matches(
    service: VepService, client: FakeEnsemblClient
) -> None:
    client.recoder_get_error = UpstreamTimeoutError("recoder timed out")
    client.vep_hgvs_vcf_return = [{"input": "NM_004006.2:c.1A>T", "vcf_string": "1-1000-A-T"}]
    result = await service.annotate("NM_004006.2:c.1A>T", GRCH38)
    assert result["variants"][0]["requested_transcript_matched"] is True
    assert "requested_transcript_not_found" not in [w["code"] for w in result["warnings"]]
