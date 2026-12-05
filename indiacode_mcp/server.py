"""MCP server (connector) for India Code, the official repository of Indian legislation."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from typing import Annotated, Any, Literal

from pydantic import Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .client import (
    COLLECTION_TO_TYPE,
    DOCUMENT_TYPES,
    JURISDICTIONS,
    SITE,
    IndiaCodeClient,
    IndiaCodeError,
    escape_query,
    first,
    html_to_text,
    natural_key,
    normalize_jurisdiction,
    normalize_section_number,
    page_url,
)

INSTRUCTIONS = f"""\
India Code ({SITE}) is the Government of India's official, public repository of Central
and State legislation: Acts with their full section-by-section text, and the rules,
regulations, notifications, orders, ordinances, circulars, statutes and schedules made
under them.

How to use these tools:
1. search_india_code finds documents. Start with document_type "act" to find an Act, or
   "section" to find provisions on a topic across all Acts. Use jurisdiction "CENTRAL" for
   Acts of Parliament; many States also host copies of Central Acts they have adopted.
2. get_act gives an Act's details, preamble and its table of contents (every section with
   its heading), plus how many rules, notifications etc. are linked to it.
3. get_section returns the full text and footnotes of one section of an Act.
4. To list an Act's rules, notifications and the like, call search_india_code with its
   act_id and the document_type you want (query may be left empty).
5. read_document returns the full text of any document, including the PDF of a rule or
   notification, in pages of text.

