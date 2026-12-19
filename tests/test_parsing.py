"""Unit tests for the pure helpers and the cache. No network."""

import time

import pytest

from indiacode_mcp.cache import Cache
from indiacode_mcp.parsing import (
    body_pages,
    find_section_page,
    flat_text,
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
    parse_chapters,
    parse_repealed_title,
    rerank,
    text_file_for,
    title_key,
    title_score,
)


# ------------------------------------------------------------------ jurisdictions

@pytest.mark.parametrize("given, expected", [
    ("central", "CENTRAL"), ("Centre", "CENTRAL"), ("CENTRAL", "CENTRAL"),
    ("puducherry", "Puducherry"), ("Pondicherry", "Puducherry"), ("orissa", "Odisha"),
    ("tamil nadu", "Tamil Nadu"), ("UP", "Uttar Pradesh"), ("ladakh", "Ladakh"),
    ("Bengal", "West Bengal"), (None, None), ("  ", None),
])
def test_normalize_jurisdiction(given, expected):
    assert normalize_jurisdiction(given) == expected


@pytest.mark.parametrize("bad", ["Atlantis", "Pradesh"])  # unknown, and ambiguous
def test_normalize_jurisdiction_rejects(bad):
    with pytest.raises(ValueError):
        normalize_jurisdiction(bad)


# ------------------------------------------------------------------ text

def test_html_to_text_keeps_footnote_markers_and_breaks():
    raw = ('<span style="margin-left: 15px;"></span>Every person is competent<sup>1</sup> to contract.'
           '<br/><hr style="border: none;"/> Second para &amp; more.')
    assert html_to_text(raw) == "Every person is competent[1] to contract.\n\nSecond para & more."


def test_html_to_text_empty():
    assert html_to_text(None) == ""


def test_escape_query():
    assert escape_query('Section 3(1)(a) "x"') == 'Section 3\\(1\\)\\(a\\) \\"x\\"'


# ------------------------------------------------------------------ sections

def test_natural_key_orders_lettered_sections():
    nums = ["10", "2", "10A", "3A", "3", "100", "Schedule"]
    assert sorted(nums, key=natural_key) == ["2", "3", "3A", "10", "10A", "100", "Schedule"]


def test_normalize_section_number():
    assert normalize_section_number("Section 66 A")[:2] == ["66 A", "66A"]
    assert "10-A" in normalize_section_number("10a")
    assert normalize_section_number("s. 135")[0] == "135"


def test_latest_amending_act():
    notes = ["Subs. by Act 3 of 1951, s. 3", "Ins. by Act 34 of 2019, s. 2", "Act 4 of 2019"]
    assert latest_amending_act(notes) == {"act": "Act 34 of 2019", "year": 2019}
    assert latest_amending_act(["no citations"]) is None


# ------------------------------------------------------------------ repealed

def test_parse_repealed_title():
    r = parse_repealed_title("The Opium Act, 1878, 1 of 1878 (Rep., Act 61 of 1985)")
    assert r == {"repealed": True, "repeal_note": "Rep., Act 61 of 1985",
                 "name": "The Opium Act, 1878", "act_number": "1", "year": "1878"}


def test_parse_repealed_title_ignores_current_acts():
    assert parse_repealed_title("The Indian Contract Act, 1872") is None
    assert parse_repealed_title(None) is None


# ------------------------------------------------------------------ ranking

def test_expand_abbreviations():
    assert expand_abbreviations("IT Act") == "information technology act"
    assert expand_abbreviations("section 438 CrPC") == "section 438 code of criminal procedure"
    assert expand_abbreviations("BNSS and BNS") == "bharatiya nagarik suraksha sanhita and bharatiya nyaya sanhita"
    # Ordinary words that look like short names are left alone.
    assert expand_abbreviations("is it lawful") == "is it lawful"


def test_title_score_prefers_exact_title():
    q = "information technology act 2000"
    assert title_score(q, "The Information Technology Act, 2000") == pytest.approx(1.0)
    assert title_score(q, "The Information Technology Act, 2000") > title_score(q, "The Bankers' Books Evidence Act, 2026")


