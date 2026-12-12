"""Live checks against the real indiacode.gov.in. Run with: uv run pytest -m live

These catch changes on India Code's side (the API is not an official, documented one),
so they assert on structure and on facts that should not change, not on exact counts.
"""

import os
import shutil
import socket
import subprocess
import sys
import time

import pytest
from mcp import Client

from indiacode_mcp import server
from indiacode_mcp.cache import Cache
from indiacode_mcp.client import IndiaCodeClient
from indiacode_mcp.parsing import JURISDICTIONS, text_quality

pytestmark = [pytest.mark.live, pytest.mark.anyio]

CONTRACT_ACT = "AC_CEN_3_20_00035_187209_1523268996428"
OPIUM_ACT_1876 = "4ff7727c-a542-4ea9-84f9-0d412f7ec6e1"   # repealed, scanned PDF
INTERMEDIARY_RULES = "ad366576-843d-4906-92c7-a46c2e8b6000"  # India Code's own text is cut off
PUNJAB_CHIEF_COURT_1866 = "eeafbab5-ba2a-46d0-8f69-cc1259a06197"  # India Code's own text is garbled
CHHATTISGARH_POLICE_2007 = "cd03465c-6d85-42ee-be6a-1471e9100d86"  # Hindi in the Kruti Dev font


@pytest.fixture
def live():
    server.set_client(IndiaCodeClient(cache=Cache(directory="off")))
    yield
    server.set_client(None)


async def ok(name, args):
    async with Client(server.mcp) as c:
        r = await c.call_tool(name, args)
    assert not r.is_error, r.content
    return r.structured_content


async def test_api_shape_and_document_types(live):
    """The REST API still answers and still has the fields the connector relies on."""
    c = server.client()
    counts = await c.facet_counts("identifier_collection", [])
    for kind in ("ACT", "SECTION", "RULE", "NOTIFICATION", "REGULATION"):
        assert counts.get(kind, 0) > 1000, f"{kind} count dropped: {counts.get(kind)}"
    item = await c.item("0e782442-f035-4d53-aace-81b1552a8cf2")
    md = item["metadata"]
    for field in ("dc.identifier.act_id", "dc.identifier.collection", "dc.identifier.state_name", "dc.title"):
        assert field in md, f"field {field} missing from Act records"


async def test_every_jurisdiction_has_acts(live):
    for j in JURISDICTIONS:
        d = await ok("search_india_code", {"jurisdiction": j, "page_size": 1})
        assert d["total_matches"] > 0, f"no Acts found for {j}"


async def test_search_core_acts(live):
    for query, title in [("IT Act", "The Information Technology Act, 2000"),
                         ("BNS", "The Bharatiya Nyaya Sanhita, 2023"),
                         ("contract act 1872", "The Indian Contract Act, 1872"),
                         ("companies act 2013", "The Companies Act, 2013")]:
        d = await ok("search_india_code", {"query": query, "page_size": 3})
        assert d["results"][0]["title"] == title, (query, d["results"][0]["title"])


async def test_large_act_paging_and_chapters(live):
    d = await ok("search_india_code", {"query": "companies act 2013", "jurisdiction": "CENTRAL", "page_size": 1})
    act = await ok("get_act", {"act": d["results"][0]["act_id"], "sections_per_page": 100, "section_page": 2})
    assert act["section_count"] > 450
    assert act["section_pages"] >= 5 and len(act["sections"]) == 100
    assert len(act["chapters"]) >= 25
    assert act["linked_document_counts"].get("rule", 0) > 100


async def test_section_text(live):
    d = await ok("get_section", {"act": CONTRACT_ACT, "section": "10"})
    assert d["text"].startswith("All agreements are contracts")


async def test_long_document_is_complete(live):
    d = await ok("read_document", {"document": INTERMEDIARY_RULES, "max_chars": 1000})
    assert d["total_chars"] > 105_000, "should read the PDF when India Code's text stops at 100,000 characters"


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract not installed")
async def test_scanned_repealed_act_is_read_by_ocr(live):
    d = await ok("read_document", {"document": OPIUM_ACT_1876, "max_chars": 60000})
    assert d["ocr_pages"], "expected OCR on the scanned pages"
    assert "OPIUM" in d["text"].upper() and "Short title" in d["text"]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract not installed")
async def test_garbled_text_is_replaced_by_better_ocr(live):
    d = await ok("read_document", {"document": PUNJAB_CHIEF_COURT_1866, "max_chars": 60000})
    assert "instead of India Code's own text" in d["text_source"]
    assert text_quality(d["text"]) > 0.88
    assert "Chief Court" in d["text"]


async def test_legacy_hindi_text_is_flagged(live):
    d = await ok("read_document", {"document": CHHATTISGARH_POLICE_2007})
    assert "old font encoding" in d.get("warning", "")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_remote_http_server(live):
    """The HTTP transport that claude.ai connectors use."""
    port = _free_port()
    env = {**os.environ, "INDIACODE_CACHE_DIR": "off"}
    proc = subprocess.Popen([sys.executable, "-m", "indiacode_mcp.server", "--transport", "http", "--port", str(port)],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        url = f"http://127.0.0.1:{port}/mcp"
        for _ in range(40):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.25)
        async with Client(url) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert "search_india_code" in names
            r = await c.call_tool("get_section", {"act": CONTRACT_ACT, "section": "10"})
            assert not r.is_error
    finally:
        proc.terminate()
        proc.wait(timeout=10)
