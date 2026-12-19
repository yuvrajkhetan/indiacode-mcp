"""Pure helpers: text cleanup, ranking, grouping and parsing. No network access here."""

from __future__ import annotations

import html
import re
import unicodedata
from typing import Any, Iterable

# --------------------------------------------------------------------------- jurisdictions

# Jurisdictions as India Code names them. The search uses a case-insensitive match on
# these, because some records use other letter cases (all Puducherry records are
# stored as "puducherry").
JURISDICTIONS = [
    "CENTRAL",
    "Andaman and Nicobar Islands", "Andhra Pradesh", "Arunachal Pradesh", "Assam",
    "Bihar", "Chandigarh", "Chhattisgarh",
    "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Goa", "Gujarat",
    "Haryana", "Himachal Pradesh", "Jammu and Kashmir", "Jharkhand", "Karnataka",
    "Kerala", "Ladakh", "Lakshadweep", "Madhya Pradesh", "Maharashtra", "Manipur",
    "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Puducherry", "Punjab",
    "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana", "Tripura", "Uttar Pradesh",
    "Uttarakhand", "West Bengal",
]
_JURISDICTION_ALIASES = {
    "central": "CENTRAL", "centre": "CENTRAL", "center": "CENTRAL", "union": "CENTRAL",
    "india": "CENTRAL", "parliament": "CENTRAL", "cen": "CENTRAL",
    "nct of delhi": "Delhi", "new delhi": "Delhi", "orissa": "Odisha",
    "pondicherry": "Puducherry", "j&k": "Jammu and Kashmir", "jk": "Jammu and Kashmir",
    "up": "Uttar Pradesh", "mp": "Madhya Pradesh", "tn": "Tamil Nadu", "wb": "West Bengal",
    "uttaranchal": "Uttarakhand", "andaman": "Andaman and Nicobar Islands",
    "daman and diu": "Dadra and Nagar Haveli and Daman and Diu",
    "dadra and nagar haveli": "Dadra and Nagar Haveli and Daman and Diu",
}


def normalize_jurisdiction(value: str | None) -> str | None:
    """Map user input to India Code's jurisdiction name. Raises ValueError if unknown."""
    if value is None or not value.strip():
        return None
    low = value.strip().lower()
    if low in _JURISDICTION_ALIASES:
        return _JURISDICTION_ALIASES[low]
    for j in JURISDICTIONS:
        if j.lower() == low:
            return j
    matches = [j for j in JURISDICTIONS if low in j.lower()]
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f"Unknown jurisdiction {value!r}. Use one of: " + ", ".join(JURISDICTIONS))


# --------------------------------------------------------------------------- text cleanup

_LUCENE_SPECIAL = re.compile(r'([+\-!(){}\[\]^"~*?:\\/]|&&|\|\|)')


def escape_query(text: str) -> str:
    return _LUCENE_SPECIAL.sub(r"\\\1", text)


