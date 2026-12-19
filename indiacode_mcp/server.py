"""MCP server (connector) for India Code, the official repository of Indian legislation."""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import re
from typing import Annotated, Any, Literal

from pydantic import Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .client import (
    COLLECTION_TO_TYPE,
    DOCUMENT_TYPES,
    REPEALED_CLAUSE,
    SITE,
    IndiaCodeClient,
    IndiaCodeError,
    first,
    jurisdiction_clause,
    page_url,
)
from .parsing import (
    assign_chapters,
    escape_query,
    expand_abbreviations,
    html_to_text,
    is_hindi_filename,
    latest_amending_act,
    natural_key,
    normalize_jurisdiction,
    normalize_section_number,
    order_pdfs,
    parse_repealed_title,
    rerank,
    title_key,
)

INSTRUCTIONS = f"""\
India Code ({SITE}) is the Government of India's official, public repository of Central
and State legislation: Acts with their section-by-section text, and the rules,
regulations, notifications, orders, ordinances, circulars, statutes and schedules made
under them.

How to use these tools:
1. search_india_code finds documents. Use document_type "act" to find an Act, or "section"
   to find provisions on a topic across all Acts. Common short names work (IPC, CrPC, BNS,
   IT Act, GST, IBC, ...). Without a jurisdiction, State copies of a Central Act are grouped
   under it ("also_in"). Use jurisdiction "CENTRAL" for Acts of Parliament.
2. Old repealed Acts are stored separately: search them with document_type "repealed".
   India Code keeps only their PDF; read it with read_document.
3. get_act gives an Act's details, currency information, chapter outline and a page of its
   sections (pass chapter="II" for one chapter, or section_page for later pages), plus how
   many rules, notifications etc. are linked to it.
4. get_section returns the full text and footnotes of one section.
5. To list an Act's rules, notifications and the like, call search_india_code with its
   act_id and the document_type you want (query may be left empty).
6. read_document returns the full text of any document (a rule, a notification, a whole
   Act), in pages of text, with [Page N] markers when read from the PDF. Old scans are
   re-read by OCR when India Code's own text is garbled or incomplete. If the result has a
   "warning", pass it on to the user: the text may be unreliable, so point them to the PDF.

Cite the "url" for every provision you quote: it opens the official PDF on India Code,
at the section's page when that was found ("pdf_page"). "india_code_page" is the
document's page on the India Code website. Section text comes from India Code's
consolidated version; its footnotes record the amendments applied. Use
get_act's "currency" block to say how up to date it is, and say when text came from OCR.
Some major Acts are incomplete on India Code (for example the Income-tax Act, 1961 has
only its schedules); say so rather than guessing. Quote statutory text exactly as returned.
"""

mcp = MCPServer(
    name="India Code",
    title="India Code (Indian legislation)",
    description="Search and read Central and State Acts, sections, rules and notifications from indiacode.gov.in.",
    instructions=INSTRUCTIONS,
    website_url=SITE,
    version="0.2.0",
)

_client: IndiaCodeClient | None = None


def client() -> IndiaCodeClient:
    global _client
    if _client is None:
        _client = IndiaCodeClient()
    return _client


def set_client(c: IndiaCodeClient | None) -> None:
    """For tests: swap in a client with a recorded transport."""
    global _client
    _client = c


READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

DocType = Literal[
    "act", "section", "rule", "regulation", "notification", "order", "ordinance",
    "central_ordinance", "circular", "statute", "schedule", "form", "amendment",
    "repealed", "any",
]
SORTS = {
    "relevance": None,
    "newest": "dc.date.issued,DESC",
    "oldest": "dc.date.issued,ASC",
    "title": "dc.title,ASC",
}
RERANK_WINDOW = 100


def _err(e: Exception) -> ToolError:
    return ToolError(str(e))


