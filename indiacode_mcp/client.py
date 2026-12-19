"""Async client for the India Code (DSpace 7) public REST API.

India Code (https://indiacode.gov.in) is the Government of India's official repository
of Central and State legislation. Its web UI is a DSpace 7 app backed by a public,
unauthenticated REST API at /server/api. Everything is linked through an ``act_id``
(for example ``AC_CEN_3_20_00035_187209_1523268996428``): the Act itself, each of its
sections, and its rules, regulations, notifications, orders and so on all carry it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import httpx

from .cache import Cache
from .parsing import (
    POOR_QUALITY,
    SUSPECT_QUALITY,
    find_section_page,
    flat_text,
    is_hindi_filename,
    is_legacy_hindi,
    looks_english,
    ocr_is_better,
    order_pdfs,
    parse_chapters,
    text_file_for,
    text_quality,
)

log = logging.getLogger(__name__)

SITE = "https://indiacode.gov.in"
API = f"{SITE}/server/api"
USER_AGENT = "indiacode-mcp/0.2 (+https://modelcontextprotocol.io)"

# Values of the dc.identifier.collection field, i.e. the document types.
DOCUMENT_TYPES: dict[str, str] = {
    "act": "ACT",
    "section": "SECTION",
    "rule": "RULE",
    "regulation": "REGULATION",
    "notification": "NOTIFICATION",
    "order": "ORDER",
    "ordinance": "ORDINANCE",
    "central_ordinance": "CENTRAL_ORDINANCE",
    "circular": "CIRCULAR",
    "statute": "STATUTE",
    "schedule": "SCHEDULE",
    "form": "FORM",
    "amendment": "ACT_AMENDMENT",
}
COLLECTION_TO_TYPE = {v: k for k, v in DOCUMENT_TYPES.items()}

# Historical repealed Acts have no document type at all; this finds them.
REPEALED_CLAUSE = "-dc.identifier.collection:[* TO *]"

TTL_SEARCH = 6 * 3600
TTL_ITEM = 24 * 3600
TTL_HANDLE = 7 * 86400
TTL_FILE_TEXT = 90 * 86400  # keyed by file id and checksum, so effectively immutable

MAX_PDF_MB = int(os.environ.get("INDIACODE_MAX_PDF_MB", "150"))
OCR_MAX_PAGES = int(os.environ.get("INDIACODE_OCR_MAX_PAGES", "60"))
# Tesseract processes allowed at once across all requests (each can use ~250 MB).
OCR_WORKERS = max(1, int(os.environ.get("INDIACODE_OCR_WORKERS", "0")) or min(4, os.cpu_count() or 1))
_OCR_SLOTS = threading.BoundedSemaphore(OCR_WORKERS)
# Seconds of OCR per request, and OCR_MAX_PAGES is pages per request. OCR'd pages are
# cached, so asking for the document again carries on where the last request stopped.
OCR_TIME_BUDGET = float(os.environ.get("INDIACODE_OCR_TIME_BUDGET", "30"))
# India Code text this thin for the PDF's size probably covers only part of a scan.
SPARSE_BYTES_PER_CHAR = 400
# India Code's own text extraction sometimes stops at 100,000 characters; text of almost
# exactly that length is treated as cut off.
DSPACE_TEXT_CAP = range(99_900, 100_001)
SHORT_TEXT = 2_000           # extracted text this short may mean a scanned PDF
MIN_PAGE_CHARS = 40          # a page with less text than this is treated as scanned

# Links to a section open its Act's PDF at the section's page. Finding the page means reading
# the PDF once (cached afterwards); a request waits this long for that before linking to the
# PDF without a page. PDFs larger than PAGE_LOOKUP_MAX_MB are linked without a page.
PAGE_LOOKUP_SECONDS = float(os.environ.get("INDIACODE_PAGE_LOOKUP_SECONDS", "10"))
PAGE_LOOKUP_MAX_MB = float(os.environ.get("INDIACODE_PAGE_LOOKUP_MAX_MB", "40"))

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
HANDLE_RE = re.compile(r"(\d{5,}/\d+)")
ACT_ID_RE = re.compile(r"^AC_[A-Z0-9_\-]+$", re.I)


class PageCache:
    """Get and set cached OCR text by page index (thread-safe through Cache)."""

    def __init__(self, get, set_):
        self.get, self.set = get, set_


def _pages(nums: list[int]) -> str:
    return ", ".join(map(str, nums[:12])) + (f" and {len(nums) - 12} more" if len(nums) > 12 else "")


def with_warning(result: dict[str, Any]) -> dict[str, Any]:
    """Add a plain-language warning when the text can't be relied on as it stands."""
    text = result["text"]
    notes = []
    quality = text_quality(text)
    if is_legacy_hindi(text):
        notes.append("Much of this text is Hindi in an old font encoding, which reads as gibberish; "
                     "open the PDF to read it.")
    elif quality is not None and quality < POOR_QUALITY:
        notes.append(f"This text looks garbled (a poor machine reading of a scan; about {quality:.0%} "
                     "of words read cleanly). Check names, numbers and wording against the PDF before relying on them.")
    elif result.get("poor_pages"):
        notes.append(f"Page(s) {_pages(result['poor_pages'])} still look garbled after OCR; check them against the PDF.")
    if result.get("unreadable_pages"):
        notes.append(f"Scanned page(s) {_pages(result['unreadable_pages'])} could not be read as English "
                     "(they may be in Hindi); see the PDF.")
    if result.get("unfinished_pages"):
        notes.append(f"OCR stopped at its per-request limit with {len(result['unfinished_pages'])} page(s) not yet "
                     "re-read. Ask for this document again to continue; pages already read are saved.")
    out = {k: v for k, v in result.items() if k not in ("poor_pages", "unfinished_pages", "unreadable_pages")}
    if notes:
        out["warning"] = " ".join(notes)
    return out


