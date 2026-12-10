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

When the licence's ValidUpto is 7 days away or less, tools add a renewal reminder to their results.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

log = logging.getLogger("erp_mcp.plan")

UPGRADE_MSG = "You don't have access to the UniReport Standard edition."
UNAVAILABLE_MSG = "Could not verify your UniReport licence right now. Please try again in a few minutes."
REMIND_DAYS = 7
IST = timezone(timedelta(hours=5, minutes=30))


class PlanUnavailable(Exception):
    """The licence API could not be reached or answered with something unreadable."""


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _get(d: dict, name: str):
    return next((v for k, v in d.items() if k.lower() == name.lower()), None)


def _date(value: Any) -> date | None:
    try:
        return datetime.fromisoformat(str(value)[:19]).date()
    except (TypeError, ValueError):
        return None


def matching_rows(body: Any, base_product_id: str, edition: str) -> list[dict]:
    """The licenseInfo rows that are a valid licence for the base product and edition."""
    if not isinstance(body, dict) or _get(body, "Success") is not True:
        return []
    rows = _get(body, "Data")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return []
    want = _norm(edition)
    found = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _norm(_get(row, "BaseProductId")) != _norm(base_product_id):
            continue
        if _get(row, "IsValidLicense") is not True:
            continue
        if want in _norm(_get(row, "ProductName")) or want in _norm(_get(row, "ProductDescription")):
            found.append(row)
    return found


def has_required_plan(body: Any, base_product_id: str, edition: str) -> bool:
    """True when the licenseInfo answer holds a valid licence for the base product and edition."""
    return bool(matching_rows(body, base_product_id, edition))


def valid_upto(rows: list[dict]) -> date | None:
    """Latest ValidUpto among the matching licences (a renewal may already be on file)."""
    dates = [d for d in (_date(_get(r, "ValidUpto")) for r in rows) if d]
    return max(dates) if dates else None


def expiry_notice(company: str, ends: date | None, today: date | None = None) -> str | None:
    """Renewal reminder when the licence ends within REMIND_DAYS, else None."""
    if ends is None:
        return None
    days = (ends - (today or datetime.now(IST).date())).days
    if days < 0 or days > REMIND_DAYS:
        return None
    when = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
    return (f"Your UniReport Standard subscription for {company} is ending {when} "
            f"(valid up to {ends.strftime('%d %b %Y')}). Please renew to keep using this service.")


class PlanChecker:
    def __init__(self, url: str, base_product_id: str, edition: str, cache_seconds: int, api_key: str = "",
                 timeout: float = 15):
        self.url, self.base, self.edition, self.api_key = url, base_product_id, edition, api_key
        self.ttl_ok = cache_seconds
        self.ttl_denied = min(60, cache_seconds)  # re-check soon so a fresh purchase works quickly
        self._client = httpx.AsyncClient(timeout=timeout)
        self._cache: dict[str, tuple[bool, float]] = {}  # instance_id -> (allowed, expires_at)
        self._ends: dict[str, date | None] = {}  # instance_id -> licence ValidUpto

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

        rows = matching_rows(body, self.base, self.edition) if resp.status_code < 400 else []
        allowed = bool(rows)
        self._ends[instance_id] = valid_upto(rows)
        self._cache[instance_id] = (allowed, time.time() + (self.ttl_ok if allowed else self.ttl_denied))
        if len(self._cache) > 10000:  # bound memory
            self._cache = dict(list(self._cache.items())[-5000:])
            self._ends = {k: v for k, v in self._ends.items() if k in self._cache}
        log.info("Licence check: %s (HTTP %s)", "allowed" if allowed else "no UniReports Standard", resp.status_code)
        return allowed

    def notice(self, instance_id: str, company: str) -> str | None:
        """Renewal reminder for a company checked by is_allowed, if its licence ends within a week."""
        return expiry_notice(company, self._ends.get(instance_id))

    async def licensed(self, erp_token: str, instances: list[dict]) -> tuple[list[dict], bool]:
        """The instances that have the licence, and whether any check could not be completed."""
        results = await asyncio.gather(*(self.is_allowed(erp_token, i["id"]) for i in instances),
                                       return_exceptions=True)
        ok = [i for i, r in zip(instances, results) if r is True]
        failed = any(isinstance(r, Exception) for r in results)
        return ok, failed

    async def aclose(self) -> None:
        await self._client.aclose()