def _pdf_list(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for f in order_pdfs(files):
        out.append({
            "name": f["name"],
            "language": "Hindi" if is_hindi_filename(f["name"]) else "English",
            "size_bytes": f["size_bytes"],
            "download_url": f["download_url"],
        })
    return out


def _pdf_link(pdf: dict[str, Any] | None, page: int | None = None) -> str | None:
    if not pdf:
        return None
    return pdf["download_url"] + (f"#page={page}" if page else "")


def _links(item: dict[str, Any], pdf: dict[str, Any] | None, page: int | None = None) -> dict[str, Any]:
    """"url" opens the official PDF (at the section's page when known), else the web page."""
    web = page_url(item.get("handle"), item.get("uuid"))
    link = _pdf_link(pdf, page)
    if not link:
        return {"url": web}
    return {"url": link, "pdf_page": page, "india_code_page": web}


async def _source(c: IndiaCodeClient, item: dict[str, Any], wait: float | None = None
                  ) -> tuple[dict[str, Any] | None, int | None]:
    """The PDF to link to for an item, and for a section the page it starts on.

    A section links to its Act's English PDF. `wait` is how long to wait for the page to be
    found (None: the default; 0: only if the Act's PDF has been read before)."""
    try:
        md = item.get("metadata", {})
        if first(md, "dc.identifier.collection") == "SECTION":
            act_id = first(md, "dc.identifier.act_id")
            if not act_id:
                return None, None
            pdf = c.english_pdf(await c.act_by_act_id(act_id))
            if not pdf:
                return None, None
            page = await c.section_page(pdf, first(md, "dc.identifier.section_number") or "", item.get("name"),
                                        html_to_text(first(md, "dc.identifier.section_page_note")), wait=wait)
            return pdf, page
        if item.get("_embedded", {}).get("bundles") is None:  # search results come without files
            item = await c.item(item["uuid"])
        return c.english_pdf(item), None
    except IndiaCodeError:
        return None, None


async def _search_sources(c: IndiaCodeClient, items: list[dict[str, Any]]
                          ) -> list[tuple[dict[str, Any] | None, int | None]]:
    """PDF links for a page of search results: two requests at most, and a section's page
    only if its Act's PDF has been read before (a search shouldn't wait for PDFs)."""
    def is_section(it: dict[str, Any]) -> bool:
        return first(it.get("metadata", {}), "dc.identifier.collection") == "SECTION"

    def act_id(it: dict[str, Any]) -> str:
        return first(it.get("metadata", {}), "dc.identifier.act_id") or ""

    try:
        files, acts = await asyncio.gather(
            c.items_with_files([it["uuid"] for it in items if not is_section(it)]),
            c.acts_with_files([act_id(it) for it in items if is_section(it)]),
        )
    except IndiaCodeError:
        return [(None, None)] * len(items)
    out: list[tuple[dict[str, Any] | None, int | None]] = []
    for it in items:
        if not is_section(it):
            full = files.get(it["uuid"])
            out.append((c.english_pdf(full) if full else None, None))
            continue
        act = acts.get(act_id(it))
        pdf = c.english_pdf(act) if act else None
        page = None
        if pdf:
            md = it.get("metadata", {})
            page = await c.section_page(pdf, first(md, "dc.identifier.section_number") or "", it.get("name"),
                                        html_to_text(first(md, "dc.identifier.section_page_note")), wait=0)
        out.append((pdf, page))
    return out


def _summarize(item: dict[str, Any], with_preview: bool = True, pdf: dict[str, Any] | None = None,
               page: int | None = None) -> dict[str, Any]:
    md = item.get("metadata", {})
    collection = first(md, "dc.identifier.collection")
    title = item.get("name") or first(md, "dc.title")
    repealed = parse_repealed_title(title)
    if collection:
        doc_type = COLLECTION_TO_TYPE.get(collection, collection.lower())
    else:
        doc_type = "repealed_act" if repealed else None
    out: dict[str, Any] = {
        "title": title,
        "document_type": doc_type,
        "jurisdiction": first(md, "dc.identifier.state_name"),
        "date": first(md, "dc.date.issued"),
        "act_id": first(md, "dc.identifier.act_id"),
        "id": item.get("uuid"),
        **_links(item, pdf, page),
    }
    if out["jurisdiction"] and out["jurisdiction"].lower() == "puducherry":
        out["jurisdiction"] = "Puducherry"
    if collection == "ACT":
        out["act_number"] = first(md, "dc.identifier.act_number")
        out["ministry"] = first(md, "dc.identifier.ministry_name")
        out["last_modified"] = first(md, "dc.date.last_modified")
    elif collection:
        out["act_name"] = first(md, "dc.identifier.act_name")
    if collection == "SECTION":
        out["section_number"] = first(md, "dc.identifier.section_number")
        if with_preview:
            text = html_to_text(first(md, "dc.identifier.section_page_note"))
            if text:
                out["preview"] = text[:280] + ("…" if len(text) > 280 else "")
    if repealed:
        out["repealed"] = True
        if repealed.get("repeal_note"):
            out["repeal_note"] = repealed["repeal_note"]
    for k in ("dc.identifier.repealed", "dc.identifier.act_repealed"):
        if first(md, k) == "true":
            out["repealed"] = True
    return {k: v for k, v in out.items() if v not in (None, "")}


def _group_copies(items: list[dict[str, Any]]) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Group State copies of the same Act; the Central version (if present) leads."""
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for it in items:
        key = title_key(it.get("name")) or it.get("uuid")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(it)
    out = []
    for key in order:
        members = groups[key]
        lead = next((m for m in members if first(m.get("metadata", {}), "dc.identifier.state_name") == "CENTRAL"), members[0])
        out.append((lead, [m for m in members if m is not lead]))
    return out


def _copy_ref(it: dict[str, Any]) -> dict[str, Any]:
    md = it.get("metadata", {})
    j = first(md, "dc.identifier.state_name")
    return {"jurisdiction": "Puducherry" if j == "puducherry" else j, "id": it.get("uuid"),
            "url": page_url(it.get("handle"), it.get("uuid"))}


@mcp.tool(annotations=READ_ONLY)
async def search_india_code(
    query: Annotated[str, Field(description="Words to look for, e.g. 'information technology act', 'punishment for murder', 'intermediary guidelines'. Short names such as IPC, CrPC, BNS, IT Act, GST work. Leave empty to list everything that matches the filters.")] = "",
    document_type: Annotated[DocType, Field(description="Kind of document. 'act' for Acts in force or on India Code's main list, 'section' for individual provisions of Acts, 'rule'/'regulation'/'notification'/'order'/... for subordinate legislation, 'amendment' for amending Acts, 'repealed' for old repealed Acts (kept as PDFs only), 'any' for all.")] = "act",
    jurisdiction: Annotated[str | None, Field(description="'CENTRAL' for Acts of Parliament and Central rules, or a State/UT name such as 'Maharashtra', 'Delhi', 'Tamil Nadu'. Omit for all. Not used with 'repealed'.")] = None,
    act_id: Annotated[str | None, Field(description="Limit to documents under one Act, using the act_id from a search result or get_act (e.g. to list an Act's rules or notifications).")] = None,
    year_from: Annotated[int | None, Field(description="Earliest year of enactment or issue.", ge=1700, le=2100)] = None,
    year_to: Annotated[int | None, Field(description="Latest year of enactment or issue.", ge=1700, le=2100)] = None,
    sort: Annotated[Literal["relevance", "newest", "oldest", "title"], Field(description="Result order.")] = "relevance",
    group_state_copies: Annotated[bool, Field(description="When searching Acts with no jurisdiction, list each Act once with State copies under 'also_in'. Set false to list every copy separately.")] = True,
    page: Annotated[int, Field(description="Results page, starting at 1.", ge=1)] = 1,
    page_size: Annotated[int, Field(description="Results per page.", ge=1, le=50)] = 10,
) -> dict[str, Any]:
    """Search India Code for Acts, sections, rules, regulations, notifications, repealed Acts
    and other legislation.

    Returns matching documents with a link to their PDF on India Code, jurisdiction, date
    and act_id.
    Section results include a short preview of the text.
    """
    filters: list[tuple[str, str]] = []
    positives: list[str] = []
    negatives: list[str] = []
    notes: list[str] = []

    try:
        j = normalize_jurisdiction(jurisdiction)
    except ValueError as e:
        raise ToolError(str(e))
    if document_type == "repealed":
        negatives.append(REPEALED_CLAUSE)
        if j:
            notes.append("Repealed Acts on India Code have no jurisdiction recorded, so the jurisdiction filter was not applied.")
            j = None
    elif document_type != "any":
        filters.append(("identifier_collection", DOCUMENT_TYPES[document_type]))
    if j:
        positives.append(jurisdiction_clause(j))
    if act_id:
        filters.append(("act_id", act_id.strip()))
    if year_from or year_to:
        filters.append(("dateIssued", f"[{year_from or 1700} TO {year_to or 2100}]"))

    q = query.strip()
    if q == "*":
        q = ""
    expanded = expand_abbreviations(q) if q else ""
    if expanded:
        esc = escape_query(expanded)
        positives.insert(0, f"(dc.title:({esc})^10 OR ({esc}))")
    if positives:
        solr_q = " AND ".join(positives + negatives)
    else:
        solr_q = " AND ".join(negatives) if negatives else "*"

    sort_param = SORTS[sort]
    if not q and sort == "relevance":
        sort_param = "dc.date.issued,DESC"

    rerank_on = bool(q) and sort == "relevance"
    group_on = group_state_copies and document_type == "act" and j is None and not act_id
    weight = 0.4 if document_type == "section" else 0.5 if document_type == "any" else 0.7
    start = (page - 1) * page_size

    try:
        entries: list[tuple[dict[str, Any], list[dict[str, Any]]]] | None = None
        if (rerank_on or group_on) and start < RERANK_WINDOW:
            raw, pg = await client().discover(solr_q, filters, page=0, size=RERANK_WINDOW, sort=sort_param)
            if rerank_on:
                central_bonus = None
                if j is None:
                    def central_bonus(it: dict[str, Any]) -> float:
                        return 0.08 if first(it.get("metadata", {}), "dc.identifier.state_name") == "CENTRAL" else 0.0
                raw = rerank(expanded, raw, lambda it: it.get("name"), weight, central_bonus)
            all_entries = _group_copies(raw) if group_on else [(it, []) for it in raw]
            entries = all_entries[start:start + page_size]
            total = pg.get("totalElements", 0)
            has_more = start + page_size < len(all_entries) or total > RERANK_WINDOW
        if entries is None or (not entries and pg.get("totalElements", 0) > RERANK_WINDOW):
            items, pg = await client().discover(solr_q, filters, page=page - 1, size=page_size, sort=sort_param)
            entries = [(it, []) for it in items]
            total = pg.get("totalElements", 0)
            has_more = page < pg.get("totalPages", 0)
    except IndiaCodeError as e:
        raise _err(e)

    c = client()
    sources = await _search_sources(c, [lead for lead, _ in entries])
    results = []
    for (lead, copies), (pdf, pg) in zip(entries, sources):
        s = _summarize(lead, pdf=pdf, page=pg)
        if copies:
            s["also_in"] = [_copy_ref(c) for c in copies[:15]]
            if len(copies) > 15:
                s["also_in_more"] = len(copies) - 15
        results.append(s)
    out: dict[str, Any] = {"total_matches": total, "page": page, "has_more": has_more, "results": results}
    if expanded and expanded.lower() != q.lower():
        out["searched_for"] = expanded
    if not results:
        notes.append("No matches. Try fewer or different words, document_type 'any' or 'repealed', or drop the jurisdiction/year filters.")
    if notes:
        out["notes"] = notes
    return out


def _roman(n: int) -> str:
    vals = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
            (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
    out = ""
    for v, s in vals:
        while n >= v:
            out += s
            n -= v
    return out


def _chapter_label(value: str) -> str:
    v = re.sub(r"^\s*chapter\s*", "", value.strip(), flags=re.I).upper()
    m = re.match(r"^(\d+)([A-Z]*)$", v)
    if m:
        v = _roman(int(m.group(1))) + m.group(2)
    return f"CHAPTER {v}"


@mcp.tool(annotations=READ_ONLY)
async def get_act(
    act: Annotated[str, Field(description="The Act: its act_id (AC_...), its id (UUID), its handle (e.g. 123456789/496413) or its indiacode.gov.in link. A section or rule id resolves to its parent Act.")],
    include_sections: Annotated[bool, Field(description="Include a page of the section list (number, heading, chapter).")] = True,
    chapter: Annotated[str | None, Field(description="Only list sections in this chapter, e.g. 'II', 'XIIA' or '2'.")] = None,
    section_page: Annotated[int, Field(description="Page of the section list, starting at 1.", ge=1)] = 1,
    sections_per_page: Annotated[int, Field(description="Sections per page.", ge=10, le=500)] = 100,
) -> dict[str, Any]:
    """Get an Act's details: title, number, dates, ministry, how current India Code's text is,
    preamble, summary, official PDFs, chapter outline, a page of its sections, and how many
    rules, notifications and other documents are linked to it."""
    c = client()
    try:
        item = await c.resolve(act)
        md = item.get("metadata", {})
        collection = first(md, "dc.identifier.collection")
        if collection is None:
            rep = parse_repealed_title(item.get("name"))
            if rep:
                return _repealed_act_payload(item, rep)
        if collection != "ACT":
            parent = first(md, "dc.identifier.act_id")
            if not parent:
                raise IndiaCodeError(f"{item.get('name')!r} is not an Act and has no parent Act. Use read_document for it.")
            item = await c.act_by_act_id(parent)
            md = item.get("metadata", {})
        act_id = first(md, "dc.identifier.act_id")
        counts_raw, sections = await asyncio.gather(
            c.facet_counts("identifier_collection", [("act_id", act_id)]),
            c.all_children(act_id, "SECTION"),
        )
    except IndiaCodeError as e:
        raise _err(e)

    counts = {COLLECTION_TO_TYPE.get(k, k.lower()): v for k, v in counts_raw.items() if k != "ACT"}
    files = c.files(item)
    summary = html_to_text(first(md, "dc.description.abstract"))
    history = html_to_text(first(md, "dc.legislation.history"))

    def order(it: dict[str, Any]) -> tuple:
        m = it.get("metadata", {})
        try:
            o = int(first(m, "dc.identifier.order_number") or 10**9)
        except ValueError:
            o = 10**9
        return (o, natural_key(first(m, "dc.identifier.section_number")))

    sections.sort(key=order)
    numbers = [first(s["metadata"], "dc.identifier.section_number") or "" for s in sections]
    footnotes = [first(s["metadata"], "dc.identifier.section_footnote") or "" for s in sections]
    latest = latest_amending_act(footnotes + [first(md, "dc.identifier.preamble_footnote") or ""])

    chapters: list[dict[str, Any]] = []
    chapters_note = None
    if sections:
        try:
            chapters = await c.chapters(item, numbers)
        except IndiaCodeError as e:
            chapters_note = f"Chapter outline unavailable: {e}"
    chapter_of = assign_chapters(numbers, chapters)
    for ch in chapters:
        ch["section_count"] = sum(1 for n in numbers if chapter_of.get(n) == ch["chapter"])

    out: dict[str, Any] = {
        "title": item.get("name"),
        "long_title": first(md, "dc.title.long_title"),
        "short_name": first(md, "dc.title.keyword"),
        "act_number": first(md, "dc.identifier.act_number"),
        "year": first(md, "dc.date.act_year"),
        "enactment_date": first(md, "dc.date.enact_date"),
        "enforcement_date": first(md, "dc.date.enforcement_date"),
        "jurisdiction": first(md, "dc.identifier.state_name"),
        "ministry": first(md, "dc.identifier.ministry_name"),
        "department": first(md, "dc.identifier.department_name"),
        "repealed": first(md, "dc.identifier.repealed") == "true" or bool(parse_repealed_title(item.get("name"))),
        "act_id": act_id,
        "id": item.get("uuid"),
        **_links(item, c.english_pdf(item)),
        "currency": {k: v for k, v in {
            "last_modified_on_india_code": first(md, "dc.date.last_modified"),
            "added_to_india_code": first(md, "dc.date.entry_date"),
            "latest_amending_act_in_footnotes": latest["act"] if latest else None,
            "note": "India Code's consolidated text may not yet include the newest amendments; "
                    "check the eGazette (egazette.gov.in) for anything later than the dates above.",
        }.items() if v},
        "official_pdf": _pdf_list(files.get("ORIGINAL", [])),
        "preamble": html_to_text(first(md, "dc.identifier.preamble_description")),
        "preamble_footnotes": html_to_text(first(md, "dc.identifier.preamble_footnote")),
        "summary": summary[:4000] + ("…" if len(summary) > 4000 else "") if summary else None,
        "legislative_history": history[:4000] + ("…" if len(history) > 4000 else "") if history else None,
        "linked_document_counts": counts,
        "section_count": len(sections),
        "chapters": chapters,
    }
    if chapters_note:
        out["chapters_note"] = chapters_note
    refact = first(md, "dc.identifier.refact")
    if refact and refact != "0":
        out["adapted_from_act_id"] = refact

    if include_sections and sections:
        rows = [
            {"number": n, "heading": s.get("name"), "chapter": chapter_of.get(n), "id": s.get("uuid")}
            for n, s in zip(numbers, sections)
        ]
        if chapter:
            label = _chapter_label(chapter)
            rows = [r for r in rows if r["chapter"] == label]
            if not rows:
                known = ", ".join(ch["chapter"] for ch in chapters) or "none found for this Act"
                raise ToolError(f"No sections found in {label}. Chapters: {known}.")
        pages = max(1, math.ceil(len(rows) / sections_per_page))
        if section_page > pages:
            raise ToolError(f"section_page {section_page} is past the end; there are {pages} page(s).")
        chunk = rows[(section_page - 1) * sections_per_page: section_page * sections_per_page]
        out["sections"] = [{k: v for k, v in r.items() if v} for r in chunk]
        out["section_page"] = section_page
        out["section_pages"] = pages
    if not sections:
        out["sections_note"] = (
            "India Code has no section-wise text for this Act. Use read_document with the "
            "Act's id to read the full text of its PDF."
        )
    return {k: v for k, v in out.items() if v not in (None, "", [], {})}


def _repealed_act_payload(item: dict[str, Any], rep: dict[str, Any]) -> dict[str, Any]:
    files = IndiaCodeClient.files(item)
    out = {
        "title": item.get("name"),
        "document_type": "repealed_act",
        "name": rep.get("name"),
        "act_number": rep.get("act_number"),
        "year": rep.get("year"),
        "repealed": True,
        "repeal_note": rep.get("repeal_note"),
        "id": item.get("uuid"),
        **_links(item, IndiaCodeClient.english_pdf(item)),
        "official_pdf": _pdf_list(files.get("ORIGINAL", [])),
        "note": "India Code keeps only the PDF of this repealed Act, with no section-wise text. "
                "Use read_document with its id to read it (older PDFs are scans read by OCR).",
    }
    return {k: v for k, v in out.items() if v not in (None, "", [])}


@mcp.tool(annotations=READ_ONLY)
async def get_section(
    act: Annotated[str, Field(description="The Act: its act_id (AC_...), id, handle or indiacode.gov.in link.")],
    section: Annotated[str, Field(description="Section number as printed, e.g. '10', '66A', 'Section 135'.")],
) -> dict[str, Any]:
    """Get the full text and footnotes of one section of an Act, with a link that opens the
    Act's official PDF at the section's page."""
    c = client()
    try:
        act_id = act.strip()
        if not act_id.upper().startswith("AC_"):
            item = await c.resolve(act_id)
            act_id = first(item.get("metadata", {}), "dc.identifier.act_id") or ""
            if not act_id:
                raise IndiaCodeError("That document is not linked to an Act (repealed Acts have no section-wise text; use read_document).")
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
            "section numbers India Code uses for this Act (some Acts have no section-wise text; "
            "read_document reads their PDF)."
        )
    sources = await asyncio.gather(*[_source(c, it) for it in found])
    out = [_section_payload(it, pdf, page) for it, (pdf, page) in zip(found, sources)]
    return out[0] if len(out) == 1 else {"matches": out}


def _section_payload(it: dict[str, Any], pdf: dict[str, Any] | None = None, page: int | None = None) -> dict[str, Any]:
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
        **_links(it, pdf, page),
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
    order, repealed Act or whole Act, along with its details and file links. Long texts come
    in pages. Scanned PDFs, and old scans whose stored text is garbled, are read by OCR
    (English); a "warning" says when the text still can't be relied on."""
    c = client()
    ocr_pages: list[int] = []
    warning = None
    try:
        item = await c.resolve(document)
        md = item.get("metadata", {})
        collection = first(md, "dc.identifier.collection")
        pdf, page = await _source(c, item)
        if collection == "SECTION":
            p = _section_payload(item)
            text = p.get("text", "") + ("\n\nFootnotes:\n" + p["footnotes"] if p.get("footnotes") else "")
            source = "section text on India Code"
        else:
            result = await c.document_text(item)
            text, source, ocr_pages = result["text"], result["source"], result["ocr_pages"]
            warning = result.get("warning")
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
        **_summarize(item, with_preview=False, pdf=pdf, page=page),
        "details": details,
        "files": _pdf_list(c.files(item).get("ORIGINAL", [])),
        "text_source": source,
        "total_chars": len(text),
        "offset": offset,
        "text": chunk,
    }
    if ocr_pages:
        out["ocr_pages"] = ocr_pages
    if warning:
        out["warning"] = warning
    if end < len(text):
        out["next_offset"] = end
    if not text:
        out["note"] = "No machine-readable text is available; open the file link to view it."
    return out


def _url_path(value: str, name: str) -> str:
    if not re.fullmatch(r"/[A-Za-z0-9._~/-]+", value):
        raise SystemExit(f"{name} must be a URL path starting with /, such as /mcp")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description="India Code MCP server")
    parser.add_argument("--transport", choices=["stdio", "http"], default=os.environ.get("MCP_TRANSPORT", "stdio"))
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.transport == "stdio":
        mcp.run("stdio")
    else:
        mcp_path = _url_path(os.environ.get("MCP_PATH", "/mcp"), "MCP_PATH")
        kill_path = os.environ.get("BILLING_KILL_SWITCH_PATH")
        if kill_path:
            from . import billing_guard

            billing_guard.install(mcp, _url_path(kill_path, "BILLING_KILL_SWITCH_PATH"),
                                  float(os.environ.get("BILLING_KILL_AT", "1")))
        mcp.run(
            "streamable-http",
            host=args.host,
            port=args.port,
            streamable_http_path=mcp_path,
            stateless_http=True,
            json_response=True,
        )


if __name__ == "__main__":
    main()
