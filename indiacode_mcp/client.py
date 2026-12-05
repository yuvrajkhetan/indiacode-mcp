"""Thin async client for the India Code (DSpace 7) public REST API.

India Code (https://indiacode.gov.in) is the Government of India's official
repository of Central and State legislation. Its web UI is a DSpace 7 Angular
app backed by a public, unauthenticated REST API at /server/api. Everything is
linked through an ``act_id`` (for example ``AC_CEN_3_20_00035_187209_1523268996428``):
the Act itself, each of its sections, and its rules, regulations, notifications,
orders and so on all carry that id.
"""

from __future__ import annotations

import asyncio
import html
import io
import re
import time
from collections import OrderedDict
from typing import Any

import httpx

SITE = "https://indiacode.gov.in"
API = f"{SITE}/server/api"
USER_AGENT = "indiacode-mcp/0.1 (+https://modelcontextprotocol.io)"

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

# Jurisdictions exactly as India Code names them (the filter is case-sensitive).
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

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
HANDLE_RE = re.compile(r"(\d{5,}/\d+)")
ACT_ID_RE = re.compile(r"^AC_[A-Z0-9_]+$", re.I)
_LUCENE_SPECIAL = re.compile(r'([+\-!(){}\[\]^"~*?:\\/]|&&|\|\|)')


class IndiaCodeError(Exception):
    """An anticipated failure with a message fit to show the model."""


def normalize_jurisdiction(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    v = value.strip()
    low = v.lower()
    if low in _JURISDICTION_ALIASES:
        return _JURISDICTION_ALIASES[low]
    for j in JURISDICTIONS:
        if j.lower() == low:
            return j
    matches = [j for j in JURISDICTIONS if low in j.lower()]
    if len(matches) == 1:
        return matches[0]
    raise IndiaCodeError(
        f"Unknown jurisdiction {value!r}. Use one of: " + ", ".join(JURISDICTIONS)
    )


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


def natural_key(section_number: str | None) -> tuple:
    s = (section_number or "").strip()
    m = re.match(r"^(\d+)(.*)$", s)
    if m:
        return (0, int(m.group(1)), m.group(2).strip(" .-").upper())
    return (1, 0, s.upper())


def normalize_section_number(value: str) -> list[str]:
    """Candidate spellings for a section number such as '10A', '10-A' or 's. 10 A'."""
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


class _TTLCache:
    def __init__(self, max_items: int = 512, ttl: float = 3600.0) -> None:
        self.max_items, self.ttl = max_items, ttl
        self._d: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any:
        hit = self._d.get(key)
        if hit is None:
            return None
        ts, val = hit
        if time.monotonic() - ts > self.ttl:
            self._d.pop(key, None)
            return None
        self._d.move_to_end(key)
        return val

    def set(self, key: str, val: Any) -> None:
        self._d[key] = (time.monotonic(), val)
        self._d.move_to_end(key)
        while len(self._d) > self.max_items:
            self._d.popitem(last=False)


class IndiaCodeClient:
    def __init__(self, timeout: float = 45.0, max_concurrency: int = 4) -> None:
        self._http = httpx.AsyncClient(
            base_url=API,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        self._sem = asyncio.Semaphore(max_concurrency)
        self._cache = _TTLCache()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---------------------------------------------------------------- HTTP
    async def _get(self, path: str, params: list[tuple[str, str]] | None = None) -> Any:
        key = path + "?" + "&".join(f"{k}={v}" for k, v in (params or []))
        cached = self._cache.get(key)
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
            self._cache.set(key, data)
            return data
        raise IndiaCodeError(f"India Code is not responding right now ({last_exc}). Try again shortly.")

    async def _get_bytes(self, url: str, max_bytes: int) -> bytes:
        async with self._sem:
            async with self._http.stream("GET", url, headers={"Accept": "*/*"}) as r:
                if r.status_code >= 400:
                    raise IndiaCodeError(f"Could not download file (HTTP {r.status_code})")
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise IndiaCodeError(f"File is larger than {max_bytes // 1_000_000} MB; open it from the link instead.")
                return bytes(buf)

    # -------------------------------------------------------------- search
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

    # --------------------------------------------------------------- items
    async def item(self, uuid: str, embed_files: bool = True) -> dict[str, Any]:
        params = [("embed", "bundles/bitstreams")] if embed_files else None
        return await self._get(f"/core/items/{uuid}", params)

    async def item_by_handle(self, handle: str) -> dict[str, Any]:
        found = await self._get("/pid/find", [("id", handle)])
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

    async def all_children(self, act_id: str, collection: str, cap: int = 2000) -> list[dict[str, Any]]:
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

    # --------------------------------------------------------------- files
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
                })
        return out

    async def document_text(self, item: dict[str, Any]) -> tuple[str, str]:
        """Full text of an item's attached document. Returns (text, source)."""
        files = self.files(item)
        texts = files.get("TEXT", [])
        pdfs = [f for f in files.get("ORIGINAL", []) if (f["name"] or "").lower().endswith(".pdf")]
        # India Code's own extracted text (DSpace TEXT bundle) is quick to fetch but is
        # cut off at 100,000 characters per file, so long documents fall back to the PDF.
        if texts:
            t = texts[0]
            raw = await self._get_bytes(t["download_url"], 15_000_000)
            text = raw.decode("utf-8", errors="replace").strip()
            truncated = len(text) >= _DSPACE_TEXT_CAP
            if not truncated or not pdfs:
                note = " (cut off at India Code's 100,000-character limit)" if truncated else ""
                return text, f"text extracted by India Code from {t['name'].removesuffix('.txt')}{note}"
        if pdfs:
            pdf = pdfs[0]
            raw = await self._get_bytes(pdf["download_url"], 40_000_000)
            text = await asyncio.to_thread(_pdf_text, raw)
            if not text:
                return "", f"{pdf['name']} has no extractable text (probably a scan)"
            return text, f"text extracted from {pdf['name']}"
        return "", "no attached document"


_DSPACE_TEXT_CAP = 99_990


def _pdf_text(raw: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw))
    return "\n\n".join((p.extract_text() or "") for p in reader.pages).strip()
