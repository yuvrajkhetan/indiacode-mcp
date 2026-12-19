"""Tool tests through a real MCP client, on recorded India Code responses (see conftest.py)."""

import pytest
from mcp import Client

from indiacode_mcp.server import mcp

pytestmark = pytest.mark.anyio

CONTRACT_ACT = "AC_CEN_3_20_00035_187209_1523268996428"
IT_ACT = "AC_CEN_45_76_00001_200021_1517807324077"
SMALL_RULE = "a1ec6cbb-d52a-4d54-8f35-62426796d4af"


async def call(name, args):
    async with Client(mcp) as c:
        r = await c.call_tool(name, args)
        return r


async def ok(name, args):
    r = await call(name, args)
    assert not r.is_error, r.content
    return r.structured_content


async def test_lists_four_tools(india_code):
    async with Client(mcp) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert names == {"search_india_code", "get_act", "get_section", "read_document"}


async def test_short_name_finds_act_and_groups_state_copies(india_code):
    d = await ok("search_india_code", {"query": "IT Act", "page_size": 5})
    assert d["searched_for"] == "information technology act"
    top = d["results"][0]
    assert top["title"] == "The Information Technology Act, 2000"
    assert top["jurisdiction"] == "CENTRAL"
    assert top["also_in"], "State copies should be grouped under the Central Act"
    assert all(c["jurisdiction"] != "CENTRAL" for c in top["also_in"])


async def test_central_act_ranks_first_for_plain_name(india_code):
    d = await ok("search_india_code", {"query": "companies act", "page_size": 3})
    assert d["results"][0]["title"] == "The Companies Act, 2013"


async def test_puducherry_filter_finds_lowercase_records(india_code):
    d = await ok("search_india_code", {"jurisdiction": "Puducherry", "page_size": 5})
    assert d["total_matches"] > 50
    assert {r["jurisdiction"] for r in d["results"]} == {"Puducherry"}


async def test_repealed_acts_are_searchable(india_code):
    d = await ok("search_india_code", {"query": "opium act", "document_type": "repealed", "page_size": 5})
    assert d["results"]
    for r in d["results"]:
        assert r["document_type"] == "repealed_act"
        assert r["repealed"] is True and r["repeal_note"].startswith("Rep")


async def test_sections_search_has_previews(india_code):
    d = await ok("search_india_code", {"query": "punishment for murder", "document_type": "section", "page_size": 3})
    top = d["results"][0]
    assert top["title"] == "Punishment for murder."
    assert top["act_name"] == "The Bharatiya Nyaya Sanhita, 2023"
    assert top["preview"].startswith("(1) Whoever commits murder")


async def test_rules_under_an_act(india_code):
    d = await ok("search_india_code", {"act_id": IT_ACT, "document_type": "rule", "sort": "newest", "page_size": 3})
    assert d["total_matches"] >= 40
    assert all(r["act_id"] == IT_ACT and r["document_type"] == "rule" for r in d["results"])
    dates = [r["date"] for r in d["results"]]
    assert dates == sorted(dates, reverse=True)


async def test_get_act_currency_chapters_and_paging(india_code):
    d = await ok("get_act", {"act": CONTRACT_ACT, "sections_per_page": 25})
    assert d["title"] == "The Indian Contract Act, 1872"
    assert d["currency"]["latest_amending_act_in_footnotes"] == "Act 34 of 2019"
    assert d["official_pdf"][0]["language"] == "English"
    assert d["section_count"] == 268 and d["section_pages"] == 11 and len(d["sections"]) == 25
    ch2 = next(c for c in d["chapters"] if c["chapter"] == "CHAPTER II")
    assert ch2["title"] == "OF CONTRACTS, VOIDABLE CONTRACTS AND VOID AGREEMENTS"
    assert (ch2["first_section"], ch2["last_section"]) == ("10", "30")


async def test_get_act_one_chapter(india_code):
    d = await ok("get_act", {"act": CONTRACT_ACT, "chapter": "2"})
    nums = [s["number"] for s in d["sections"]]
    assert nums[0] == "10" and nums[-1] == "30" and "19A" in nums


async def test_get_act_unknown_chapter_is_a_clear_error(india_code):
    r = await call("get_act", {"act": CONTRACT_ACT, "chapter": "XL"})
    assert r.is_error and "CHAPTER XL" in r.content[0].text


async def test_get_act_resolves_link(india_code):
    d = await ok("get_act", {"act": "https://indiacode.gov.in/handle/123456789/496413", "include_sections": False})
    assert d["act_id"] == CONTRACT_ACT and "sections" not in d


async def test_get_section_text_and_footnotes(india_code):
    d = await ok("get_section", {"act": CONTRACT_ACT, "section": "Section 10"})
    assert d["heading"] == "What agreements are contracts."
    assert d["text"].startswith("All agreements are contracts")
    assert "Act 3 of 1951" in d["footnotes"]


async def test_get_section_links_to_its_page_in_the_pdf(india_code):
    d = await ok("get_section", {"act": CONTRACT_ACT, "section": "10"})
    assert d["url"].startswith("https://indiacode.gov.in/server/api/core/bitstreams/")
    assert d["url"].endswith("/content#page=13") and d["pdf_page"] == 13
    assert d["india_code_page"].startswith("https://indiacode.gov.in/handle/")


async def test_acts_and_search_results_link_to_their_pdf(india_code):
    d = await ok("get_act", {"act": CONTRACT_ACT, "include_sections": False})
    assert d["url"].endswith("/content") and "/bitstreams/" in d["url"]
    assert d["india_code_page"] == "https://indiacode.gov.in/handle/123456789/496413"
    r = await ok("search_india_code", {"query": "contract act", "jurisdiction": "CENTRAL"})
    assert all("/bitstreams/" in x["url"] for x in r["results"] if "india_code_page" in x)
    assert sum("/bitstreams/" in x["url"] for x in r["results"]) >= len(r["results"]) - 2


async def test_get_section_missing(india_code):
    r = await call("get_section", {"act": CONTRACT_ACT, "section": "9999"})
    assert r.is_error and "not found" in r.content[0].text


async def test_read_document_uses_english_text(india_code):
    d = await ok("read_document", {"document": SMALL_RULE, "max_chars": 1000})
    assert d["document_type"] == "rule"
    assert d["text_source"].startswith("text extracted by India Code")
    assert d["total_chars"] > 1000 and d["next_offset"] == 1000


async def test_bad_inputs(india_code):
    r = await call("search_india_code", {"query": "x", "jurisdiction": "Atlantis"})
    assert r.is_error and "Unknown jurisdiction" in r.content[0].text
    r = await call("read_document", {"document": "hello"})
    assert r.is_error and "Could not read" in r.content[0].text