Cite the India Code link ("url") for every provision you quote. Section text comes from
India Code's consolidated version and carries footnotes recording amendments; it can lag
recent amendments, so say so when currency matters and point to the official PDF.
Quote statutory text exactly as returned; do not paraphrase it as if it were the text.
"""

mcp = MCPServer(
    name="India Code",
    title="India Code (Indian legislation)",
    description="Search and read Central and State Acts, sections, rules and notifications from indiacode.gov.in.",
    instructions=INSTRUCTIONS,
    website_url=SITE,
    version="0.1.0",
)

_client: IndiaCodeClient | None = None


def client() -> IndiaCodeClient:
    global _client
    if _client is None:
        _client = IndiaCodeClient()
    return _client


READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

DocType = Literal[
    "act", "section", "rule", "regulation", "notification", "order", "ordinance",
    "central_ordinance", "circular", "statute", "schedule", "form", "amendment", "any",
]
SORTS = {
    "relevance": None,
    "newest": "dc.date.issued,DESC",
    "oldest": "dc.date.issued,ASC",
    "title": "dc.title,ASC",
}


def _summarize(item: dict[str, Any], with_preview: bool = True) -> dict[str, Any]:
    md = item.get("metadata", {})
    collection = first(md, "dc.identifier.collection")
    out: dict[str, Any] = {
        "title": item.get("name") or first(md, "dc.title"),
        "document_type": COLLECTION_TO_TYPE.get(collection or "", (collection or "").lower() or None),
        "jurisdiction": first(md, "dc.identifier.state_name"),
        "date": first(md, "dc.date.issued"),
        "act_id": first(md, "dc.identifier.act_id"),
        "id": item.get("uuid"),
        "url": page_url(item.get("handle"), item.get("uuid")),
    }
    if collection == "ACT":
        out["act_number"] = first(md, "dc.identifier.act_number")
        out["ministry"] = first(md, "dc.identifier.ministry_name")
    else:
        out["act_name"] = first(md, "dc.identifier.act_name")
    if collection == "SECTION":
        out["section_number"] = first(md, "dc.identifier.section_number")
        if with_preview:
            text = html_to_text(first(md, "dc.identifier.section_page_note"))
            if text:
                out["preview"] = text[:280] + ("…" if len(text) > 280 else "")
    for k in ("dc.identifier.repealed", "dc.identifier.act_repealed"):
        if first(md, k) == "true":
            out["repealed"] = True
    return {k: v for k, v in out.items() if v not in (None, "")}


def _err(e: Exception) -> ToolError:
    return ToolError(str(e))


@mcp.tool(annotations=READ_ONLY)
async def search_india_code(
    query: Annotated[str, Field(description="Words to look for, e.g. 'information technology act', 'punishment for murder', 'intermediary guidelines'. Titles are weighted above body text. Leave empty to list everything that matches the filters.")] = "",
    document_type: Annotated[DocType, Field(description="Kind of document. 'act' for Acts, 'section' for individual provisions of Acts, 'rule'/'regulation'/'notification'/'order'/... for subordinate legislation, 'amendment' for amending Acts, 'any' for all.")] = "act",
    jurisdiction: Annotated[str | None, Field(description="'CENTRAL' for Acts of Parliament and Central rules, or a State/UT name such as 'Maharashtra', 'Delhi', 'Tamil Nadu'. Omit for all.")] = None,
    act_id: Annotated[str | None, Field(description="Limit to documents under one Act, using the act_id from a search result or get_act (e.g. to list an Act's rules or notifications).")] = None,
    year_from: Annotated[int | None, Field(description="Earliest year of enactment or issue.", ge=1700, le=2100)] = None,
    year_to: Annotated[int | None, Field(description="Latest year of enactment or issue.", ge=1700, le=2100)] = None,
    sort: Annotated[Literal["relevance", "newest", "oldest", "title"], Field(description="Result order.")] = "relevance",
    page: Annotated[int, Field(description="Results page, starting at 1.", ge=1)] = 1,
    page_size: Annotated[int, Field(description="Results per page.", ge=1, le=50)] = 10,
) -> dict[str, Any]:
    """Search India Code for Acts, sections, rules, regulations, notifications and other legislation.

    Returns matching documents with their India Code link, jurisdiction, date and act_id.
    Section results include a short preview of the text.
    """
    filters: list[tuple[str, str]] = []
    if document_type != "any":
        filters.append(("identifier_collection", DOCUMENT_TYPES[document_type]))
    try:
        j = normalize_jurisdiction(jurisdiction)
    except IndiaCodeError as e:
        raise _err(e)
    if j:
        filters.append(("identifier_state", j))
    if act_id:
        filters.append(("act_id", act_id.strip()))
    if year_from or year_to:
        filters.append(("dateIssued", f"[{year_from or 1700} TO {year_to or 2100}]"))

    q = query.strip()
    if q and q != "*":
        esc = escape_query(q)
        solr_q = f"dc.title:({esc})^10 OR ({esc})"
    else:
        solr_q = "*"
    sort_param = SORTS[sort]
    if solr_q == "*" and sort == "relevance":
        sort_param = "dc.date.issued,DESC"

    try:
        items, pg = await client().discover(solr_q, filters, page=page - 1, size=page_size, sort=sort_param)
    except IndiaCodeError as e:
        raise _err(e)
    total = pg.get("totalElements", 0)
    result: dict[str, Any] = {
        "total_results": total,
        "page": page,
        "total_pages": pg.get("totalPages", 0),
        "results": [_summarize(it) for it in items],
    }
    if not items:
        result["hint"] = (
            "No matches. Try fewer or different words, document_type 'any', or drop the "
            "jurisdiction/year filters."
        )
    return result


@mcp.tool(annotations=READ_ONLY)
async def get_act(
    act: Annotated[str, Field(description="The Act: its act_id (AC_...), its id (UUID), its handle (e.g. 123456789/496413) or its indiacode.gov.in link. A section or rule id resolves to its parent Act.")],
    include_sections: Annotated[bool, Field(description="Include the table of contents: every section number with its heading.")] = True,
) -> dict[str, Any]:
    """Get an Act's details: title, number, dates, ministry, preamble, summary, official PDF,
    the list of its sections, and how many rules, notifications and other documents are linked to it."""
    c = client()
    try:
        item = await c.resolve(act)
        md = item.get("metadata", {})
        if first(md, "dc.identifier.collection") != "ACT":
            parent = first(md, "dc.identifier.act_id")
            if not parent:
                raise IndiaCodeError(f"{item.get('name')!r} is not an Act and has no parent Act. Use read_document for it.")
            item = await c.act_by_act_id(parent)
            md = item.get("metadata", {})
        act_id = first(md, "dc.identifier.act_id")
        tasks = [c.facet_counts("identifier_collection", [("act_id", act_id)])]
        if include_sections:
            tasks.append(c.all_children(act_id, "SECTION"))
        results = await asyncio.gather(*tasks)
    except IndiaCodeError as e:
        raise _err(e)

    counts = {COLLECTION_TO_TYPE.get(k, k.lower()): v for k, v in results[0].items() if k != "ACT"}
    files = c.files(item)
    summary = html_to_text(first(md, "dc.description.abstract"))
    history = html_to_text(first(md, "dc.legislation.history"))
    out: dict[str, Any] = {
        "title": item.get("name"),
        "long_title": first(md, "dc.title.long_title"),
        "short_name": first(md, "dc.title.keyword"),
        "act_number": first(md, "dc.identifier.act_number"),
        "year": first(md, "dc.date.act_year"),
        "enactment_date": first(md, "dc.date.enact_date"),
        "enforcement_date": first(md, "dc.date.enforcement_date"),
        "last_modified": first(md, "dc.date.last_modified"),
        "jurisdiction": first(md, "dc.identifier.state_name"),
        "ministry": first(md, "dc.identifier.ministry_name"),
        "department": first(md, "dc.identifier.department_name"),
        "repealed": first(md, "dc.identifier.repealed") == "true",
        "act_id": act_id,
        "id": item.get("uuid"),
        "url": page_url(item.get("handle"), item.get("uuid")),
        "official_pdf": files.get("ORIGINAL", []),
        "preamble": html_to_text(first(md, "dc.identifier.preamble_description")),
        "preamble_footnotes": html_to_text(first(md, "dc.identifier.preamble_footnote")),
        "summary": summary[:4000] + ("…" if len(summary) > 4000 else "") if summary else None,
        "legislative_history": history[:4000] + ("…" if len(history) > 4000 else "") if history else None,
        "linked_document_counts": counts,
    }
    refact = first(md, "dc.identifier.refact")
    if refact and refact != "0":
        out["adapted_from_act_id"] = refact
    if include_sections:
        sections = results[1]

        def order(it: dict[str, Any]) -> tuple:
            m = it.get("metadata", {})
            try:
                o = int(first(m, "dc.identifier.order_number") or 10**9)
            except ValueError:
                o = 10**9
            return (o, natural_key(first(m, "dc.identifier.section_number")))

        sections.sort(key=order)
        out["sections"] = [
            {
                "number": first(s["metadata"], "dc.identifier.section_number"),
                "heading": s.get("name"),
                "id": s.get("uuid"),
            }
            for s in sections
        ]
        if not sections:
            out["sections_note"] = (
                "India Code has no section-wise text for this Act. Use read_document with the "
                "Act's id to read the full text of its PDF."
            )
    return {k: v for k, v in out.items() if v not in (None, "", [], {})}


@mcp.tool(annotations=READ_ONLY)
async def get_section(
    act: Annotated[str, Field(description="The Act: its act_id (AC_...), id, handle or indiacode.gov.in link.")],
    section: Annotated[str, Field(description="Section number as printed, e.g. '10', '66A', '2'.")],
) -> dict[str, Any]:
    """Get the full text and footnotes of one section of an Act."""
    c = client()
    try:
        act_id = act.strip()
        if not act_id.upper().startswith("AC_"):
            item = await c.resolve(act_id)
            act_id = first(item.get("metadata", {}), "dc.identifier.act_id") or ""
            if not act_id:
                raise IndiaCodeError("That document is not linked to an Act.")
        found: list[dict[str, Any]] = []
        for candidate in normalize_section_number(section):
            found, _ = await c.discover(
                filters=[("act_id", act_id), ("identifier_collection", "SECTION"),
                         ("identifier_section_number", candidate)],
                size=5,
            )
            if found:
                break
    except IndiaCodeError as e:
        raise _err(e)
    if not found:
        raise ToolError(
            f"Section {section!r} was not found under act_id {act_id}. Call get_act to see the "
            "section numbers India Code uses for this Act."
        )
    out = [_section_payload(it) for it in found]
    return out[0] if len(out) == 1 else {"matches": out}


def _section_payload(it: dict[str, Any]) -> dict[str, Any]:
    md = it.get("metadata", {})
    res = {
        "act_name": first(md, "dc.identifier.act_name"),
        "jurisdiction": first(md, "dc.identifier.state_name"),
        "section_number": first(md, "dc.identifier.section_number"),
        "heading": it.get("name"),
        "text": html_to_text(first(md, "dc.identifier.section_page_note")),
        "footnotes": html_to_text(first(md, "dc.identifier.section_footnote")),
        "repealed": first(md, "dc.identifier.repealed") == "true",
        "act_id": first(md, "dc.identifier.act_id"),
        "id": it.get("uuid"),
        "url": page_url(it.get("handle"), it.get("uuid")),
    }
    return {k: v for k, v in res.items() if v not in (None, "")}


_SKIP_META = {
    "dc.date.accessioned", "dc.identifier.uri", "keyword_count", "dc.description.provenance",
    "dc.identifier.page_from", "dc.identifier.page_to", "dc.identifier.page_number",
    "dc.identifier.section_page_note", "dc.identifier.section_footnote",
}


@mcp.tool(annotations=READ_ONLY)
async def read_document(
    document: Annotated[str, Field(description="Any India Code document: its id (UUID), handle, indiacode.gov.in link, or an Act's act_id.")],
    offset: Annotated[int, Field(description="Character position to start reading from; use next_offset from the previous call to continue.", ge=0)] = 0,
    max_chars: Annotated[int, Field(description="Most characters of text to return in this call.", ge=1000, le=60000)] = 20000,
) -> dict[str, Any]:
    """Read the full text of any India Code document, such as the PDF of a rule, notification,
    order or whole Act, along with its details and file links. Long texts come in pages."""
    c = client()
    try:
        item = await c.resolve(document)
        md = item.get("metadata", {})
        collection = first(md, "dc.identifier.collection")
        if collection == "SECTION":
            p = _section_payload(item)
            text = p.get("text", "") + ("\n\nFootnotes:\n" + p["footnotes"] if p.get("footnotes") else "")
            source = "section text on India Code"
        else:
            text, source = await c.document_text(item)
    except IndiaCodeError as e:
        raise _err(e)

    details: dict[str, str] = {}
    for key, vals in md.items():
        if key in _SKIP_META or not vals:
            continue
        v = vals[0].get("value")
        if not v:
            continue
        if "<" in v and ">" in v:
            v = html_to_text(v)
        if len(v) > 1500:
            v = v[:1500] + "…"
        details[key.replace("dc.", "", 1)] = v

    chunk = text[offset: offset + max_chars]
    end = offset + len(chunk)
    out: dict[str, Any] = {
        **_summarize(item, with_preview=False),
        "details": details,
        "files": c.files(item).get("ORIGINAL", []),
        "text_source": source,
        "total_chars": len(text),
        "offset": offset,
        "text": chunk,
    }
    if end < len(text):
        out["next_offset"] = end
    if not text:
        out["note"] = "No machine-readable text is available; open the file link to view it."
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="India Code MCP server")
    parser.add_argument("--transport", choices=["stdio", "http"], default=os.environ.get("MCP_TRANSPORT", "stdio"))
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.transport == "stdio":
        mcp.run("stdio")
    else:
        mcp.run(
            "streamable-http",
            host=args.host,
            port=args.port,
            streamable_http_path="/mcp",
            stateless_http=True,
            json_response=True,
        )


if __name__ == "__main__":
    main()
