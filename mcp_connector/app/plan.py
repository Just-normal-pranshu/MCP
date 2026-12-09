"""UniReport licence check: only users with the UniReport Standard edition may use the connector.

The licence API (default https://api.zorder.in/api/app/zScanner/v2/licenseInfo) is called with the user's ERP
token. If "UniReport Standard" appears anywhere in its answer the user is allowed; any other edition, an empty
answer or Success=false means no access.

Checked at sign-in (no Standard -> no connection) and again before tool calls (a licence can lapse while a
Claude token is still valid). Results are cached per user for a short time. Fail-closed: if the licence API
can't be reached, access is refused with a "try again" message.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

log = logging.getLogger("erp_mcp.plan")

UPGRADE_MSG = "You don't have access to the UniReport Standard edition."
UNAVAILABLE_MSG = "Could not verify your UniReport licence right now. Please try again in a few minutes."

# Free-text keys that are not licence data (an error message may mention the edition it did not find).
_IGNORED_KEYS = {"message", "msg", "error", "errors", "errormessage", "description", "remarks", "note"}


class PlanUnavailable(Exception):
    """The licence API could not be reached or answered with something unreadable."""


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _get(d: dict, name: str):
    return next((v for k, v in d.items() if k.lower() == name), None)


def _strings(value: Any) -> list[str]:
    """Every string value in the answer, at any depth, except free-text message fields."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() if k.lower() not in _IGNORED_KEYS for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def has_required_plan(body: Any, required: str) -> bool:
    """True when the licence answer names the required edition, e.g. 'UniReport Standard'."""
    if isinstance(body, dict) and _get(body, "success") is False:
        return False
    req = _norm(required)
    return bool(req) and any(req in _norm(s) for s in _strings(body))


class PlanChecker:
    def __init__(self, url: str, required: str, cache_seconds: int, api_key: str = "", method: str = "GET",
                 timeout: float = 15):
        self.url, self.required, self.api_key = url, required, api_key
        self.method = method.upper()
        self.ttl_ok = cache_seconds
        self.ttl_denied = min(60, cache_seconds)  # re-check soon so a fresh purchase works quickly
        self._client = httpx.AsyncClient(timeout=timeout)
        self._cache: dict[str, tuple[bool, float]] = {}  # user_id -> (allowed, expires_at)

    async def is_allowed(self, user_id: str, erp_token: str) -> bool:
        """True if the user has the required edition. Raises PlanUnavailable when it cannot be checked."""
        key = user_id.strip().lower()
        hit = self._cache.get(key)
        if hit and hit[1] > time.time():
            return hit[0]

        headers = {"Z-Auth-Token": erp_token}
        if self.api_key:
            headers["X-Internal-Key"] = self.api_key
        try:
            if self.method == "POST":
                resp = await self._client.post(self.url, json={"UserId": user_id}, headers=headers)
            else:
                resp = await self._client.get(self.url, params={"UserId": user_id}, headers=headers)
        except httpx.HTTPError as e:
            log.error("Licence API unreachable: %s", e.__class__.__name__)
            raise PlanUnavailable() from e
        if resp.status_code >= 500:
            log.error("Licence API error HTTP %s", resp.status_code)
            raise PlanUnavailable()

        try:
            body = resp.json() if resp.content else None
        except ValueError:
            body = resp.text  # plain-text answer: still searched for the edition name
        allowed = resp.status_code < 400 and has_required_plan(body, self.required)
        self._cache[key] = (allowed, time.time() + (self.ttl_ok if allowed else self.ttl_denied))
        if len(self._cache) > 10000:  # bound memory
            self._cache = dict(list(self._cache.items())[-5000:])
        log.info("Licence check: %s (HTTP %s)", "allowed" if allowed else "no UniReport Standard", resp.status_code)
        return allowed

    async def aclose(self) -> None:
        await self._client.aclose()
