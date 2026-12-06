"""The Cloud Run cost kill switch (billing_guard.py) and the HTTP-mode settings."""

import base64
import json
import subprocess
import sys

import httpx
import pytest

from indiacode_mcp import billing_guard

pytestmark = pytest.mark.anyio


def push_body(cost, currency="INR", budget=1):
    data = {"budgetDisplayName": "India Code", "costAmount": cost, "budgetAmount": budget,
            "currencyCode": currency, "costIntervalStart": "2026-12-01T08:00:00Z"}
    return {"message": {"data": base64.b64encode(json.dumps(data).encode()).decode(), "messageId": "1"},
            "subscription": "projects/p/subscriptions/s"}


def fake_google(billing_enabled=True):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        url = str(request.url)
        if url.endswith("/project/project-id"):
            assert request.headers["Metadata-Flavor"] == "Google"
            return httpx.Response(200, text="india-code-mcp")
        if url.endswith("/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if url == "https://cloudbilling.googleapis.com/v1/projects/india-code-mcp/billingInfo":
            assert request.headers["Authorization"] == "Bearer tok"
            if request.method == "GET":
                return httpx.Response(200, json={"billingEnabled": billing_enabled,
                                                 "billingAccountName": "billingAccounts/X"})
            return httpx.Response(200, json={"billingEnabled": False})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


async def test_below_limit_does_nothing():
    http, calls = fake_google()
    r = await billing_guard.handle_budget_alert(push_body(0.0), kill_at=1, http=http)
    assert r["action"] == "none" and calls == []


async def test_at_limit_disables_billing():
    http, calls = fake_google()
    r = await billing_guard.handle_budget_alert(push_body(1.25), kill_at=1, http=http)
    assert r["action"] == "billing_disabled" and "india-code-mcp" in r["result"]
    method, url, content = calls[-1]
    assert method == "PUT" and json.loads(content) == {"billingAccountName": ""}


async def test_already_disabled_is_left_alone():
    http, calls = fake_google(billing_enabled=False)
    r = await billing_guard.handle_budget_alert(push_body(5), kill_at=1, http=http)
    assert "already disabled" in r["result"]
    assert all(m != "PUT" for m, _, _ in calls)


async def test_junk_is_ignored():
    http, calls = fake_google()
    for body in ({}, {"message": {"data": "not base64!"}}, {"message": {"data": base64.b64encode(b"{}").decode()}}):
        r = await billing_guard.handle_budget_alert(body, kill_at=1, http=http)
        assert r["action"] == "ignored"
    assert calls == []


def test_bad_mcp_path_is_refused():
    p = subprocess.run([sys.executable, "-m", "indiacode_mcp.server", "--transport", "http"],
                       env={"MCP_PATH": "no-slash", "PATH": ""}, capture_output=True, text=True, timeout=30)
    assert p.returncode != 0 and "MCP_PATH" in p.stderr


def test_ocr_workers_setting():
    out = subprocess.run([sys.executable, "-c", "from indiacode_mcp import client; print(client.OCR_WORKERS)"],
                         env={"INDIACODE_OCR_WORKERS": "1", "PATH": ""}, capture_output=True, text=True, timeout=30)
    assert out.stdout.strip() == "1"
