"""Clinical actionability tools: get_gene_actionability + search_actionability.

Snapshot-backed adult/pediatric assertions (status, release, SEPIO IRIs); with
``include_detail=true`` the gene tool fetches the live SEPIO assertion document
for the requested context. Every record carries the actionability permalink + a
verbatim ``recommended_citation``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from clingen_link.mcp.annotations import READ_ONLY_OPEN_WORLD
from clingen_link.mcp.envelope import build_meta, data_version_for, pagination
from clingen_link.mcp.errors import McpErrorContext, ToolReturn, run_mcp_tool
from clingen_link.mcp.filters import Identifier, ensure_gene, ensure_identifier, gene_miss
from clingen_link.mcp.next_commands import cmd
from clingen_link.mcp.patterns import GENE_ARG_PATTERN
from clingen_link.mcp.service_adapters import ClingenServices
from clingen_link.mcp.shaping import (
    collect_fenced_objects,
    fence_untrusted_blob,
    shape_records,
    truncated_block,
)
from clingen_link.mcp.untrusted_content import enforce_untrusted_text_limits

_RESPONSE_MODE = Literal["minimal", "compact", "standard", "full"]

# TOOL-SURFACE-BUDGET v1 (B1/B2): outputSchema is suppressed on every tool. It was 60% of
# this server's 14,519-token surface — a per-request tax on a field the MCP spec makes
# OPTIONAL and no model reads. `structuredContent` is unaffected: FastMCP still emits it for
# any dict return, and every tool here returns the dict envelope.
_CONTEXT = Literal["Adult", "Pediatric"]

# Identifier + vocabulary filters, validated against the snapshot before the search runs.
_DISEASE = Identifier(
    param="disease",
    table="actionability_fts",
    column="disease",
    match="fts",
    resolver="search_actionability (a broader disease term)",
)
# `assertion` filters the curation STATUS of the adult/pediatric assertion. It is a CLOSED
# vocabulary, so it is declared as a schema enum (finding 4) — an arbitrary string is now
# rejected by validation before the tool body runs, not merely at runtime. The value set is the
# union of the two status columns in the snapshot; test_closed_enums_are_supersets_of_data proves
# the enum stays a superset of the data on every rebuild (issue #46).
_ACTIONABILITY_STATUS = Literal[
    "Entered",
    "In Preparation",
    "Released",
    "Released - Under Revision",
    "Retracted",
]


def register_actionability_tools(
    mcp: FastMCP, *, service_factory: Callable[[], ClingenServices]
) -> None:
    """Register get_gene_actionability + search_actionability on ``mcp``."""

    @mcp.tool(
        name="get_gene_actionability",
        title="Get Clinical Actionability",
        annotations=READ_ONLY_OPEN_WORLD,
        output_schema=None,
        tags={"actionability"},
    )
    async def get_gene_actionability(
        gene_symbol: Annotated[
            str,
            Field(
                description="Gene symbol or HGNC id (resolve with search_genes first).",
                min_length=1,
                max_length=64,
                pattern=GENE_ARG_PATTERN,
                examples=["BRCA1", "SCN1A"],
            ),
        ],
        context: Annotated[
            _CONTEXT,
            Field(description="Adult (default) or Pediatric assertion context."),
        ] = "Adult",
        include_detail: Annotated[
            bool,
            Field(
                description="Fetch the live SEPIO assertion document for each curation in the "
                "requested context (extra upstream calls). False (default) returns snapshot rows."
            ),
        ] = False,
        response_mode: Annotated[
            _RESPONSE_MODE,
            Field(description="compact (default) trims SEPIO IRIs; full keeps everything."),
        ] = "compact",
    ) -> ToolReturn:
        """Use this for ClinGen clinical actionability of a gene: adult/pediatric assertion status, release, disease, and SEPIO links. Set include_detail=true to fetch the live SEPIO assertion document for the chosen context. Resolve free text with search_genes first. Returns snapshot ~1-4kB; include_detail adds the live SEPIO payload."""

        async def call() -> dict[str, Any]:
            services = service_factory()
            symbol = services.gene.resolve(gene_symbol)
            if symbol is None:
                raise gene_miss(gene_symbol, f"Gene '{gene_symbol}'")
            models = await services.actionability.for_gene(symbol, context=context)
            # The gene resolved; an empty domain is success+0 (not not_found) — reserved for a gene
            # absent from the index entirely (assessment M5).
            records = shape_records(models, domain="actionability", response_mode=response_mode)
            # `minimal` is the identifiers-only tier (Response-Envelope v1), so the live SEPIO
            # document is not attached there — hanging a multi-kB blob off a "minimal" record
            # would contradict the mode the caller asked for.
            if include_detail and response_mode != "minimal":
                for model, record in zip(models, records, strict=True):
                    # Some curations exist in one context only; upstream answers 5xx for the
                    # other, which would fail the whole call over a document that is not there.
                    adult, pediatric = model.adult_sepio_iri, model.pediatric_sepio_iri
                    wanted, other = (adult, pediatric) if context == "Adult" else (pediatric, adult)
                    if wanted is None and other is not None:
                        continue
                    # The live SEPIO document is raw upstream JSON with nested external
                    # prose; fence the whole blob as one opaque untrusted_text object
                    # (typed + size-bounded) rather than passing the raw payload through.
                    detail = await services.actionability.sepio_detail(model.doc_id, context)
                    record["sepio_detail"] = fence_untrusted_blob(
                        detail, source="clingen", record_id=f"{model.doc_id}#{context}"
                    ).model_dump(mode="json")
                # Whole-response v1.1 limit backstop over the fenced SEPIO blobs.
                enforce_untrusted_text_limits(collect_fenced_objects(records), max_objects=10000)
            citation = models[0].recommended_citation if models else None
            headline = (
                f"{symbol}: {len(models)} actionability curation(s) ({context} context)."
                if models
                else f"{symbol}: no ClinGen actionability curation in the {context} context."
            )
            return {
                "headline": headline,
                "records": records,
                "total": len(models),
                "context": context,
                "recommended_citation": citation,
                "_meta": build_meta(
                    data_version=data_version_for(services.meta(), "actionability"),
                    next_commands=[
                        cmd("get_gene_summary", gene_symbol=symbol),
                        cmd("get_gene_validity", gene_symbol=symbol),
                    ],
                    record_count=len(models),
                ),
            }

        return await run_mcp_tool(
            "get_gene_actionability",
            call,
            context=McpErrorContext(tool_name="get_gene_actionability", gene=gene_symbol),
        )

    @mcp.tool(
        name="search_actionability",
        title="Search Clinical Actionability",
        annotations=READ_ONLY_OPEN_WORLD,
        output_schema=None,
        tags={"actionability"},
    )
    async def search_actionability(
        disease: Annotated[
            str | None,
            Field(description="Free-text disease name (FTS).", examples=["melanoma"]),
        ] = None,
        gene_symbol: Annotated[
            str | None,
            Field(description="Gene symbol that the curation lists.", examples=["SCN1A"]),
        ] = None,
        context: Annotated[
            _CONTEXT | None,
            Field(description="Seed the citation with this assertion context."),
        ] = None,
        assertion: Annotated[
            _ACTIONABILITY_STATUS | None,
            Field(
                description=(
                    "Curation status of the adult OR pediatric assertion to filter by "
                    "(e.g. 'Released'). A value outside the enum is rejected by validation."
                ),
                examples=["Released"],
            ),
        ] = None,
        page: Annotated[int, Field(ge=1, le=1000, description="1-based page number.")] = 1,
        size: Annotated[int, Field(ge=1, le=100, description="Page size (max 100).")] = 25,
        response_mode: Annotated[
            _RESPONSE_MODE,
            Field(description="compact (default) trims SEPIO IRIs; full keeps everything."),
        ] = "compact",
    ) -> ToolReturn:
        """Use this to search ClinGen clinical actionability by disease text or gene. Paginated; a `truncated` block appears when more matches exist. Each record carries the actionability permalink + recommended_citation. Returns ~2-8kB."""

        async def call() -> dict[str, Any]:
            services = service_factory()
            resolved_gene = ensure_gene(services.store, gene_symbol)
            ensure_identifier(services.store, _DISEASE, disease)
            # `assertion` is a schema enum now, so validation rejects out-of-vocabulary values
            # before this body runs — no runtime ensure_vocabulary needed.
            models, total = await services.actionability.search(
                text=disease,
                gene=resolved_gene,
                status=assertion,
                page=page,
                size=size,
            )
            records = shape_records(models, domain="actionability", response_mode=response_mode)
            shown = len(records)
            dropped = max(0, total - (page - 1) * size - shown)
            citation = models[0].recommended_citation if models else None
            trunc = (
                truncated_block(
                    kind="pagination",
                    dropped=dropped,
                    to_restore=f"page={page + 1}",
                    to_disable="raise size",
                    filter_applied={
                        k: v
                        for k, v in {"disease": disease, "gene_symbol": gene_symbol}.items()
                        if v
                    },
                )
                if dropped > 0
                else None
            )
            first_gene = next(
                (g for m in models for g in m.genes if g), resolved_gene or gene_symbol
            )
            next_commands = (
                [cmd("get_gene_actionability", gene_symbol=first_gene)]
                if first_gene
                else [cmd("get_server_capabilities")]
            )
            return {
                "headline": f"{total} actionability curation(s) match (page {page}, showing {shown}).",
                "records": records,
                "total": total,
                "page": page,
                "size": size,
                "context": context,
                "recommended_citation": citation,
                "_meta": build_meta(
                    data_version=data_version_for(services.meta(), "actionability"),
                    next_commands=next_commands,
                    record_count=shown,
                    pagination_block=pagination(total=total, page=page, size=size, shown=shown),
                    truncated=trunc,
                ),
            }

        return await run_mcp_tool(
            "search_actionability",
            call,
            context=McpErrorContext(
                tool_name="search_actionability", gene=gene_symbol, disease=disease
            ),
        )
