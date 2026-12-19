"""Links to a section's page in its Act's PDF: time limit, single read, size limit. No network."""

import asyncio

import pytest

from indiacode_mcp import client as client_module
from indiacode_mcp.cache import Cache
from indiacode_mcp.client import IndiaCodeClient
from tests.test_parsing import PAGES

pytestmark = pytest.mark.anyio

PDF = {"name": "a1999-1.pdf", "size_bytes": 500_000, "download_url": "https://x/content", "_uuid": "u", "_md5": "m"}
CONSENT = ("3", '"Consent" defined.', "Two or more persons are said to consent")


def fresh_client():
    return IndiaCodeClient(cache=Cache(directory="off"))


async def test_slow_first_read_links_without_page_then_finds_it(monkeypatch):
    c = fresh_client()
    reads = 0

    async def slow_read(pdf, key):
        nonlocal reads
        reads += 1
        await asyncio.sleep(0.3)
        c.cache.set(key, PAGES, 60)
        return PAGES

    monkeypatch.setattr(c, "_read_pdf_pages", slow_read)
    assert await c.section_page(PDF, *CONSENT, wait=0.05) is None      # too slow: no page this time
    assert await c.section_page(PDF, *CONSENT, wait=0.05) is None      # joins the same read
    assert await c.section_page(PDF, *CONSENT, wait=0) is None         # wait=0: cached pages only
    await asyncio.sleep(0.4)                                           # the read finished meanwhile
    assert await c.section_page(PDF, *CONSENT, wait=0) == 2
    assert reads == 1


async def test_large_pdfs_are_linked_without_reading_them(monkeypatch):
    c = fresh_client()

    async def never(pdf, key):
        raise AssertionError("should not download")

    monkeypatch.setattr(c, "_read_pdf_pages", never)
    monkeypatch.setattr(client_module, "PAGE_LOOKUP_MAX_MB", 0.1)
    assert await c.section_page(PDF, *CONSENT) is None


async def test_a_failed_read_costs_only_the_page(monkeypatch):
    c = fresh_client()

    async def broken(pdf, key):
        raise client_module.IndiaCodeError("Could not download file (HTTP 503)")

    monkeypatch.setattr(c, "_read_pdf_pages", broken)
    assert await c.section_page(PDF, *CONSENT) is None


def test_english_pdf_skips_hindi_files():
    item = {"_embedded": {"bundles": {"_embedded": {"bundles": [{"name": "ORIGINAL", "_embedded": {"bitstreams": {
        "_embedded": {"bitstreams": [{"uuid": "h", "name": "H1999-01.pdf"}, {"uuid": "e", "name": "a1999-1.pdf"}]}}}}]}}}}
    assert IndiaCodeClient.english_pdf(item)["download_url"].endswith("/bitstreams/e/content")
    only_hindi = {"_embedded": {"bundles": {"_embedded": {"bundles": [{"name": "ORIGINAL", "_embedded": {"bitstreams": {
        "_embedded": {"bitstreams": [{"uuid": "h", "name": "H1999-01.pdf"}]}}}}]}}}}
    assert IndiaCodeClient.english_pdf(only_hindi) is None