class IndiaCodeError(Exception):
    """An anticipated failure with a message fit to show the model."""


def first(md: dict[str, list[dict[str, Any]]], key: str) -> str | None:
    vals = md.get(key)
    if not vals:
        return None
    v = vals[0].get("value")
    return v if v not in ("", None) else None


def page_url(handle: str | None, uuid: str | None = None) -> str | None:
    if handle:
        return f"{SITE}/handle/{handle}"
    if uuid:
        return f"{SITE}/items/{uuid}"
    return None


def jurisdiction_clause(name: str) -> str:
    # A query clause rather than an exact-match filter, so letter case does not matter.
    return f'dc.identifier.state_name:"{name}"'


def ocr_available() -> bool:
    enabled = os.environ.get("INDIACODE_OCR", "on").lower() not in ("off", "0", "false", "no")
    return enabled and shutil.which("tesseract") is not None


class IndiaCodeClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, cache: Cache | None = None,
                 timeout: float = 60.0, max_concurrency: int = 4) -> None:
        self._http = httpx.AsyncClient(
            base_url=API,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            transport=transport,
        )
        self._sem = asyncio.Semaphore(max_concurrency)
        self.cache = cache if cache is not None else Cache()
        self._page_reads: dict[str, asyncio.Future] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ HTTP
    async def _get(self, path: str, params: list[tuple[str, str]] | None = None, ttl: float = TTL_SEARCH) -> Any:
        key = "api:" + path + "?" + "&".join(f"{k}={v}" for k, v in (params or []))
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                async with self._sem:
                    r = await self._http.get(path, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_exc = e
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 404:
                raise IndiaCodeError(f"Not found on India Code: {path}")
            if r.status_code >= 500 or r.status_code == 429:
                last_exc = IndiaCodeError(f"India Code returned HTTP {r.status_code}")
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise IndiaCodeError(f"India Code rejected the request (HTTP {r.status_code}): {r.text[:300]}")
            data = r.json()
            self.cache.set(key, data, ttl)
            return data
        raise IndiaCodeError(f"India Code is not responding right now ({last_exc}). Try again shortly.")

    async def _download(self, url: str, max_bytes: int, suffix: str = "") -> str:
        """Stream a file to a temporary path (the caller deletes it)."""
        fd, path = tempfile.mkstemp(prefix="indiacode-", suffix=suffix)
        size = 0
        try:
            with os.fdopen(fd, "wb") as out:
                async with self._sem:
                    async with self._http.stream("GET", url, headers={"Accept": "*/*"}) as r:
                        if r.status_code >= 400:
                            raise IndiaCodeError(f"Could not download file (HTTP {r.status_code})")
                        async for chunk in r.aiter_bytes():
                            size += len(chunk)
                            if size > max_bytes:
                                raise IndiaCodeError(
                                    f"File is larger than {max_bytes // 1_000_000} MB; open it from the link instead.")
                            out.write(chunk)
            return path
        except BaseException:
            os.unlink(path)
            raise

    async def _download_text(self, url: str) -> str:
        path = await self._download(url, 50_000_000)
        try:
            with open(path, "rb") as f:
                return f.read().decode("utf-8", errors="replace").strip()
        finally:
            os.unlink(path)

    # ---------------------------------------------------------------- search
    async def discover(
        self,
        query: str = "*",
        filters: list[tuple[str, str]] | None = None,
        page: int = 0,
        size: int = 10,
        sort: str | None = None,
        embed_files: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        params: list[tuple[str, str]] = [("query", query or "*"), ("dsoType", "ITEM"),
                                         ("page", str(page)), ("size", str(size))]
        for field, value in filters or []:
            params.append((f"f.{field}", f"{value},equals"))
        if sort:
            params.append(("sort", sort))
        if embed_files:
            params.append(("embed", "bundles/bitstreams"))
        data = await self._get("/discover/search/objects", params)
        sr = data.get("_embedded", {}).get("searchResult", {})
        objs = sr.get("_embedded", {}).get("objects", [])
        items = [o["_embedded"]["indexableObject"] for o in objs if "_embedded" in o]
        return items, sr.get("page", {})

    async def facet_counts(self, facet: str, filters: list[tuple[str, str]]) -> dict[str, int]:
        params: list[tuple[str, str]] = [("query", "*"), ("size", "50")]
        params += [(f"f.{k}", f"{v},equals") for k, v in filters]
        data = await self._get(f"/discover/facets/{facet}", params)
        return {v["label"]: v.get("count", 0) for v in data.get("_embedded", {}).get("values", [])}

    # ----------------------------------------------------------------- items
    async def item(self, uuid: str) -> dict[str, Any]:
        return await self._get(f"/core/items/{uuid}", [("embed", "bundles/bitstreams")], ttl=TTL_ITEM)

    async def item_by_handle(self, handle: str) -> dict[str, Any]:
        found = await self._get("/pid/find", [("id", handle)], ttl=TTL_HANDLE)
        if found.get("type") != "item":
            raise IndiaCodeError(f"Handle {handle} is a {found.get('type')}, not a document.")
        return await self.item(found["uuid"])

    async def resolve(self, ref: str) -> dict[str, Any]:
        """Resolve a uuid, handle, India Code URL or act_id to an item (with files)."""
        ref = (ref or "").strip()
        if not ref:
            raise IndiaCodeError("Give a document id, handle, India Code link or act_id.")
        if ACT_ID_RE.match(ref):
            return await self.act_by_act_id(ref)
        m = UUID_RE.search(ref)
        if m:
            return await self.item(m.group(0).lower())
        m = HANDLE_RE.search(ref)
        if m:
            return await self.item_by_handle(m.group(1))
        raise IndiaCodeError(
            f"Could not read {ref!r} as an India Code id. Expected an item id (UUID), a handle "
            "like 123456789/496413, an indiacode.gov.in link, or an act_id like AC_CEN_..."
        )

    async def act_by_act_id(self, act_id: str) -> dict[str, Any]:
        items, _ = await self.discover(filters=[("act_id", act_id), ("identifier_collection", "ACT")], size=1)
        if not items:
            raise IndiaCodeError(f"No Act with act_id {act_id} on India Code.")
        return await self.item(items[0]["uuid"])

    async def items_with_files(self, uuids: list[str]) -> dict[str, dict[str, Any]]:
        """Items by id, with their file lists, in one request."""
        uuids = [u for u in dict.fromkeys(uuids) if UUID_RE.fullmatch(u or "")]
        if not uuids:
            return {}
        found, _ = await self.discover("search.resourceid:(" + " OR ".join(uuids) + ")", [],
                                       size=len(uuids), embed_files=True)
        return {it["uuid"]: it for it in found}

    async def acts_with_files(self, act_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Acts by act_id, with their file lists, in one request."""
        act_ids = [a for a in dict.fromkeys(act_ids) if a and ACT_ID_RE.match(a)]
        if not act_ids:
            return {}
        query = "dc.identifier.act_id:(" + " OR ".join(f'"{a}"' for a in act_ids) + ")"
        found, _ = await self.discover(query, [("identifier_collection", "ACT")], size=2 * len(act_ids),
                                       embed_files=True)
        out: dict[str, dict[str, Any]] = {}
        for it in found:
            out.setdefault(first(it.get("metadata", {}), "dc.identifier.act_id") or "", it)
        return out

    async def all_children(self, act_id: str, collection: str, cap: int = 3000) -> list[dict[str, Any]]:
        filters = [("act_id", act_id), ("identifier_collection", collection)]
        size = 100
        items, page = await self.discover(filters=filters, size=size)
        total = min(page.get("totalElements", 0), cap)
        pages = (total + size - 1) // size
        if pages > 1:
            rest = await asyncio.gather(*[self.discover(filters=filters, size=size, page=p) for p in range(1, pages)])
            for chunk, _ in rest:
                items.extend(chunk)
        return items[:cap]

    # ----------------------------------------------------------------- files
    @staticmethod
    def files(item: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        bundles = item.get("_embedded", {}).get("bundles", {}).get("_embedded", {}).get("bundles", [])
        for b in bundles:
            for bs in b.get("_embedded", {}).get("bitstreams", {}).get("_embedded", {}).get("bitstreams", []):
                out.setdefault(b["name"], []).append({
                    "name": bs.get("name"),
                    "size_bytes": bs.get("sizeBytes"),
                    "download_url": f"{API}/core/bitstreams/{bs['uuid']}/content",
                    "_uuid": bs["uuid"],
                    "_md5": (bs.get("checkSum") or {}).get("value", ""),
                })
        return out

    @classmethod
    def english_pdf(cls, item: dict[str, Any]) -> dict[str, Any] | None:
        """The item's English PDF on India Code, if it has one."""
        pdfs = [f for f in order_pdfs(cls.files(item).get("ORIGINAL", [])) if not is_hindi_filename(f["name"])]
        return pdfs[0] if pdfs else None

    def _pages_key(self, pdf: dict[str, Any]) -> str:
        return f"pages:{pdf['_uuid']}:{pdf['_md5']}"

    def cached_pdf_pages(self, pdf: dict[str, Any]) -> list[str] | None:
        return self.cache.get(self._pages_key(pdf))

    async def pdf_pages(self, pdf: dict[str, Any]) -> list[str] | None:
        """Each page's text (flat_text), from the PDF's text layer; cached. None if too large."""
        key = self._pages_key(pdf)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        if (pdf.get("size_bytes") or 0) > PAGE_LOOKUP_MAX_MB * 1_000_000:
            return None
        # One read per PDF, however many requests want it. It carries on when a request
        # stops waiting, so the next request finds the pages cached.
        read = self._page_reads.get(key)
        if read is None:
            read = asyncio.ensure_future(self._read_pdf_pages(pdf, key))
            self._page_reads[key] = read

            def done(f: asyncio.Future) -> None:
                self._page_reads.pop(key, None)
                if not f.cancelled() and f.exception():
                    log.warning("Could not read pages of %s: %s", pdf.get("name"), f.exception())

            read.add_done_callback(done)
        return await asyncio.shield(read)

    async def _read_pdf_pages(self, pdf: dict[str, Any], key: str) -> list[str]:
        path = await self._download(pdf["download_url"], int(PAGE_LOOKUP_MAX_MB * 1_000_000), ".pdf")
        try:
            pages = await asyncio.to_thread(_flat_pages, path)
        finally:
            os.unlink(path)
        self.cache.set(key, pages, TTL_FILE_TEXT)
        return pages

    async def section_page(self, pdf: dict[str, Any], number: str, heading: str | None, text: str | None,
                           wait: float | None = None) -> int | None:
        """The page of `pdf` on which a section starts, or None if not found in time."""
        try:
            if wait == 0:
                pages = self.cached_pdf_pages(pdf)
            else:
                pages = await asyncio.wait_for(self.pdf_pages(pdf), PAGE_LOOKUP_SECONDS if wait is None else wait)
        except (asyncio.TimeoutError, IndiaCodeError, httpx.HTTPError, OSError):
            return None
        except Exception as e:  # an unreadable PDF should only cost the page number
            log.warning("Could not find section %s in %s: %s", number, pdf.get("name"), e)
            return None
        if not pages:
            return None
        return find_section_page(pages, number, heading, text)

    @staticmethod
    def public_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in f.items() if not k.startswith("_")} for f in files]

    async def document_text(self, item: dict[str, Any]) -> dict[str, Any]:
        """Full text of an item's attached document, English PDF first.

        Returns {"text", "source", "ocr_pages"}. Uses India Code's own extracted text
        when it is complete; otherwise reads the PDF, running OCR on scanned pages.
        """
        files = self.files(item)
        pdfs = order_pdfs(files.get("ORIGINAL", []))
        if not pdfs:
            return {"text": "", "source": "no attached PDF", "ocr_pages": []}
        pdf = pdfs[0]
        tfile = text_file_for(pdf["name"], files.get("TEXT", []))
        if tfile:
            key = f"text:{tfile['_uuid']}:{tfile['_md5']}"
            text = self.cache.get(key)
            if text is None:
                text = await self._download_text(tfile["download_url"])
                self.cache.set(key, text, TTL_FILE_TEXT)
            if len(text) >= SHORT_TEXT and len(text) not in DSPACE_TEXT_CAP:
                own = {"text": text, "source": f"text extracted by India Code from {pdf['name']}", "ocr_pages": []}
                quality = text_quality(text)
                sparse = (pdf.get("size_bytes") or 0) / len(text) > SPARSE_BYTES_PER_CHAR
                if ocr_available() and ((quality is not None and quality < SUSPECT_QUALITY) or sparse):
                    # India Code's text looks garbled or incomplete: read the PDF ourselves and
                    # keep whichever is better.
                    alt = await self.pdf_text(pdf)
                    if ocr_is_better(text, alt["text"]):
                        alt = {**alt, "source": alt["source"] + "; used instead of India Code's own text, "
                                                                "which was garbled or incomplete"}
                        return with_warning(alt)
                    if alt.get("unfinished_pages"):
                        own["unfinished_pages"] = alt["unfinished_pages"]
                return with_warning(own)
        return with_warning(await self.pdf_text(pdf))

    async def pdf_text(self, pdf: dict[str, Any]) -> dict[str, Any]:
        key = f"pdf2:{pdf['_uuid']}:{pdf['_md5']}:ocr={int(ocr_available())}:{OCR_MAX_PAGES}"
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        page_key = f"ocrpage:{pdf['_uuid']}:{pdf['_md5']}"
        page_cache = PageCache(lambda i: self.cache.get(f"{page_key}:{i}"),
                               lambda i, t: self.cache.set(f"{page_key}:{i}", t, TTL_FILE_TEXT))
        path = await self._download(pdf["download_url"], MAX_PDF_MB * 1_000_000, ".pdf")
        try:
            result = await asyncio.to_thread(_extract_pdf, path, ocr_available(), OCR_MAX_PAGES,
                                             OCR_TIME_BUDGET, page_cache)
        finally:
            os.unlink(path)
        parts = [f"text read from {pdf['name']}"]
        if result["ocr_pages"]:
            parts.append(f"OCR on {len(result['ocr_pages'])} page(s) that were scanned or garbled: machine-read, "
                         "so check names and figures against the PDF")
        if result["skipped_ocr_pages"]:
            parts.append(f"{len(result['skipped_ocr_pages'])} scanned page(s) not read (OCR is not available)")
        out = {"text": result["text"], "source": "; ".join(parts), "ocr_pages": result["ocr_pages"]}
        for k in ("poor_pages", "unreadable_pages"):
            if result[k]:
                out[k] = result[k]
        if result["unfinished_pages"]:
            out["unfinished_pages"] = result["unfinished_pages"]  # don't cache: the next call continues
        else:
            self.cache.set(key, out, TTL_FILE_TEXT)
        return out

    async def chapters(self, item: dict[str, Any], section_numbers: list[str]) -> list[dict[str, Any]]:
        """Chapter outline of an Act, from the arrangement of sections in its English PDF."""
        files = self.files(item)
        pdfs = order_pdfs(files.get("ORIGINAL", []))
        if not pdfs:
            return []
        pdf = pdfs[0]
        key = f"chapters:{pdf['_uuid']}:{pdf['_md5']}"
        cached = self.cache.get(key)
        if cached is None:
            text = ""
            tfile = text_file_for(pdf["name"], files.get("TEXT", []))
            if tfile:
                tkey = f"text:{tfile['_uuid']}:{tfile['_md5']}"
                text = self.cache.get(tkey)
                if text is None:
                    text = await self._download_text(tfile["download_url"])
                    self.cache.set(tkey, text, TTL_FILE_TEXT)
            if "ARRANGEMENT OF SECTIONS" not in text:
                path = await self._download(pdf["download_url"], MAX_PDF_MB * 1_000_000, ".pdf")
                try:
                    text = await asyncio.to_thread(_pdf_head_text, path, 40)
                finally:
                    os.unlink(path)
            cached = parse_chapters(text)
            self.cache.set(key, cached, TTL_FILE_TEXT)
        known = set(section_numbers)
        chapters = [dict(c) for c in cached if c["first_section"] in known]
        return chapters if len(chapters) >= 2 else []


# ------------------------------------------------------------------ PDF work (threads)

def _pdf_head_text(path: str, max_pages: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(path)
    out = []
    for i, page in enumerate(reader.pages):
        if i >= max_pages:
            break
        out.append(page.extract_text() or "")
    return "\n".join(out)


# PDFium is not thread-safe: render one page at a time, then run Tesseract in parallel.
_PDFIUM_LOCK = threading.Lock()


def _ocr_page(path: str, index: int) -> str:
    import pypdfium2 as pdfium

    with _PDFIUM_LOCK:
        doc = pdfium.PdfDocument(path)
        try:
            bitmap = doc[index].render(scale=300 / 72, grayscale=True)
            w, h, stride = bitmap.width, bitmap.height, bitmap.stride
            buf = bytes(bitmap.buffer)
            bitmap.close()
        finally:
            doc.close()
    rows = buf if stride == w else b"".join(buf[y * stride: y * stride + w] for y in range(h))
    image = f"P5 {w} {h} 255\n".encode() + rows
    # One thread per Tesseract process: several run side by side, and Tesseract's own
    # threading on top of that swamps the CPU.
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    try:
        with _OCR_SLOTS:
            proc = subprocess.run(["tesseract", "stdin", "stdout", "-l", "eng", "--dpi", "300"],
                                  input=image, capture_output=True, timeout=120, env=env)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("OCR failed on page %d: %s", index + 1, e)
        return None
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _flat_pages(path: str) -> list[str]:
    """Each page's text as one line (fast: PDFium rather than pypdf)."""
    import pypdfium2 as pdfium

    out = []
    with _PDFIUM_LOCK:
        doc = pdfium.PdfDocument(path)
        try:
            for i in range(len(doc)):
                page = doc[i]
                textpage = page.get_textpage()
                try:
                    out.append(flat_text(textpage.get_text_range()))
                finally:
                    textpage.close()
                    page.close()
        finally:
            doc.close()
    return out


def _layer_text(path: str) -> list[str]:
    """Text of each page from the PDF's text layer."""
    from pypdf import PdfReader

    pages = []
    for page in PdfReader(path).pages:
        try:
            pages.append((page.extract_text() or "").strip())
        except Exception:  # a malformed page should not sink the whole document
            pages.append("")
    return pages


def _page_problem(text: str) -> str | None:
    """'scanned' (no usable text layer), 'garbled' (a poor OCR layer) or None."""
    if len(re.sub(r"\s", "", text)) < MIN_PAGE_CHARS:
        return "scanned"
    quality = text_quality(text, min_words=25)
    if quality is not None and quality < SUSPECT_QUALITY:
        return "garbled"
    return None


def _extract_pdf(path: str, ocr: bool, max_ocr_pages: int, budget: float | None = None,
                 page_cache: PageCache | None = None) -> dict[str, Any]:
    pages = _layer_text(path)
    problems = {i: p for i, t in enumerate(pages) if (p := _page_problem(t))}
    to_ocr = list(problems) if ocr else []
    results: dict[int, str | None] = {}
    if page_cache:
        for i in to_ocr:
            hit = page_cache.get(i)
            if hit is not None:
                results[i] = hit
    uncached = [i for i in to_ocr if i not in results]
    todo, later = uncached[:max_ocr_pages], uncached[max_ocr_pages:]
    if todo:
        def task(i: int) -> str | None:
            text = _ocr_page(path, i)
            if text is not None and page_cache:
                page_cache.set(i, text)
            return text

        deadline = None if budget is None else time.monotonic() + budget
        pool = ThreadPoolExecutor(max_workers=OCR_WORKERS)
        futures = {pool.submit(task, i): i for i in todo}
        try:
            for f in as_completed(futures, timeout=None if deadline is None else max(0.0, deadline - time.monotonic())):
                results[futures[f]] = f.result()
        except TimeoutError:
            log.info("OCR time budget of %.0fs reached with %d page(s) left", budget,
                     sum(i not in results for i in todo))
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        for f, i in futures.items():  # pages that finished while the pool shut down
            if i not in results and f.done() and not f.cancelled():
                results[i] = f.result()
    used, unreadable = [], []
    for i, text in results.items():
        text = text or ""
        if not looks_english(text):  # English OCR of a page in another language: junk
            if problems[i] == "scanned":
                unreadable.append(i)
            continue
        if problems[i] == "scanned":
            better = len(text) > len(pages[i])
        else:  # keep OCR only if it clearly beats the garbled layer
            better = ocr_is_better(pages[i], text)
        if better:
            pages[i] = text
            used.append(i)
    poor = [i for i, t in enumerate(pages)
            if (q := text_quality(t, min_words=25)) is not None and q < POOR_QUALITY]
    text = "\n\n".join(f"[Page {i + 1}]\n{t}" for i, t in enumerate(pages) if t)
    return {
        "text": text.strip(),
        "ocr_pages": sorted(i + 1 for i in used),
        "skipped_ocr_pages": [i + 1 for i, p in problems.items() if p == "scanned" and not ocr],
        "unfinished_pages": sorted(i + 1 for i in todo + later if i not in results),
        "poor_pages": [i + 1 for i in poor],
        "unreadable_pages": sorted(i + 1 for i in unreadable),
    }
