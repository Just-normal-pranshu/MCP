"""UniReports licence check: only companies with a valid UniReports Standard licence can use the connector.

The licence is per company (ERP instance). The licenseInfo API is called as:

    POST https://api.zorder.in/api/app/zScanner/v2/licenseInfo
    Z-Auth-Token: <ERP token>      Instance_Id: <company instance>
    {"baseProductId": "U01"}

and answers {"Success": true, "Data": [{"BaseProductId": "U01", "ProductName": "UniReports Standard",
"IsValidLicense": true, ...}]}. A company is allowed when some row has the UniReports base product, a product
name containing "Standard" and IsValidLicense true. Anything else (other edition, empty Data, Success=false,
expired licence) means no access.

Checked at sign-in (only licensed companies can be chosen; none -> no connection) and before tool calls (a
licence can lapse while a Claude token is still valid). Results are cached per company for a short time.
Fail-closed: if the API can't be reached, access is refused with a "try again" message.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import httpx

log = logging.getLogger("erp_mcp.plan")

UPGRADE_MSG = "You don't have access to the UniReport Standard edition."
UNAVAILABLE_MSG = "Could not verify your UniReport licence right now. Please try again in a few minutes."


class PlanUnavailable(Exception):
    """The licence API could not be reached or answered with something unreadable."""


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _get(d: dict, name: str):
    return next((v for k, v in d.items() if k.lower() == name.lower()), None)


def has_required_plan(body: Any, base_product_id: str, edition: str) -> bool:
    """True when the licenseInfo answer holds a valid licence for the base product and edition."""
    if not isinstance(body, dict) or _get(body, "Success") is not True:
        return False
    rows = _get(body, "Data")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return False
    want = _norm(edition)
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _norm(_get(row, "BaseProductId")) != _norm(base_product_id):
            continue
        if _get(row, "IsValidLicense") is not True:
            continue
        if want in _norm(_get(row, "ProductName")) or want in _norm(_get(row, "ProductDescription")):
            return True
    return False


class PlanChecker:
    def __init__(self, url: str, base_product_id: str, edition: str, cache_seconds: int, api_key: str = "",
                 timeout: float = 15):
        self.url, self.base, self.edition, self.api_key = url, base_product_id, edition, api_key
        self.ttl_ok = cache_seconds
        self.ttl_denied = min(60, cache_seconds)  # re-check soon so a fresh purchase works quickly
        self._client = httpx.AsyncClient(timeout=timeout)
        self._cache: dict[str, tuple[bool, float]] = {}  # instance_id -> (allowed, expires_at)

    async def is_allowed(self, erp_token: str, instance_id: str) -> bool:
        """True if the company has the required licence. Raises PlanUnavailable when it cannot be checked."""
        hit = self._cache.get(instance_id)
        if hit and hit[1] > time.time():
            return hit[0]

        headers = {"Z-Auth-Token": erp_token, "Instance_Id": instance_id, "Content-Type": "application/json"}
        if self.api_key:
            headers["X-Internal-Key"] = self.api_key
        try:
            resp = await self._client.post(self.url, json={"baseProductId": self.base}, headers=headers)
        except httpx.HTTPError as e:
            log.error("Licence API unreachable: %s", e.__class__.__name__)
            raise PlanUnavailable() from e
        if resp.status_code >= 500:
            log.error("Licence API error HTTP %s", resp.status_code)
            raise PlanUnavailable()
        try:
            body = resp.json() if resp.content else None
        except ValueError:
            log.error("Licence API returned non-JSON (HTTP %s)", resp.status_code)
            raise PlanUnavailable()

        allowed = resp.status_code < 400 and has_required_plan(body, self.base, self.edition)
        self._cache[instance_id] = (allowed, time.time() + (self.ttl_ok if allowed else self.ttl_denied))
        if len(self._cache) > 10000:  # bound memory
            self._cache = dict(list(self._cache.items())[-5000:])
        log.info("Licence check: %s (HTTP %s)", "allowed" if allowed else "no UniReports Standard", resp.status_code)
        return allowed

    async def licensed(self, erp_token: str, instances: list[dict]) -> tuple[list[dict], bool]:
        """The instances that have the licence, and whether any check could not be completed."""
        results = await asyncio.gather(*(self.is_allowed(erp_token, i["id"]) for i in instances),
                                       return_exceptions=True)
        ok = [i for i, r in zip(instances, results) if r is True]
        failed = any(isinstance(r, Exception) for r in results)
        return ok, failed

    async def aclose(self) -> None:
        await self._client.aclose()
