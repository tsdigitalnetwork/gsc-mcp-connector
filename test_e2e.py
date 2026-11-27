"""End-to-end test: run the server over HTTP with a fake service account and mocked Google APIs."""
import asyncio, json, os, socket, threading, time
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
import jwt

key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption()).decode()
os.environ["GSC_SERVICE_ACCOUNT_JSON"] = json.dumps(
    {"client_email": "bot@proj.iam.gserviceaccount.com", "private_key": pem, "private_key_id": "k1"})
os.environ["MCP_SECRET"] = "s" * 32

import server, requests

class R:
    def __init__(self, code, body): self.status_code, self._b = code, body; self.content = b"x"; self.text = json.dumps(body)
    def json(self): return self._b

calls = []
def fake_post(url, data=None, timeout=None):
    claims = jwt.decode(data["assertion"], key.public_key(), algorithms=["RS256"], audience=server.TOKEN_URL)
    assert claims["scope"].endswith("webmasters.readonly")
    return R(200, {"access_token": "tok", "expires_in": 3600})
def fake_request(method, url, headers=None, json=None, timeout=None):
    assert headers["Authorization"] == "Bearer tok"
    calls.append((method, url, json))
    if url.endswith("/sites"):
        return R(200, {"siteEntry": [{"siteUrl": "sc-domain:example.com", "permissionLevel": "siteFullUser"}]})
    if "searchAnalytics" in url:
        if json.get("dimensions") == ["query"] and json["startDate"] == "2026-10-01":
            return R(200, {"rows": [{"keys": ["shoes"], "clicks": 50, "impressions": 900, "ctr": .0555, "position": 4.2},
                                    {"keys": ["boots"], "clicks": 5, "impressions": 100, "ctr": .05, "position": 9}]})
        if json.get("dimensions") == ["query"]:
            return R(200, {"rows": [{"keys": ["shoes"], "clicks": 80, "impressions": 1000, "ctr": .08, "position": 3.1}]})
        return R(200, {"rows": [{"clicks": 120, "impressions": 3000, "ctr": .04, "position": 7.5}]})
    if "urlInspection" in url:
        return R(200, {"inspectionResult": {"indexStatusResult": {"verdict": "PASS"}}})
    if url.endswith("/sitemaps"):
        return R(403, {"error": {"message": "User does not have sufficient permission"}})
    return R(404, {"error": {"message": "nope"}})
requests.post, requests.request = fake_post, fake_request

import uvicorn
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
srv = uvicorn.Server(uvicorn.Config(server.build_app(), host="127.0.0.1", port=port, log_level="warning"))
threading.Thread(target=srv.run, daemon=True).start()
while not srv.started: time.sleep(0.05)

from mcp import Client
async def main():
    url = f"http://127.0.0.1:{port}/{'s'*32}/mcp"
    async with Client(url) as c:
        tools = [t.name for t in (await c.list_tools()).tools]
        print("TOOLS:", tools)
        async def call(n, a):
            r = await c.call_tool(n, a)
            txt = r.structured_content if r.structured_content is not None else [x.text for x in r.content]
            print(f"\n{n} (error={r.is_error}):", json.dumps(txt)[:400])
            return r
        await call("list_sites", {})
        await call("search_analytics", {"site_url": "sc-domain:example.com", "start_date": "2026-10-01",
                                        "end_date": "2026-10-28", "country": "IND", "device": "MOBILE"})
        await call("site_totals", {"site_url": "sc-domain:example.com"})
        await call("compare_periods", {"site_url": "sc-domain:example.com", "current_start": "2026-11-01",
              "current_end": "2026-11-20", "previous_start": "2026-10-01", "previous_end": "2026-10-28"})
        await call("inspect_url", {"site_url": "sc-domain:example.com", "url": "https://example.com/a"})
        r = await call("list_sitemaps", {"site_url": "sc-domain:example.com"})
        assert r.is_error
    # wrong secret must be rejected
    import urllib.request, urllib.error
    try:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/wrong/mcp", data=b"{}", method="POST"))
    except urllib.error.HTTPError as e:
        print("\nwrong secret ->", e.code)
    sa_call = [c for c in calls if "searchAnalytics" in c[1]][0]
    print("filters sent:", sa_call[2]["dimensionFilterGroups"])
asyncio.run(main())
srv.should_exit = True
