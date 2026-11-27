"""
Google Search Console — remote MCP server for use as a Claude custom connector.

Auth to Google: a service account that you add as a user on your Search Console
properties. Auth to this server: a long random secret embedded in the URL path
(Claude connects to https://<host>/<MCP_SECRET>/mcp).

Env vars
  GSC_SERVICE_ACCOUNT_JSON   the service-account key JSON (raw JSON or base64), or
  GSC_SERVICE_ACCOUNT_FILE   path to the key file
  MCP_SECRET                 required; long random string (e.g. `openssl rand -hex 24`)
  GSC_ALLOW_WRITE            "true" to enable submit/delete sitemap tools (default off)
  PORT                       default 8080
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import os
import threading
import time
from typing import Any, Literal
from urllib.parse import quote

import jwt  # PyJWT (needs `cryptography` for RS256)
import requests
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

TOKEN_URL = "https://oauth2.googleapis.com/token"
WM_BASE = "https://www.googleapis.com/webmasters/v3"
INSPECT_URL = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"

ALLOW_WRITE = os.environ.get("GSC_ALLOW_WRITE", "").lower() in ("1", "true", "yes")
SCOPE = (
    "https://www.googleapis.com/auth/webmasters"
    if ALLOW_WRITE
    else "https://www.googleapis.com/auth/webmasters.readonly"
)


# --------------------------------------------------------------------------- #
# Google auth (service account -> access token), cached until near expiry
# --------------------------------------------------------------------------- #
class GoogleAuth:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token: str | None = None
        self._exp = 0.0
        self._sa: dict[str, Any] | None = None

    def _load_sa(self) -> dict[str, Any]:
        if self._sa:
            return self._sa
        raw = os.environ.get("GSC_SERVICE_ACCOUNT_JSON")
        path = os.environ.get("GSC_SERVICE_ACCOUNT_FILE")
        if raw:
            raw = raw.strip()
            if not raw.startswith("{"):
                raw = base64.b64decode(raw).decode()
            self._sa = json.loads(raw)
        elif path:
            with open(path) as f:
                self._sa = json.load(f)
        else:
            raise ToolError(
                "No Google credentials: set GSC_SERVICE_ACCOUNT_JSON or GSC_SERVICE_ACCOUNT_FILE"
            )
        return self._sa

    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._exp - 120:
                return self._token
            sa = self._load_sa()
            now = int(time.time())
            assertion = jwt.encode(
                {
                    "iss": sa["client_email"],
                    "scope": SCOPE,
                    "aud": TOKEN_URL,
                    "iat": now,
                    "exp": now + 3600,
                },
                sa["private_key"],
                algorithm="RS256",
                headers={"kid": sa.get("private_key_id")},
            )
            r = requests.post(
                TOKEN_URL,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
                timeout=30,
            )
            if r.status_code != 200:
                raise ToolError(f"Google token exchange failed ({r.status_code}): {r.text}")
            body = r.json()
            self._token = body["access_token"]
            self._exp = now + int(body.get("expires_in", 3600))
            return self._token

    @property
    def email(self) -> str:
        return self._load_sa().get("client_email", "?")


AUTH = GoogleAuth()


def _call(method: str, url: str, body: dict | None = None) -> Any:
    r = requests.request(
        method,
        url,
        headers={"Authorization": f"Bearer {AUTH.token()}"},
        json=body,
        timeout=60,
    )
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message", r.text)
        except ValueError:
            msg = r.text
        hint = ""
        if r.status_code == 403:
            hint = (
                f" — make sure {AUTH.email} is added as a user on this property in "
                "Search Console (Settings → Users and permissions)."
            )
        raise ToolError(f"Search Console API error {r.status_code}: {msg}{hint}")
    return r.json() if r.content else {}


async def api(method: str, url: str, body: dict | None = None) -> Any:
    return await asyncio.to_thread(_call, method, url, body)


def _site(site_url: str) -> str:
    return quote(site_url, safe="")


def _date(s: str | None, default_days_ago: int) -> str:
    if s:
        try:
            dt.date.fromisoformat(s)
        except ValueError:
            raise ToolError(f"Invalid date {s!r}; use YYYY-MM-DD")
        return s
    return (dt.date.today() - dt.timedelta(days=default_days_ago)).isoformat()


Dimension = Literal["query", "page", "country", "device", "date", "searchAppearance"]
SearchType = Literal["web", "image", "video", "news", "discover", "googleNews"]


def _filters(
    query_contains: str | None,
    page_contains: str | None,
    country: str | None,
    device: str | None,
    query_regex: str | None,
    page_regex: str | None,
) -> list[dict]:
    f: list[dict] = []
    if query_contains:
        f.append({"dimension": "query", "operator": "contains", "expression": query_contains})
    if query_regex:
        f.append({"dimension": "query", "operator": "includingRegex", "expression": query_regex})
    if page_contains:
        f.append({"dimension": "page", "operator": "contains", "expression": page_contains})
    if page_regex:
        f.append({"dimension": "page", "operator": "includingRegex", "expression": page_regex})
    if country:
        f.append({"dimension": "country", "operator": "equals", "expression": country.lower()})
    if device:
        f.append({"dimension": "device", "operator": "equals", "expression": device.upper()})
    return f


def _fmt_rows(rows: list[dict], dims: list[str]) -> list[dict]:
    out = []
    for row in rows:
        item = {d: k for d, k in zip(dims, row.get("keys", []))}
        item.update(
            clicks=row.get("clicks", 0),
            impressions=row.get("impressions", 0),
            ctr=round(row.get("ctr", 0) * 100, 2),
            position=round(row.get("position", 0), 2),
        )
        out.append(item)
    return out


async def _query(site_url: str, body: dict, max_rows: int) -> list[dict]:
    """Run searchAnalytics.query, paging past the 25k-row page limit if needed."""
    rows: list[dict] = []
    start = 0
    while len(rows) < max_rows:
        page = min(25000, max_rows - len(rows))
        res = await api(
            "POST",
            f"{WM_BASE}/sites/{_site(site_url)}/searchAnalytics/query",
            {**body, "rowLimit": page, "startRow": start},
        )
        batch = res.get("rows", [])
        rows.extend(batch)
        if len(batch) < page:
            break
        start += page
    return rows


# --------------------------------------------------------------------------- #
# MCP server + tools
# --------------------------------------------------------------------------- #
mcp = MCPServer(
    name="google-search-console",
    title="Google Search Console",
    version="1.0.0",
    instructions=(
        "Tools for Google Search Console. Call list_sites first to get exact site_url "
        "values (e.g. 'https://example.com/' or 'sc-domain:example.com'). Search "
        "Analytics data lags ~2-3 days; ctr is a percentage; position is average rank."
    ),
)


@mcp.tool()
async def list_sites() -> list[dict]:
    """List Search Console properties this connector can access, with permission level."""
    res = await api("GET", f"{WM_BASE}/sites")
    return res.get("siteEntry", [])


@mcp.tool()
async def search_analytics(
    site_url: str,
    start_date: str | None = None,
    end_date: str | None = None,
    dimensions: list[Dimension] | None = None,
    search_type: SearchType = "web",
    query_contains: str | None = None,
    query_regex: str | None = None,
    page_contains: str | None = None,
    page_regex: str | None = None,
    country: str | None = None,
    device: Literal["DESKTOP", "MOBILE", "TABLET"] | None = None,
    row_limit: int = 100,
    aggregation: Literal["auto", "byPage", "byProperty"] = "auto",
    data_state: Literal["final", "all"] = "final",
) -> dict:
    """Query Search Analytics performance data (clicks, impressions, CTR %, avg position).

    Dates are YYYY-MM-DD (default: last 28 days ending 3 days ago).
    dimensions: any of query, page, country, device, date, searchAppearance (default [query]).
    country is an ISO-3166 alpha-3 code like 'ind' or 'usa'.
    row_limit: up to 100000 (paged automatically). Rows are sorted by clicks desc.
    data_state='all' includes fresh, not-yet-final data.
    """
    dims = list(dimensions) if dimensions else ["query"]
    body: dict[str, Any] = {
        "startDate": _date(start_date, 30),
        "endDate": _date(end_date, 3),
        "dimensions": dims,
        "type": search_type,
        "aggregationType": aggregation,
        "dataState": data_state,
    }
    f = _filters(query_contains, page_contains, country, device, query_regex, page_regex)
    if f:
        body["dimensionFilterGroups"] = [{"groupType": "and", "filters": f}]
    rows = await _query(site_url, body, max(1, min(row_limit, 100000)))
    return {
        "site_url": site_url,
        "start_date": body["startDate"],
        "end_date": body["endDate"],
        "dimensions": dims,
        "row_count": len(rows),
        "rows": _fmt_rows(rows, dims),
    }


@mcp.tool()
async def site_totals(
    site_url: str,
    start_date: str | None = None,
    end_date: str | None = None,
    search_type: SearchType = "web",
) -> dict:
    """Total clicks, impressions, CTR % and average position for a property over a date range."""
    body = {
        "startDate": _date(start_date, 30),
        "endDate": _date(end_date, 3),
        "type": search_type,
    }
    rows = await _query(site_url, body, 1)
    totals = _fmt_rows(rows, [])[0] if rows else {"clicks": 0, "impressions": 0, "ctr": 0, "position": 0}
    return {"site_url": site_url, "start_date": body["startDate"], "end_date": body["endDate"], **totals}


@mcp.tool()
async def compare_periods(
    site_url: str,
    current_start: str,
    current_end: str,
    previous_start: str,
    previous_end: str,
    dimension: Literal["query", "page", "country", "device"] = "query",
    row_limit: int = 50,
    sort_by: Literal["clicks_change", "clicks_change_abs", "impressions_change", "position_change"] = "clicks_change_abs",
    search_type: SearchType = "web",
) -> dict:
    """Compare two date ranges per query/page/etc. — finds winners and losers.

    Returns rows with current, previous and change for clicks, impressions and position
    (negative position_change = ranking improved).
    """
    async def fetch(s: str, e: str) -> dict[str, dict]:
        body = {"startDate": s, "endDate": e, "dimensions": [dimension], "type": search_type}
        rows = await _query(site_url, body, 25000)
        return {r["keys"][0]: r for r in rows}

    cur, prev = await asyncio.gather(fetch(current_start, current_end), fetch(previous_start, previous_end))
    out = []
    for key in set(cur) | set(prev):
        c, p = cur.get(key, {}), prev.get(key, {})
        cpos, ppos = c.get("position"), p.get("position")
        out.append(
            {
                dimension: key,
                "clicks": c.get("clicks", 0),
                "clicks_prev": p.get("clicks", 0),
                "clicks_change": c.get("clicks", 0) - p.get("clicks", 0),
                "impressions": c.get("impressions", 0),
                "impressions_prev": p.get("impressions", 0),
                "impressions_change": c.get("impressions", 0) - p.get("impressions", 0),
                "position": round(cpos, 2) if cpos else None,
                "position_prev": round(ppos, 2) if ppos else None,
                "position_change": round(cpos - ppos, 2) if cpos and ppos else None,
            }
        )
    keyfn = {
        "clicks_change": lambda r: -r["clicks_change"],
        "clicks_change_abs": lambda r: -abs(r["clicks_change"]),
        "impressions_change": lambda r: -abs(r["impressions_change"]),
        "position_change": lambda r: (r["position_change"] is None, r["position_change"] or 0),
    }[sort_by]
    out.sort(key=keyfn)
    return {"site_url": site_url, "dimension": dimension, "rows": out[: max(1, row_limit)]}


@mcp.tool()
async def inspect_url(site_url: str, url: str, language_code: str = "en-US") -> dict:
    """URL Inspection: index status, coverage, last crawl, canonical, mobile usability and rich results
    for one URL. The URL must belong to site_url. (Quota: ~2,000 calls/day per property.)"""
    res = await api(
        "POST",
        INSPECT_URL,
        {"inspectionUrl": url, "siteUrl": site_url, "languageCode": language_code},
    )
    return res.get("inspectionResult", res)


@mcp.tool()
async def list_sitemaps(site_url: str) -> list[dict]:
    """List sitemaps submitted for a property, with status, errors, warnings and URL counts."""
    res = await api("GET", f"{WM_BASE}/sites/{_site(site_url)}/sitemaps")
    return res.get("sitemap", [])


@mcp.tool()
async def get_sitemap(site_url: str, sitemap_url: str) -> dict:
    """Details for one submitted sitemap."""
    return await api("GET", f"{WM_BASE}/sites/{_site(site_url)}/sitemaps/{_site(sitemap_url)}")


if ALLOW_WRITE:

    @mcp.tool()
    async def submit_sitemap(site_url: str, sitemap_url: str) -> str:
        """Submit (or resubmit) a sitemap URL for a property."""
        await api("PUT", f"{WM_BASE}/sites/{_site(site_url)}/sitemaps/{_site(sitemap_url)}")
        return f"Submitted {sitemap_url}"

    @mcp.tool()
    async def delete_sitemap(site_url: str, sitemap_url: str) -> str:
        """Remove a sitemap from a property's sitemap list (doesn't delete the file)."""
        await api("DELETE", f"{WM_BASE}/sites/{_site(site_url)}/sitemaps/{_site(sitemap_url)}")
        return f"Deleted {sitemap_url}"


# --------------------------------------------------------------------------- #
# HTTP app
# --------------------------------------------------------------------------- #
def build_app():
    secret = os.environ.get("MCP_SECRET", "")
    if len(secret) < 24:
        raise SystemExit("Set MCP_SECRET to a random string of at least 24 characters.")
    return mcp.streamable_http_app(
        streamable_http_path=f"/{secret}/mcp",
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(build_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
