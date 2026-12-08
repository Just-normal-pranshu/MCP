"""UniReport plan check: only users on the UniReport Standard plan may use the connector.

Checked at sign-in (no Standard plan -> no connection) and again before tool calls (plans can lapse while a
Claude token is still valid). Results are cached per user for a short time so tools don't hit the plan API on
every call. Fail-closed: if the plan API can't be reached, access is refused with a "try again" message.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx

log = logging.getLogger("erp_mcp.plan")

UPGRADE_MSG = "Purchase UniReport Standard to use this service."
UNAVAILABLE_MSG = "Could not verify your UniReport plan right now. Please try again in a few minutes."

# Keys in the plan API's JSON that may hold the plan name (case-insensitive, searched anywhere in the body).
_PLAN_KEYS = {"plan", "planname", "plan_name", "plantype", "plan_type", "subscriptionplan", "subscription",
              "package", "packagename", "edition"}


class PlanUnavailable(Exception):
    """The plan API could not be reached or answered with something unreadable."""


def _find_plans(value: Any) -> list[str]:
    """Collect every plan-name string found under a plan-like key, at any depth."""
    found: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            if k.lower() in _PLAN_KEYS and isinstance(v, str):
                found.append(v)
            elif k.lower() in _PLAN_KEYS and isinstance(v, list):
                found += [x for x in v if isinstance(x, str)]
            else:
                found += _find_plans(v)
    elif isinstance(value, list):
        for v in value:
            found += _find_plans(v)
    return found


def has_required_plan(body: Any, required: str) -> bool:
    """True when the API response names the required plan (e.g. 'Standard', 'UniReport Standard')."""
    req = required.strip().lower()
    return any(req in p.strip().lower() for p in _find_plans(body))


class PlanChecker:
    def __init__(self, url: str, required: str, cache_seconds: int, api_key: str = "", timeout: float = 15):
        self.url, self.required, self.api_key = url, required, api_key
        self.ttl_ok = cache_seconds
        self.ttl_denied = min(60, cache_seconds)  # re-check soon so a fresh purchase works quickly
        self._client = httpx.AsyncClient(timeout=timeout)
        self._cache: dict[str, tuple[bool, float]] = {}  # user_id -> (allowed, expires_at)

    async def is_allowed(self, user_id: str, erp_token: str) -> bool:
        """True if the user has the required plan. Raises PlanUnavailable when it cannot be checked."""
        key = user_id.strip().lower()
        hit = self._cache.get(key)
        if hit and hit[1] > time.time():
            return hit[0]

        headers = {"Z-Auth-Token": erp_token}
        if self.api_key:
            headers["X-Internal-Key"] = self.api_key
        try:
            resp = await self._client.get(self.url, params={"UserId": user_id}, headers=headers)
            body = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            log.error("Plan API unreachable or non-JSON: %s", e.__class__.__name__)
            raise PlanUnavailable() from e
        if resp.status_code >= 500:
            log.error("Plan API error HTTP %s", resp.status_code)
            raise PlanUnavailable()

        allowed = resp.status_code < 400 and has_required_plan(body, self.required)
        self._cache[key] = (allowed, time.time() + (self.ttl_ok if allowed else self.ttl_denied))
        if len(self._cache) > 10000:  # bound memory
            self._cache = dict(list(self._cache.items())[-5000:])
        log.info("Plan check: %s", "allowed" if allowed else "no required plan")
        return allowed

    async def aclose(self) -> None:
        await self._client.aclose()
