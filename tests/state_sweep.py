"""Sweep every jurisdiction on India Code and report what the connector can read there.

    uv run python tests/state_sweep.py [report.md]

For each State/UT (and CENTRAL) it counts Acts and sections, then samples the most
recent Act: its section list and chapters if it has section-wise text, otherwise how
its PDF reads (India Code's text, the PDF's text layer, or OCR).
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

os.environ.setdefault("INDIACODE_OCR_MAX_PAGES", "5")  # keep the sweep quick

from mcp import Client  # noqa: E402

from indiacode_mcp import server  # noqa: E402
from indiacode_mcp.parsing import JURISDICTIONS  # noqa: E402


async def call(c: Client, name: str, args: dict):
    r = await c.call_tool(name, args)
    if r.is_error:
        return {"error": r.content[0].text[:200]}
    return r.structured_content


async def sweep_one(c: Client, j: str) -> dict:
    row: dict = {"jurisdiction": j}
    acts = await call(c, "search_india_code", {"jurisdiction": j, "page_size": 1})
    secs = await call(c, "search_india_code", {"jurisdiction": j, "document_type": "section", "page_size": 1})
    row["acts"] = acts.get("total_matches", 0)
    row["sections"] = secs.get("total_matches", 0)
    if not acts.get("results"):
        row["sample"] = acts.get("error", "no Acts")
        return row
    sample = acts["results"][0]
    row["sample"] = sample["title"][:60]
    act = await call(c, "get_act", {"act": sample["id"], "sections_per_page": 10})
    if "error" in act:
        row["result"] = "get_act failed: " + act["error"]
        return row
    if act.get("section_count"):
        first = act["sections"][0]["number"]
        sec = await call(c, "get_section", {"act": act["act_id"], "section": first})
        ok = "error" not in sec and len(sec.get("text", "")) > 20
        row["result"] = (f"{act['section_count']} sections, {len(act.get('chapters', []))} chapters; "
                         f"section {first} {'readable' if ok else 'NOT readable'}")
        return row
    doc = await call(c, "read_document", {"document": sample["id"], "max_chars": 2000})
    if "error" in doc:
        row["result"] = "read_document failed: " + doc["error"]
    elif doc.get("total_chars", 0) < 200:
        row["result"] = f"no section text; PDF unreadable ({doc.get('text_source')})"
    else:
        how = "OCR" if doc.get("ocr_pages") else "text"
        row["result"] = f"no section text; PDF read by {how} ({doc['total_chars']:,} chars)"
    return row


async def main(out_path: str | None) -> None:
    started = time.time()
    rows = []
    async with Client(server.mcp) as c:
        sem = asyncio.Semaphore(3)

        async def guarded(j):
            async with sem:
                try:
                    return await sweep_one(c, j)
                except Exception as e:  # report and carry on
                    return {"jurisdiction": j, "result": f"crashed: {e}"}

        rows = await asyncio.gather(*[guarded(j) for j in JURISDICTIONS])
    lines = [
        "# India Code coverage by jurisdiction",
        "",
        f"Swept {time.strftime('%Y-%m-%d')} in {time.time() - started:.0f}s. Sample = most recent Act.",
        "",
        "| Jurisdiction | Acts | Sections with text | Sample Act | What the connector got |",
        "|---|---:|---:|---|---|",
    ]
    for r in rows:
        lines.append(f"| {r['jurisdiction']} | {r.get('acts', '')} | {r.get('sections', '')} | "
                     f"{r.get('sample', '')} | {r.get('result', '')} |")
    report = "\n".join(lines) + "\n"
    print(report)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(report)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else None))
