"""Live smoke test: calls every tool against indiacode.gov.in through an MCP client.

Usage:
  uv run python tests/smoke.py                         # in-process
  uv run python tests/smoke.py http://localhost:8000/mcp   # against a running HTTP server
"""
import asyncio, json, sys, time

from mcp import Client
from indiacode_mcp.server import mcp


def show(label, res, n=1500):
    body = res.structured_content if res.structured_content is not None else [c.text for c in res.content]
    txt = json.dumps(body, ensure_ascii=False, indent=1)
    print(f"\n=== {label} (error={res.is_error})\n{txt[:n]}")
    return body


async def main(target):
    async with Client(target) as c:
        tools = await c.list_tools()
        print("tools:", [t.name for t in tools.tools])
        t = time.time()
        r = show("search act", await c.call_tool("search_india_code", {"query": "information technology act 2000", "jurisdiction": "central", "page_size": 3}))
        it_act = r["results"][0]["act_id"]
        show("search sections", await c.call_tool("search_india_code", {"query": "punishment for murder", "document_type": "section", "page_size": 3}))
        show("rules under IT Act", await c.call_tool("search_india_code", {"act_id": it_act, "document_type": "rule", "page_size": 3, "sort": "newest"}))
        show("newest central acts", await c.call_tool("search_india_code", {"jurisdiction": "CENTRAL", "year_from": 2025, "page_size": 3}))
        show("bad jurisdiction", await c.call_tool("search_india_code", {"query": "x", "jurisdiction": "Atlantis"}), 300)
        r = show("get_act by act_id", await c.call_tool("get_act", {"act": "AC_CEN_3_20_00035_187209_1523268996428"}), 2500)
        print("section count:", len(r.get("sections", [])), "first:", r["sections"][:3], "last:", r["sections"][-2:])
        show("get_act by url", await c.call_tool("get_act", {"act": "https://indiacode.gov.in/handle/123456789/496413", "include_sections": False}), 600)
        show("get_section 10", await c.call_tool("get_section", {"act": "AC_CEN_3_20_00035_187209_1523268996428", "section": "10"}))
        show("get_section 66A IT Act", await c.call_tool("get_section", {"act": it_act, "section": "66A"}), 800)
        show("get_section missing", await c.call_tool("get_section", {"act": it_act, "section": "9999"}), 300)
        rr = show("read_document rule PDF", await c.call_tool("read_document", {"document": "ad366576-843d-4906-92c7-a46c2e8b6000", "max_chars": 1500}), 2500)
        print("next_offset:", rr.get("next_offset"), "total:", rr.get("total_chars"))
        show("read_document bad id", await c.call_tool("read_document", {"document": "hello"}), 300)
        print(f"\nelapsed {time.time()-t:.1f}s")


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else mcp))
