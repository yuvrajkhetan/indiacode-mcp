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
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from .cache import Cache
from .parsing import order_pdfs, parse_chapters, text_file_for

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
# India Code's own text extraction sometimes stops at 100,000 characters; text of almost
# exactly that length is treated as cut off.
DSPACE_TEXT_CAP = range(99_900, 100_001)
SHORT_TEXT = 2_000           # extracted text this short may mean a scanned PDF
MIN_PAGE_CHARS = 40          # a page with less text than this is treated as scanned

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
HANDLE_RE = re.compile(r"(\d{5,}/\d+)")
ACT_ID_RE = re.compile(r"^AC_[A-Z0-9_\-]+$", re.I)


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
                return {"text": text, "source": f"text extracted by India Code from {pdf['name']}", "ocr_pages": []}
        return await self.pdf_text(pdf)

    async def pdf_text(self, pdf: dict[str, Any]) -> dict[str, Any]:
        key = f"pdf:{pdf['_uuid']}:{pdf['_md5']}:ocr={int(ocr_available())}:{OCR_MAX_PAGES}"
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        path = await self._download(pdf["download_url"], MAX_PDF_MB * 1_000_000, ".pdf")
        try:
            result = await asyncio.to_thread(_extract_pdf, path, ocr_available(), OCR_MAX_PAGES)
        finally:
            os.unlink(path)
        parts = [f"text read from {pdf['name']}"]
        if result["ocr_pages"]:
            parts.append(f"OCR on {len(result['ocr_pages'])} scanned page(s): machine-read, so check names and figures against the PDF")
        if result["skipped_ocr_pages"]:
            if ocr_available():
                parts.append(f"{len(result['skipped_ocr_pages'])} more scanned page(s) not read (OCR limit of {OCR_MAX_PAGES} pages)")
            else:
                parts.append(f"{len(result['skipped_ocr_pages'])} scanned page(s) not read (OCR is not installed)")
        out = {"text": result["text"], "source": "; ".join(parts), "ocr_pages": result["ocr_pages"]}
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
        return ""
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _extract_pdf(path: str, ocr: bool, max_ocr_pages: int) -> dict[str, Any]:
    from pypdf import PdfReader

    reader = PdfReader(path)
    pages = []
    for page in reader.pages:
        try:
            pages.append((page.extract_text() or "").strip())
        except Exception:  # a malformed page should not sink the whole document
            pages.append("")
    scanned = [i for i, t in enumerate(pages) if len(re.sub(r"\s", "", t)) < MIN_PAGE_CHARS]
    to_ocr = scanned[:max_ocr_pages] if ocr else []
    if to_ocr:
        with ThreadPoolExecutor(max_workers=OCR_WORKERS) as pool:
            results = list(pool.map(lambda i: _ocr_page(path, i), to_ocr))
        for i, text in zip(to_ocr, results):
            if len(text) > len(pages[i]):
                pages[i] = text
    text = "\n\n".join(f"[Page {i + 1}]\n{t}" for i, t in enumerate(pages) if t)
    return {
        "text": text.strip(),
        "ocr_pages": [i + 1 for i in to_ocr],
        "skipped_ocr_pages": [i + 1 for i in scanned if i not in set(to_ocr)],
    }
