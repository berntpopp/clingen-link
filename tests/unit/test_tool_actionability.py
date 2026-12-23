"""Tests for the clinical actionability tools (Task 4.5)."""

from __future__ import annotations

import httpx
import pytest
import respx
from fastmcp import FastMCP

from tests.conftest import ACTION_TEST_BASE

pytestmark = pytest.mark.asyncio


async def _call(mcp: FastMCP, name: str, args: dict[str, object]) -> dict[str, object]:
    result = await mcp.call_tool(name, args)
    return result.structured_content or {}


class TestGetGeneActionability:
    async def test_snapshot_only(self, tool_mcp: FastMCP) -> None:
        payload = await _call(tool_mcp, "get_gene_actionability", {"gene_symbol": "SCN1A"})
        assert payload["success"] is True
        assert payload["context"] == "Adult"
        rec = payload["results"][0]
        assert rec["doc_id"] == "AC1034"
        assert rec["recommended_citation"].startswith("ClinGen Clinical Actionability")
        assert "sepio_detail" not in rec
        assert "recommended_citation" not in payload["_meta"]

    async def test_pediatric_context_citation(self, tool_mcp: FastMCP) -> None:
        payload = await _call(
            tool_mcp, "get_gene_actionability", {"gene_symbol": "SCN1A", "context": "Pediatric"}
        )
        assert payload["context"] == "Pediatric"
        assert "Pediatric:" in payload["results"][0]["recommended_citation"]

    @respx.mock
    async def test_include_detail_live(self, tool_mcp: FastMCP) -> None:
        route = respx.get(f"{ACTION_TEST_BASE}/Adult/api/sepio/doc/AC1034").mock(
            return_value=httpx.Response(200, json={"docId": "AC1034", "@type": "SepioDoc"})
        )
        payload = await _call(
            tool_mcp, "get_gene_actionability", {"gene_symbol": "SCN1A", "include_detail": True}
        )
        assert payload["success"] is True
        # The raw live SEPIO blob is fenced as one v1.1 untrusted_text object, not passed
        # through raw: its docId now lives inside the fenced .text, not as a sibling key.
        sepio = payload["results"][0]["sepio_detail"]
        assert sepio["kind"] == "untrusted_text"
        assert "AC1034" in sepio["text"]
        assert "docId" not in sepio
        assert route.called

    @respx.mock
    async def test_include_detail_minimal_is_valid(self, tool_mcp: FastMCP) -> None:
        # minimal is the identifiers-only tier: the records survive (they are no longer dropped,
        # issue #46) but the multi-kB live SEPIO blob is not attached to them.
        route = respx.get(f"{ACTION_TEST_BASE}/Adult/api/sepio/doc/AC1034").mock(
            return_value=httpx.Response(200, json={"docId": "AC1034"})
        )
        payload = await _call(
            tool_mcp,
            "get_gene_actionability",
            {"gene_symbol": "SCN1A", "include_detail": True, "response_mode": "minimal"},
        )
        assert payload["success"] is True
        assert payload["total"] >= 1
        records = payload["results"]
        assert records and all("doc_id" in r for r in records)
        assert all("sepio_detail" not in r for r in records)
        # minimal carries no per-record bodies, so no live SEPIO fetch is made.
        assert not route.called

    @respx.mock
    async def test_include_detail_skips_a_context_the_curation_lacks(
        self, tool_mcp: FastMCP, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Some curations exist in one context only (ClinGen AC1018 has no Adult document and
        # upstream answers 500 for it). That must not fail the snapshot rows with it.
        from clingen_link.services.actionability_service import ActionabilityService

        original = ActionabilityService.for_gene

        async def without_adult(self: ActionabilityService, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            models = await original(self, *args, **kwargs)  # type: ignore[arg-type]
            return [
                m.model_copy(update={"adult_sepio_iri": None, "pediatric_sepio_iri": "iri"})
                for m in models
            ]

        monkeypatch.setattr(ActionabilityService, "for_gene", without_adult)
        route = respx.get(f"{ACTION_TEST_BASE}/Adult/api/sepio/doc/AC1034").mock(
            return_value=httpx.Response(500)
        )
        payload = await _call(
            tool_mcp, "get_gene_actionability", {"gene_symbol": "SCN1A", "include_detail": True}
        )
        assert payload["success"] is True
        assert payload["results"][0]["doc_id"] == "AC1034"
        assert "sepio_detail" not in payload["results"][0]
        assert not route.called

    async def test_resolvable_gene_no_curation_is_success_zero(self, tool_mcp: FastMCP) -> None:
        # M5: AARS1 resolves but has no actionability curation → success+0, not not_found.
        payload = await _call(tool_mcp, "get_gene_actionability", {"gene_symbol": "AARS1"})
        assert payload["success"] is True
        assert payload["total"] == 0
        assert payload["results"] == []

    async def test_unknown_gene_not_found(self, tool_mcp: FastMCP) -> None:
        payload = await _call(tool_mcp, "get_gene_actionability", {"gene_symbol": "ZZZNOPE"})
        assert payload["success"] is False
        assert payload["fallback_tool"] == "get_server_capabilities"


class TestSearchActionability:
    async def test_disease_search(self, tool_mcp: FastMCP) -> None:
        payload = await _call(tool_mcp, "search_actionability", {"disease": "melanoma"})
        assert payload["success"] is True
        assert payload["total"] == 1
        assert payload["results"][0]["doc_id"] == "AC1060"

    async def test_gene_search(self, tool_mcp: FastMCP) -> None:
        payload = await _call(tool_mcp, "search_actionability", {"gene_symbol": "SCN1A"})
        assert payload["total"] >= 1
        assert any("SCN1A" in r["genes"] for r in payload["results"])

    async def test_next_commands_non_empty(self, tool_mcp: FastMCP) -> None:
        payload = await _call(tool_mcp, "search_actionability", {"gene_symbol": "SCN1A"})
        for c in payload["_meta"]["next_commands"]:
            assert c["tool"] and c["arguments"]