def test_rerank_moves_best_title_up():
    items = [{"name": "The Bankers' Books Evidence Act, 2026"}, {"name": "The Information Technology Act, 2000"}]
    out = rerank("information technology act 2000", items, lambda it: it["name"], 0.7)
    assert out[0]["name"] == "The Information Technology Act, 2000"


def test_rerank_bonus():
    filler = [{"name": f"Unrelated Act {i}", "c": False} for i in range(98)]
    items = [{"name": "Companies Act", "c": False}, {"name": "The Companies Act, 2013", "c": True}] + filler
    out = rerank("companies act", items, lambda it: it["name"], 0.7, lambda it: 0.08 if it["c"] else 0)
    assert out[0]["name"] == "The Companies Act, 2013"


# ------------------------------------------------------------------ grouping

def test_title_key_groups_copies():
    assert title_key("THE CODE OF CRIMINAL PROCEDURE, 1973") == title_key("The Code of Criminal Procedure, 1973.")
    assert title_key("Information Technology Act, 2000 (Central Act 21 of 2000)") == title_key("The Information Technology Act, 2000")
    assert title_key("The Companies Act, 2013") != title_key("The Companies Act, 1956")


# ------------------------------------------------------------------ files

def test_english_pdf_first():
    files = [{"name": "H2000-21.pdf"}, {"name": "A2000-21.pdf"}, {"name": "notes.txt"}]
    assert [f["name"] for f in order_pdfs(files)] == ["A2000-21.pdf", "H2000-21.pdf"]
    assert is_hindi_filename("Hh202345.pdf") and is_hindi_filename("H1872-09.pdf")
    assert not is_hindi_filename("a1872-9.pdf")


def test_text_file_for_prefers_exact_then_largest():
    texts = [{"name": "a2000-21.pdf.txt", "size_bytes": 100}, {"name": "A2000-21.pdf.txt", "size_bytes": 139967},
             {"name": "H2000-21.pdf.txt", "size_bytes": 301259}]
    assert text_file_for("A2000-21.pdf", texts)["size_bytes"] == 139967
    loose = [{"name": "a2013-18.pdf.txt", "size_bytes": 100}, {"name": "A2013-18.PDF.txt", "size_bytes": 900}]
    assert text_file_for("A2013-18.pdf", loose)["size_bytes"] == 900
    assert text_file_for("X.pdf", texts) is None


# ------------------------------------------------------------------ chapters

ARRANGEMENT = """THE EXAMPLE ACT, 2020
ARRANGEMENT OF SECTIONS
____________
SECTIONS
PRELIMINARY
1. Short title.
2. Definitions.
CHAPTER I
OF THE COMMUNICATION, ACCEPTANCE AND
REVOCATION OF PROPOSALS
3. Communication.
3A. Acceptance.
CHAPTER II
OF CONTRACTS
SECTIONS
4. What agreements are contracts.
5. Who are competent.
CHAPTER IIA
SPECIAL PROVISIONS
5A. Special rule.
THE EXAMPLE ACT, 2020
ACT NO. 7 OF 2020
1. Short title.--This Act may be called...
CHAPTER IX
NOT IN THE ARRANGEMENT
"""


def test_parse_chapters():
    ch = parse_chapters(ARRANGEMENT)
    assert [c["chapter"] for c in ch] == ["CHAPTER I", "CHAPTER II", "CHAPTER IIA"]
    assert ch[0]["title"] == "OF THE COMMUNICATION, ACCEPTANCE AND REVOCATION OF PROPOSALS"
    assert (ch[0]["first_section"], ch[0]["last_section"]) == ("3", "3A")
    assert ch[2]["first_section"] == "5A"


def test_parse_chapters_when_pdf_text_drops_the_space():
    # The Companies Act, 2013 and the Online Gaming Act, 2025 PDFs read "CHAPTERV".
    text = ARRANGEMENT.replace("CHAPTER II\nOF CONTRACTS", "CHAPTERV\nOF CONTRACTS")
    assert [c["chapter"] for c in parse_chapters(text)] == ["CHAPTER I", "CHAPTER V", "CHAPTER IIA"]
    assert parse_chapters("ARRANGEMENT OF SECTIONS\nCHAPTERS\n1. One.\nPARTICULARS\n2. Two.") == []


