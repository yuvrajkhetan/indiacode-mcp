"""Cost safeguard for Google Cloud Run: switch billing off once the project starts to cost money.

A Cloud Billing budget publishes its status to a Pub/Sub topic several times a day. A push
subscription delivers each message to this server at a secret path. When the month's cost
reaches BILLING_KILL_AT (in the billing account's currency), the server unlinks the project
from its billing account, which stops the service and every other paid resource in the project.
This follows Google's "disable billing with notifications" pattern without a separate function.

The server's own service account needs the Project Billing Manager role on the project.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)

METADATA = "http://metadata.google.internal/computeMetadata/v1"
BILLING_API = "https://cloudbilling.googleapis.com/v1"


def parse_budget_message(body: dict[str, Any]) -> dict[str, Any] | None:
    """The budget notification inside a Pub/Sub push request, or None if it isn't one."""
    try:
        data = base64.b64decode(body["message"]["data"])
        msg = json.loads(data)
        float(msg["costAmount"])
    except (KeyError, TypeError, ValueError):
        return None
    return msg


async def _metadata(http: httpx.AsyncClient, path: str) -> str:
    r = await http.get(f"{METADATA}/{path}", headers={"Metadata-Flavor": "Google"})
    r.raise_for_status()
    return r.text


async def disable_billing(http: httpx.AsyncClient) -> str:
    """Unlink this project from its billing account. Returns what happened."""
    project = await _metadata(http, "project/project-id")
    token = json.loads(await _metadata(http, "instance/service-accounts/default/token"))["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{BILLING_API}/projects/{project}/billingInfo"
    info = (await http.get(url, headers=headers)).raise_for_status().json()
    if not info.get("billingEnabled"):
        return f"billing already disabled for {project}"
    (await http.put(url, headers=headers, json={"billingAccountName": ""})).raise_for_status()
    return f"billing disabled for {project}"


async def handle_budget_alert(body: dict[str, Any], kill_at: float, http: httpx.AsyncClient) -> dict[str, Any]:
    msg = parse_budget_message(body)
    if msg is None:
        return {"action": "ignored", "reason": "not a budget notification"}
    cost = float(msg["costAmount"])
    currency = msg.get("currencyCode", "")
    if cost < kill_at:
        return {"action": "none", "cost": cost, "kill_at": kill_at, "currency": currency}
    log.warning("Cost %.2f %s reached the limit of %.2f; disabling billing.", cost, currency, kill_at)
    result = await disable_billing(http)
    log.warning(result)
    return {"action": "billing_disabled", "cost": cost, "kill_at": kill_at, "currency": currency, "result": result}


def install(mcp, path: str, kill_at: float) -> None:
    """Add the budget-alert endpoint to the MCP server's HTTP app."""
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    async def endpoint(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"action": "ignored", "reason": "body is not JSON"})
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                result = await handle_budget_alert(body, kill_at, http)
        except Exception as e:  # a non-2xx reply makes Pub/Sub deliver the message again
            log.exception("Could not disable billing")
            return JSONResponse({"action": "error", "error": str(e)}, status_code=500)
        return JSONResponse(result)

    mcp.custom_route(path, methods=["POST"], include_in_schema=False)(endpoint)
