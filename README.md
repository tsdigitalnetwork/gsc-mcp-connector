# Google Search Console — Claude custom connector

A remote MCP server that lets Claude query your Search Console data.

**Tools**

| Tool | What it does |
|---|---|
| `list_sites` | Properties the connector can see |
| `search_analytics` | Clicks / impressions / CTR / position by query, page, country, device, date, search appearance — with filters (contains or regex), up to 100k rows |
| `site_totals` | Property totals for a date range |
| `compare_periods` | Period-over-period winners & losers by query/page/country/device |
| `inspect_url` | URL Inspection: index status, last crawl, canonical, mobile, rich results |
| `list_sitemaps` / `get_sitemap` | Sitemap status, errors, URL counts |
| `submit_sitemap` / `delete_sitemap` | Only if `GSC_ALLOW_WRITE=true` |

Read-only by default (`webmasters.readonly` scope).

---

## 1. Google Cloud setup (≈5 min)

1. Go to <https://console.cloud.google.com/> → create or pick a project.
2. **APIs & Services → Library** → enable **Google Search Console API**.
3. **IAM & Admin → Service Accounts → Create service account** (no roles needed).
4. Open the service account → **Keys → Add key → JSON**. Keep this file safe.
5. Copy the service account email (`name@project.iam.gserviceaccount.com`).

## 2. Give it access in Search Console

For every property you want Claude to see: <https://search.google.com/search-console>
→ **Settings → Users and permissions → Add user** → paste the service-account email
→ permission **Full** (or **Restricted** for read-only use; **Owner** is needed only for sitemap submit).

## 3. Deploy (Google Cloud Run example)

```bash
# a long random secret — it becomes part of the connector URL
export MCP_SECRET=$(openssl rand -hex 24)

# store the key in Secret Manager
gcloud secrets create gsc-sa-key --data-file=service-account.json

gcloud run deploy gsc-mcp \
  --source . \
  --region asia-south1 \
  --allow-unauthenticated \
  --set-env-vars MCP_SECRET=$MCP_SECRET \
  --set-secrets GSC_SERVICE_ACCOUNT_JSON=gsc-sa-key:latest

echo "Connector URL: $(gcloud run services describe gsc-mcp --region asia-south1 --format='value(status.url)')/$MCP_SECRET/mcp"
```

(The Cloud Run runtime service account needs **Secret Manager Secret Accessor** on `gsc-sa-key`.)

**Render (free):** New → Web Service → this repo → Runtime *Docker*, plan *Free*. Add a Secret File `key.json` (the service-account JSON) and env vars `GSC_SERVICE_ACCOUNT_FILE=/etc/secrets/key.json` and `MCP_SECRET` (use *Generate*). URL: `https://<service>.onrender.com/<MCP_SECRET>/mcp`.

Any host that runs Docker or Python over HTTPS works (Render, Railway, Fly.io, a VPS behind Caddy/nginx). Set:

| Env var | Required | Notes |
|---|---|---|
| `MCP_SECRET` | yes | ≥24 random chars; URL path is `/<MCP_SECRET>/mcp` |
| `GSC_SERVICE_ACCOUNT_JSON` | one of | raw JSON or base64 of the key |
| `GSC_SERVICE_ACCOUNT_FILE` | one of | path to the key file |
| `GSC_ALLOW_WRITE` | no | `true` enables sitemap submit/delete |
| `PORT` | no | default 8080 |

Run locally: `pip install -r requirements.txt && MCP_SECRET=... GSC_SERVICE_ACCOUNT_FILE=key.json python server.py`

## 4. Add it to Claude

**Settings → Connectors → Add custom connector** → name it "Search Console" → paste
`https://<your-host>/<MCP_SECRET>/mcp` → Add. Leave the OAuth fields blank.
(On Team/Enterprise, an owner adds it under organization connector settings.)

Then try: *"List my Search Console sites"* or *"Which queries lost the most clicks this month vs last month?"*

## Security notes

- The secret URL is the password. Anyone with it can read the data for properties the service account can access — don't paste it in shared places; rotate by changing `MCP_SECRET`.
- Add the service account only to the properties you want exposed.
- Keep `GSC_ALLOW_WRITE` off unless you need sitemap submission.

## Test

`python test_e2e.py` runs the server over HTTP against mocked Google APIs (no real credentials needed).