def test_parse_chapters_without_arrangement():
    assert parse_chapters("no arrangement here") == []


def test_assign_chapters():
    ch = parse_chapters(ARRANGEMENT)
    mapping = assign_chapters(["1", "2", "3", "3A", "4", "5", "5A"], ch)
    assert "1" not in mapping
    assert mapping["3A"] == "CHAPTER I" and mapping["5"] == "CHAPTER II" and mapping["5A"] == "CHAPTER IIA"


# ------------------------------------------------------------------ cache

def test_cache_survives_restart(tmp_path):
    c1 = Cache(directory=str(tmp_path))
    c1.set("k", {"a": [1, 2]}, ttl=60)
    c2 = Cache(directory=str(tmp_path))  # a new process would build a new Cache
    assert c2.get("k") == {"a": [1, 2]}


def test_cache_expiry(tmp_path):
    c = Cache(directory=str(tmp_path))
    c.set("k", "v", ttl=0.01)
    time.sleep(0.05)
    assert Cache(directory=str(tmp_path)).get("k") is None


def test_cache_off(tmp_path):
    c = Cache(directory="off")
    assert not c.on_disk
    c.set("k", 1, ttl=60)
    assert c.get("k") == 1


def test_cache_prunes_to_size(tmp_path):
    c = Cache(directory=str(tmp_path), max_mb=0)
    c.max_bytes = 5_000
    for i in range(300):
        c.set(f"k{i}", "x" * 100, ttl=60)
    total = c._db.execute("SELECT SUM(size) FROM cache").fetchone()[0]
    assert total <= 6_000


# --------------------------------------------------------------- finding a section's page

INDEX = flat_text("""THE EXAMPLE ACT, 1999 ARRANGEMENT OF SECTIONS
1. Short title. 2. Definitions. 3. "Consent" defined. 4. Legal recognition of electronic
signatures. 5. Loan to directors, etc. 6. Recovery of rent. 7. Power to make rules.""")
BODY_1 = flat_text("""THE EXAMPLE ACT, 1999 ACT NO. 1 OF 1999 BE it enacted by Parliament as follows:-
1. Short title.-This Act may be called the Example Act. 2. Definitions.-In this Act,-
(a) "rent" means any sum payable. 3. "Consent" defined.-Two or more persons are said
to consent when they agree upon the same thing.""")
BODY_2 = flat_text("""4. Legal recognition of 1 [electronic signatures].-Where any law provides that
information shall be authenticated. 3 [5. Loans to directors, etc.-(1) No company shall
advance any loan.] 6. Where the tenant fails to pay the rent within one month, the
landlord may apply. ______ 1. Subs. by Act 10 of 2009, s. 2. 3. Ins. by Act 1 of 2015.""")
PAGES = [INDEX, BODY_1, BODY_2]


def test_flat_text_unifies_quotes_dashes_and_spaces():
    assert flat_text("“Consent”\n  defined.—Two") == '"Consent" defined.-Two'


def test_body_pages_skip_the_arrangement_of_sections():
    assert body_pages(PAGES) == [2, 3]


@pytest.mark.parametrize("number,heading,text,page", [
    ("1", "Short title.", "This Act may be called the Example Act.", 2),
    ("3", '"Consent" defined.', "Two or more persons are said to consent", 2),
    # footnote marker inside the heading
    ("4", "Legal recognition of electronic signatures.", "Where any law provides that information", 3),
    # India Code's heading differs slightly from the PDF's ("Loan" / "Loans")
    ("5", "Loan to directors, etc.", "(1) No company shall advance any loan.", 3),
    # heading only in the margin: found from the first words of the text
    ("6", "Recovery of rent.", "Where the tenant fails to pay the rent within one month", 3),
    # listed in the arrangement only: no page rather than the wrong one
    ("7", "Power to make rules.", "The Government may make rules.", None),
])
def test_find_section_page(number, heading, text, page):
    assert find_section_page(PAGES, number, heading, text) == page


def test_footnote_numbers_are_not_sections():
    # "1. Subs. by Act 10 of 2009" at the foot of page 3 is a footnote, not section 1.
    assert find_section_page(PAGES, "1", "Short title.", "This Act may be called the Example Act.") == 2
