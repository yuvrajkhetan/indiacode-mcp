"""Test fixtures.

Tool tests (test_tools.py) run against recorded India Code responses stored in
tests/fixtures/responses.json.gz, so they need no network. To refresh the recording
from the live site:

    INDIACODE_RECORD=1 uv run pytest tests/test_tools.py
"""

from __future__ import annotations

import base64
import gzip
import json
import os
from pathlib import Path

import httpx
import pytest

from indiacode_mcp.cache import Cache
from indiacode_mcp.client import IndiaCodeClient
from indiacode_mcp import server

FIXTURE = Path(__file__).parent / "fixtures" / "responses.json.gz"
RECORDING = os.environ.get("INDIACODE_RECORD") == "1"
_recorded: dict[str, dict] = {}


def _key(request: httpx.Request) -> str:
    return f"{request.method} {request.url}"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _replay_transport() -> httpx.MockTransport:
    if not FIXTURE.exists():
        pytest.skip("No recorded responses; run INDIACODE_RECORD=1 pytest tests/test_tools.py")
    store = json.loads(gzip.decompress(FIXTURE.read_bytes()))

    def handler(request: httpx.Request) -> httpx.Response:
        hit = store.get(_key(request))
        if hit is None:
            raise AssertionError(f"No recorded response for {_key(request)}; re-record the fixtures.")
        headers = {"content-type": hit["type"]}
        if hit.get("location"):
            headers["location"] = hit["location"]
        return httpx.Response(hit["status"], headers=headers, content=base64.b64decode(hit["body"]))

    return httpx.MockTransport(handler)


@pytest.fixture
def india_code(monkeypatch):
    """Install an IndiaCodeClient in the server: replaying, or recording from the live site."""
    monkeypatch.setenv("INDIACODE_OCR", "off")
    if RECORDING:
        c = IndiaCodeClient(cache=Cache(directory="off"))

        async def record(response: httpx.Response) -> None:
            body = await response.aread()
            _recorded[_key(response.request)] = {
                "status": response.status_code,
                "type": response.headers.get("content-type", ""),
                "location": response.headers.get("location"),
                "body": base64.b64encode(body).decode(),
            }

        c._http.event_hooks["response"].append(record)
    else:
        c = IndiaCodeClient(transport=_replay_transport(), cache=Cache(directory="off"))
    server.set_client(c)
    yield c
    server.set_client(None)


def pytest_sessionfinish(session, exitstatus):
    if RECORDING and _recorded:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        existing = json.loads(gzip.decompress(FIXTURE.read_bytes())) if FIXTURE.exists() else {}
        existing.update(_recorded)
        FIXTURE.write_bytes(gzip.compress(json.dumps(existing, sort_keys=True).encode(), 9))