def html_to_text(value: str | None) -> str:
    """Turn India Code's HTML fragments into readable plain text."""
    if not value:
        return ""
    s = value
    s = re.sub(r"<sup>\s*([^<]{1,8}?)\s*</sup>", r"[\1]", s, flags=re.I)
    s = re.sub(r"<\s*(br|hr)[^>]*>", "\n", s, flags=re.I)
    s = re.sub(r"</\s*(p|div|center|li|tr|h\d|table)\s*>", "\n", s, flags=re.I)
    s = re.sub(r"<\s*li[^>]*>", "\n- ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(html.unescape(s))
    s = s.replace(" ", " ").replace("\t", " ")
    s = re.sub(r"[    ]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


# --------------------------------------------------------------------------- sections

def natural_key(section_number: str | None) -> tuple:
    s = (section_number or "").strip()
    m = re.match(r"^(\d+)(.*)$", s)
    if m:
        return (0, int(m.group(1)), m.group(2).strip(" .-").upper())
    return (1, 0, s.upper())


def normalize_section_number(value: str) -> list[str]:
    """Candidate spellings for a section number such as '10A', '10-A' or 'Section 10 A'."""
    v = value.strip()
    v = re.sub(r"^(section|sec\.?|s\.)\s*", "", v, flags=re.I).strip()
    compact = re.sub(r"[\s\-]+", "", v)
    out = [v, compact, compact.upper()]
    m = re.match(r"^(\d+)([A-Za-z]+)$", compact)
    if m:
        out += [f"{m.group(1)}-{m.group(2).upper()}", f"{m.group(1)} {m.group(2).upper()}"]
    seen: list[str] = []
    for c in out:
        if c and c not in seen:
            seen.append(c)
    return seen


_AMENDING_ACT = re.compile(r"\bAct\s+(\d+)\s+of\s+(\d{4})\b", re.I)


def latest_amending_act(footnotes: Iterable[str]) -> dict[str, Any] | None:
    """The most recent 'Act N of YYYY' cited in section footnotes, as a currency signal."""
    best: tuple[int, int] | None = None
    for f in footnotes:
        for m in _AMENDING_ACT.finditer(f or ""):
            key = (int(m.group(2)), int(m.group(1)))
            if best is None or key > best:
                best = key
    if not best:
        return None
    return {"act": f"Act {best[1]} of {best[0]}", "year": best[0]}


# --------------------------------------------------------------------------- repealed Acts

# Historical repealed Acts are stored with a title like
# "The Opium Act, 1878, 1 of 1878 (Rep., Act 61 of 1985)" and no other metadata.
_REPEALED_TITLE = re.compile(
    r"^(?P<name>.*?)\s*,?\s*(?P<number>\d+)\s+of\s+(?P<year>\d{4})\s*,?\s*\((?P<note>.*)\)?\s*$",
    re.I,
)


def parse_repealed_title(title: str | None) -> dict[str, Any] | None:
    """Pull the name, number, year and repeal note out of a repealed Act's title."""
    if not title or not re.search(r"\(\s*Rep\b", title, re.I):
        return None
    out: dict[str, Any] = {"repealed": True}
    note = re.search(r"\((\s*Rep\b.*?)\)?\s*$", title, re.I)
    if note:
        out["repeal_note"] = note.group(1).strip().rstrip(")").strip()
    m = _REPEALED_TITLE.match(title)
    if m:
        out["name"] = m.group("name").strip(" ,")
        out["act_number"] = m.group("number")
        out["year"] = m.group("year")
    return out


# --------------------------------------------------------------------------- ranking

# Common short names. Each pattern is matched against the lower-cased query.
ABBREVIATIONS: list[tuple[str, str]] = [
    (r"\bipc\b", "indian penal code"),
    (r"\bcr\.?\s?p\.?\s?c\.?(?=\s|$)", "code of criminal procedure"),
    (r"\bc\.?p\.?c\.?(?=\s|$)", "code of civil procedure"),
    (r"\bbnss\b", "bharatiya nagarik suraksha sanhita"),
    (r"\bbns\b", "bharatiya nyaya sanhita"),
    (r"\bbsa\b", "bharatiya sakshya adhiniyam"),
    (r"\bit\s+act\b", "information technology act"),
    (r"\bibc\b", "insolvency and bankruptcy code"),
    (r"\brti\b", "right to information"),
    (r"\bndps\b", "narcotic drugs and psychotropic substances"),
    (r"\bpocso\b", "protection of children from sexual offences"),
    (r"\bfema\b", "foreign exchange management"),
    (r"\bpmla\b", "prevention of money-laundering"),
    (r"\bsarfaesi\b", "securitisation and reconstruction of financial assets and enforcement of security interest"),
    (r"\buapa\b", "unlawful activities prevention"),
    (r"\bni\s+act\b", "negotiable instruments act"),
    (r"\btpa\b", "transfer of property"),
    (r"\bdpdp\b", "digital personal data protection"),
    (r"\bcgst\b", "central goods and services tax"),
    (r"\bigst\b", "integrated goods and services tax"),
    (r"\bsgst\b", "state goods and services tax"),
    (r"\bgst\b", "goods and services tax"),
    (r"\brera\b", "real estate regulation and development"),
    (r"\bposh\b", "sexual harassment of women at workplace"),
    (r"\bmv\s+act\b", "motor vehicles act"),
    (r"\bid\s+act\b", "industrial disputes act"),
    (r"\brpa\b", "representation of the people"),
    (r"\bfcra\b", "foreign contribution regulation"),
    (r"\bmgnrega\b", "mahatma gandhi national rural employment guarantee"),
    (r"\brte\b", "right of children to free and compulsory education"),
    (r"\bpwdva\b", "protection of women from domestic violence"),
    (r"\bsc\s*/\s*st\s+act\b", "scheduled castes and the scheduled tribes prevention of atrocities act"),
    (r"\bnia\s+act\b", "national investigation agency act"),
    (r"\bafspa\b", "armed forces special powers"),
    (r"\bsebi\s+act\b", "securities and exchange board of india act"),
    (r"\bepf\b", "employees provident funds and miscellaneous provisions"),
    (r"\besi\s+act\b", "employees state insurance act"),
]


def expand_abbreviations(query: str) -> str:
    q = query
    for pattern, full in ABBREVIATIONS:
        q = re.sub(pattern, full, q, flags=re.I)
    return q


_STOP = {"the", "of", "and", "a", "an", "in", "for", "to", "on", "by", "with", "or"}


def _tokens(text: str) -> list[str]:
    toks = re.findall(r"[a-z0-9]+", text.lower().replace("&", " and "))
    out = []
    for t in toks:
        if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.append(t)
    return out


def title_score(query: str, title: str) -> float:
    """How well a title matches a query, from 0 to 1."""
    q = [t for t in _tokens(query) if t not in _STOP]
    if not q:
        return 0.0
    tt = [t for t in _tokens(title) if t not in _STOP]
    tset = set(tt)
    hits = sum(1 for t in set(q) if t in tset)
    coverage = hits / len(set(q))
    precision = hits / max(1, len(tset))
    phrase = 1.0 if " ".join(q) in " ".join(tt) else 0.0
    return 0.6 * coverage + 0.25 * precision + 0.15 * phrase


def rerank(query: str, items: list[dict[str, Any]], title_of, title_weight: float,
           bonus_of=None) -> list[dict[str, Any]]:
    """Blend the search engine's order with title similarity (plus an optional bonus,
    e.g. for Central Acts). Stable for ties."""
    n = max(1, len(items))
    scored = []
    for i, it in enumerate(items):
        engine = 1.0 - i / n
        score = title_weight * title_score(query, title_of(it) or "") + (1 - title_weight) * engine
        if bonus_of is not None:
            score += bonus_of(it)
        scored.append((-score, i, it))
    scored.sort()
    return [it for _, _, it in scored]


# --------------------------------------------------------------------------- grouping copies

def title_key(title: str | None) -> str:
    """Key under which a State's copy of an Act groups with the Central Act.

    'THE CODE OF CRIMINAL PROCEDURE, 1973' and 'The Code of Criminal Procedure, 1973.'
    share a key; text after the year, such as '(Central Act 21 of 2000)', is ignored.
    """
    t = (title or "").lower()
    m = re.search(r"\b(1[6-9]\d\d|20\d\d)\b", t)
    if m:
        t = t[: m.end()]
    words = [w for w in re.findall(r"[a-z0-9]+", t.replace("&", " and ")) if w != "the"]
    return " ".join(words)


# --------------------------------------------------------------------------- PDF file choice

_HINDI_NAME = re.compile(r"^h(h|\d)|hindi", re.I)


def is_hindi_filename(name: str | None) -> bool:
    return bool(_HINDI_NAME.search(name or ""))


def order_pdfs(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """PDFs only, English before Hindi (India Code names Hindi files H..., e.g. H2000-21.pdf)."""
    pdfs = [f for f in files if (f.get("name") or "").lower().endswith(".pdf")]
    return sorted(pdfs, key=lambda f: is_hindi_filename(f.get("name")))


def text_file_for(pdf_name: str, texts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The extracted-text file for a PDF. Names can differ in case, and stale copies exist,
    so prefer an exact match, then the largest case-insensitive match."""
    want = (pdf_name + ".txt")
    exact = [t for t in texts if t.get("name") == want]
    if exact:
        return exact[0]
    loose = [t for t in texts if (t.get("name") or "").lower() == want.lower()]
    if loose:
        return max(loose, key=lambda t: t.get("size_bytes") or 0)
    return None


# --------------------------------------------------------------------------- chapters

# PDF text sometimes loses the space ("CHAPTERV"), so CHAPTER may run straight into its number.
_CHAPTER = re.compile(r"^(CHAPTER(?=\s*[IVXLCDM\d])|PART(?=\s))\s*([IVXLCDM]+[A-Z]{0,2}|\d+[A-Z]{0,2})\b\.?\s*[-—–.:]*\s*(.*)$")
_SECTION = re.compile(r"^(\d{1,4}[A-Z]{0,4})\.\s+\S")
_BODY_START = re.compile(r"\bACT\s+NO\.?\s*\d+\s+OF\s+\d{4}|\bBE\s+it\s+enacted\b", re.I)


def parse_chapters(text: str, known_sections: list[str] | None = None) -> list[dict[str, Any]]:
    """Chapter outline from an Act's 'ARRANGEMENT OF SECTIONS' page.

    Returns [{"chapter": "CHAPTER II", "title": "...", "first_section": "10",
    "last_section": "30"}, ...]. Empty when the text has no usable arrangement.
    """
    start = text.find("ARRANGEMENT OF SECTIONS")
    if start < 0:
        return []
    body = _BODY_START.search(text, start)
    end = body.start() if body else min(len(text), start + 150_000)
    lines = [ln.strip() for ln in text[start:end].splitlines()]
    lines = [ln for ln in lines if ln]

    chapters: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    collecting_title = False
    for ln in lines:
        m = _CHAPTER.match(ln)
        if m and m.group(1) == "CHAPTER":
            current = {"chapter": f"CHAPTER {m.group(2)}", "title": m.group(3).strip(),
                       "first_section": None, "last_section": None}
            chapters.append(current)
            collecting_title = True
            continue
        s = _SECTION.match(ln)
        if s:
            collecting_title = False
            if current is not None:
                if current["first_section"] is None:
                    current["first_section"] = s.group(1)
                current["last_section"] = s.group(1)
            continue
        if collecting_title and current is not None:
            if ln.upper() == ln and not ln.startswith("SECTIONS") and not (m and m.group(1) == "PART"):
                current["title"] = (current["title"] + " " + ln).strip()
            elif ln.startswith("SECTIONS"):
                continue
            else:
                collecting_title = False

    out = [c for c in chapters if c["first_section"]]
    for c in out:
        c["title"] = re.sub(r"\s+", " ", c["title"]).strip(" .-—")
    if known_sections is not None:
        known = set(known_sections)
        out = [c for c in out if c["first_section"] in known]
    return out if len(out) >= 2 else []


def assign_chapters(section_numbers: list[str], chapters: list[dict[str, Any]]) -> dict[str, str]:
    """Map each section number (in Act order) to the chapter it falls in."""
    starts = {c["first_section"]: c["chapter"] for c in chapters}
    out: dict[str, str] = {}
    current: str | None = None
    for num in section_numbers:
        if num in starts:
            current = starts[num]
        if current:
            out[num] = current
    return out


# ------------------------------------------------------------------ text quality
#
# India Code's own text for old or scanned documents is often a poor OCR of the scan
# ("Received tlie ccsse~zt of tlze Goves.~zo~~"). These checks decide when to OCR a
# document again and whether the result is better, and flag text that stays unreliable.

SUSPECT_QUALITY = 0.90   # below this, try our own OCR
POOR_QUALITY = 0.85      # below this after everything, warn that the text is unreliable

_WORD = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*")
_WORD_CASE = re.compile(r"[a-z]+|[A-Z][a-z]+|[A-Z]+")
_EDGE_PUNCT = "()[]{}.,;:'\"“”‘’—–-*!?|/\\"
_NOT_A_WORD = re.compile(r"[\d.,()\-/:]+|[ivxlcdm]+|[IVXLCDM]+|\d+[A-Za-z]{0,3}|\(?[a-z]{1,2}\)?|[A-Z]\.?")
# Common Hindi words as they appear when Hindi in the legacy Kruti Dev font is read as
# Latin text: ke, ka, ki, mein, hai, aur, ki (that), se, ya.
_KRUTIDEV_WORDS = {"ds", "dk", "dh", "esa", "gS", "vkSj", "fd", "ls", ";k", "dks", "rFkk", "gks", "fy;s", "x;k"}


def is_legacy_hindi(text: str) -> bool:
    """Hindi typed in a legacy font, which reads as Latin junk ("foHkkx ea=ky;")."""
    toks = text.split()
    if len(toks) < 30:
        return False
    hits = sum(t.strip(",.-") in _KRUTIDEV_WORDS for t in toks)
    return hits / len(toks) > 0.04 or text.count("¼") + text.count("½") > len(toks) / 50


def _other_script(tok: str) -> bool:
    """A word in another script (Hindi in Devanagari, for example): not English, not junk."""
    return any((ch.isalpha() and ord(ch) > 0x24F) or unicodedata.category(ch) in ("Mn", "Mc") for ch in tok)


# Gazette numbers, file references and the like ("G.S.R", "133(E)", "Delhi-110064",
# "2(11)/2023-CL&DG"): neither words nor junk. Letter-digit mash-ups with no such
# punctuation ("I8BCi") still count as junk.
_REFERENCE = re.compile(r"(?:[A-Za-z]\.){1,5}[A-Za-z]?|(?=.*\d)(?=.*[/()\-:&+_]).+")


def _word_tokens(text: str) -> list[str]:
    toks = (t.strip(_EDGE_PUNCT) for t in re.split(r"[\s—–]+", text))
    return [t for t in toks if t and not _NOT_A_WORD.fullmatch(t) and not _REFERENCE.fullmatch(t)
            and not _other_script(t)]


def _is_good_word(tok: str) -> bool:
    return (bool(_WORD.fullmatch(tok)) and bool(re.search(r"[aeiouyAEIOUY]", tok))
            and all(_WORD_CASE.fullmatch(p) for p in re.split(r"['’-]", tok) if p))


# English legal text, even badly misread, is 18 to 33% these words; English OCR of a
# Hindi page produces word-like junk with almost none of them.
_ENGLISH_COMMON = set("the of and or to in by for any such shall be is as may on with under this "
                      "that which other not all from".split())


def looks_english(text: str) -> bool:
    """False for text that is not English, such as English OCR of a Hindi page."""
    toks = _word_tokens(text)
    if len(toks) < 30:
        return True  # too little to tell
    return sum(t.lower() in _ENGLISH_COMMON for t in toks) / len(toks) >= 0.05


def good_words(text: str) -> int:
    """How many tokens look like real English words: rewards both coverage and quality."""
    return sum(_is_good_word(t) for t in _word_tokens(text))


def text_quality(text: str, min_words: int = 30) -> float | None:
    """Share of tokens that look like real English words (0 to 1).

    None when there is too little text to judge, or the text is not English (Devanagari,
    or Hindi in a legacy font), since English OCR can't improve those.
    """
    letters = sum(ch.isalpha() for ch in text)
    if letters < 5 * min_words or not looks_english(text):
        return None
    latin = sum("a" <= ch <= "z" or "A" <= ch <= "Z" for ch in text)
    if latin / letters < 0.6 or is_legacy_hindi(text):
        return None
    toks = _word_tokens(text)
    if len(toks) < min_words:
        return None
    return sum(_is_good_word(t) for t in toks) / len(toks)


def ocr_is_better(old: str, new: str) -> bool:
    """Whether OCR text should replace existing text. Protects against OCR making a
    document worse: the new text must be clearly fuller (and no less clean), or clearly
    cleaner (and about as full)."""
    old_words, new_words = good_words(old), good_words(new)
    q_old, q_new = text_quality(old), text_quality(new)
    if new_words >= max(1.15 * old_words, old_words + 20):
        return q_old is None or q_new is None or q_new >= q_old - 0.03
    return (q_old is not None and q_new is not None and q_new >= q_old + 0.03
            and new_words >= 0.95 * old_words)


# ---------------------------------------------------------------- finding a section in its PDF

def flat_text(text: str) -> str:
    """One line of plain text: quotes and dashes unified, whitespace collapsed."""
    t = unicodedata.normalize("NFKC", text or "")
    t = t.translate(str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'}))
    t = re.sub(r"[\u2010-\u2015\u2212]", "-", t)
    return re.sub(r"\s+", " ", t).strip()


_ALNUM = re.compile(r"[A-Za-z0-9]+")
# A run of "12. Heading. 13. Heading." entries: the arrangement of sections at the front.
_INDEX_ENTRY = re.compile(r"(?<![\w.])\d{1,4}[A-Z]{0,4}\. [^.]{3,160}\. (?=\[?\d{1,4}[A-Z]{0,4}\. )")


# Between words of a heading or text, PDFs can have punctuation, footnote markers ("1 [") and
# omission stars, e.g. "Legal recognition of 1 [electronic signatures]".
_GAP = r"(?:[^A-Za-z0-9]|\d{1,2}\s*\[|\*){0,8}"
_BODY_STARTS = (re.compile(r"\b(?:be\s+it\s+enacted|it\s+is\s+hereby\s+enacted)\b", re.I),
                re.compile(r"\bWHEREAS\b|\bWhereas\s+it\s+is\s+expedient"))


def _words_pattern(text: str, n: int, loose_endings: bool = False) -> str | None:
    words = _ALNUM.findall(text)[:n]
    if not words:
        return None
    tail = r"[a-z]{0,3}" if loose_endings else ""  # "Loan" also matches "Loans"
    return _GAP.join(re.escape(w) + tail for w in words)


def is_index_page(page: str) -> bool:
    return "ARRANGEMENT OF SECTIONS" in page.upper() or len(_INDEX_ENTRY.findall(page)) >= 6


def body_pages(pages: list[str]) -> list[int]:
    """1-based numbers of the pages after the arrangement of sections at the front."""
    for i, page in enumerate(pages, 1):
        if any(p.search(page) for p in _BODY_STARTS):
            return list(range(i, len(pages) + 1))
    return [i for i, page in enumerate(pages, 1) if not is_index_page(page)]


def find_section_page(pages: list[str], number: str, heading: str | None, text: str | None,
                      search_in: list[int] | None = None) -> int | None:
    """The 1-based page of an Act's PDF on which a section starts, or None if unsure.

    `pages` are the PDF's pages as flat_text; `search_in` is body_pages(pages), passed in when
    finding many sections. Tries, in order: the number followed by the heading and a dash
    (how most PDFs print it); the number followed by the first words of the text (PDFs with
    headings in the margin); the number followed by the first words of the heading (India
    Code's heading can differ slightly from the PDF's); the number followed within a few
    lines by the first words of the text (headings changed by amendment).
    """
    search_in = search_in if search_in is not None else body_pages(pages)
    lead = rf"(?<![\w.]){re.escape(number.strip())}\s*\.{_GAP}"
    heading = re.sub(r"[\[\]]", " ", heading or "")
    body = flat_text(text or "")
    tries = []
    full = _words_pattern(heading, 6, loose_endings=True)
    if full:
        tries.append(lead + full + r"[^A-Za-z0-9]{0,3}-")
    opening = _words_pattern(body, 6)
    if opening:
        tries.append(lead + opening)
    short = _words_pattern(heading, 3, loose_endings=True)
    if short:
        tries.append(lead + short)
    opening = _words_pattern(body, 5)
    if opening:
        tries.append(lead + r".{0,250}?" + opening)
    for pattern in tries:
        rx = re.compile(pattern, re.I)
        for i in search_in:
            if rx.search(pages[i - 1]):
                return i
    return None
