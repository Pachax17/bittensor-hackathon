"""B2B / Mekke.co HTTP Gateway backed by subnet miners and MercariClient."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import statistics
from typing import Any, AsyncIterator, Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
import httpx
from pydantic import BaseModel, Field
import uvicorn

from subnet.mercari import MOCK_ANCHOR_TIMESTAMP, MercariClient
from subnet.miner import estimate_fair_price_jpy
from subnet.protocol import (
    ItemCondition,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
    ResaleIntelligenceSynapse,
)
from subnet.rescore import audit_log_file


class ResaleSearchRequest(BaseModel):
    """B2B search query for verified Mercari Japan resale listings & liquidity metrics."""

    brand: str = Field(..., min_length=1)
    category: Optional[str] = None
    limit: int = Field(default=10, ge=1, le=50)


class ResaleSearchMetrics(BaseModel):
    """Aggregated market intelligence metrics for a brand/category."""

    total_listings: int
    on_sale_count: int
    sold_count: int
    sell_through_ratio: float
    median_price_jpy: Optional[int] = None
    min_price_jpy: Optional[int] = None
    max_price_jpy: Optional[int] = None


class ResaleSearchResponse(BaseModel):
    """Response payload for POST /resale/search."""

    source: str
    brand: str
    category: Optional[str] = None
    listings: list[MercariListing]
    metrics: ResaleSearchMetrics


class ResaleEstimateRequest(BaseModel):
    """Request payload for POST /resale/estimate."""

    title: str = Field(..., min_length=1)
    brand: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    condition: ItemCondition = Field(default=ItemCondition.GOOD)
    size: Optional[str] = None
    description: Optional[str] = None


class ResaleEstimateResponse(BaseModel):
    """Response payload for POST /resale/estimate."""

    source: str
    predicted_price_jpy: int
    confidence: float = Field(..., ge=0.0, le=1.0)
    pricing_method: str
    comparable_count: int
    comparables: list[MercariListing]


def compute_search_metrics(listings: list[MercariListing]) -> ResaleSearchMetrics:
    """Compute median/min/max JPY prices and sell-through ratio for listings."""
    total = len(listings)
    if total == 0:
        return ResaleSearchMetrics(
            total_listings=0,
            on_sale_count=0,
            sold_count=0,
            sell_through_ratio=0.0,
        )

    sold_count = sum(1 for item in listings if item.status == ListingStatus.SOLD)
    on_sale_count = total - sold_count
    prices = [item.price_jpy for item in listings]
    return ResaleSearchMetrics(
        total_listings=total,
        on_sale_count=on_sale_count,
        sold_count=sold_count,
        sell_through_ratio=round(sold_count / total, 4),
        median_price_jpy=int(round(statistics.median(prices))),
        min_price_jpy=min(prices),
        max_price_jpy=max(prices),
    )


async def _query_miners_first(
    miner_urls: list[str],
    synapse: ResaleIntelligenceSynapse,
    timeout_s: float = 5.0,
) -> Optional[tuple[str, ResaleIntelligenceSynapse]]:
    if not miner_urls:
        return None
    async with httpx.AsyncClient(timeout=timeout_s) as http_client:
        for url in miner_urls:
            try:
                resp = await http_client.post(
                    f"{url.rstrip('/')}/query",
                    json=synapse.model_dump(mode="json"),
                )
                resp.raise_for_status()
                parsed = ResaleIntelligenceSynapse.model_validate(resp.json())
                if parsed.listings or parsed.predicted_price_jpy is not None:
                    return url, parsed
            except Exception:  # noqa: BLE001
                continue
    return None


def _find_latest_log_file(log_dirs: list[Path]) -> Optional[Path]:
    """Return the most recently modified validator-*.jsonl across configured directories."""
    candidates: list[Path] = []
    for directory in log_dirs:
        if directory.exists() and directory.is_dir():
            candidates.extend(directory.glob("validator-*.jsonl"))
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_mtime, p.name))


def _build_audit_summary(log_path: Path) -> dict[str, Any]:
    """Run deterministic rescore audit on log_path and summarize the latest round."""
    rounds, miner_evals, mismatches = audit_log_file(log_path)

    last_record: Optional[dict[str, Any]] = None
    with log_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                last_record = json.loads(stripped)

    latest_round: Optional[dict[str, Any]] = None
    if last_record is not None:
        miners_summary: list[dict[str, Any]] = []
        for entry in last_record.get("miners", []):
            sr = entry.get("scoring_result") or {}
            req = entry.get("request_synapse") or {}
            miners_summary.append(
                {
                    "uid": entry.get("uid"),
                    "url": entry.get("miner_url"),
                    "query_brand": req.get("query_brand") or last_record.get("query_brand"),
                    "score": sr.get("score", 0.0),
                    "task1_score": sr.get("task1_score", 0.0),
                    "task2_score": sr.get("task2_score", 0.0),
                    "passed_gates": sr.get("passed_gates", False),
                    "gate_failure_reason": sr.get("gate_failure_reason"),
                    "latency_ms": entry.get("latency_ms"),
                    "collusion_flagged": bool(entry.get("collusion_flagged", False)),
                    "weight": entry.get("weight"),
                }
            )
        latest_round = {
            "timestamp": last_record.get("timestamp"),
            "round_index": last_record.get("round_id"),
            "weights": last_record.get("weights", []),
            "miners": miners_summary,
        }

    return {
        "found": True,
        "file": str(log_path),
        "rounds": rounds,
        "miner_evals": miner_evals,
        "mismatches": mismatches,
        "latest_round": latest_round,
    }


def _render_dashboard_html(offline_mode: bool) -> str:
    """Render self-contained dark-mode Mekke Resale Intelligence Console HTML."""
    mode_label = "Offline Mock" if offline_mode else "Live Mercari"
    mode_class = "badge-warn" if offline_mode else "badge-ok"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Mekke Resale Intelligence — Bittensor Subnet Console</title>
  <style>
    :root {{
      --bg: #0b0f17;
      --panel: #121826;
      --panel-alt: #182032;
      --border: #263148;
      --text: #e6edf7;
      --muted: #93a3bd;
      --accent: #38bdf8;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    .container {{ max-width: 1200px; margin: 0 auto; padding: 24px 20px 48px; }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding-bottom: 18px;
      margin-bottom: 24px;
      border-bottom: 1px solid var(--border);
    }}
    h1 {{ font-size: 1.35rem; margin: 0; letter-spacing: -0.01em; }}
    .subtitle {{ color: var(--muted); font-size: 0.875rem; margin-top: 2px; }}
    .badges {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--panel);
    }}
    .badge-ok {{ color: #86efac; border-color: rgba(34, 197, 94, 0.4); background: rgba(34, 197, 94, 0.12); }}
    .badge-warn {{ color: #fcd34d; border-color: rgba(245, 158, 11, 0.4); background: rgba(245, 158, 11, 0.12); }}
    .badge-err {{ color: #fca5a5; border-color: rgba(239, 68, 68, 0.4); background: rgba(239, 68, 68, 0.12); }}
    .badge-info {{ color: #7dd3fc; border-color: rgba(56, 189, 248, 0.4); background: rgba(56, 189, 248, 0.12); }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 20px; margin-bottom: 20px; }}
    .panel {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px;
    }}
    .panel h2 {{ font-size: 1.05rem; margin: 0 0 4px; }}
    .panel-desc {{ color: var(--muted); font-size: 0.82rem; margin: 0 0 14px; }}
    .form-row {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }}
    .form-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 12px; }}
    input, select, button {{
      background: var(--panel-alt);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 0.875rem;
    }}
    input, select {{ flex: 1; min-width: 120px; }}
    button {{
      background: #0284c7;
      border-color: #0ea5e9;
      font-weight: 600;
      cursor: pointer;
    }}
    button:hover {{ background: #0369a1; }}
    button.secondary {{ background: var(--panel-alt); border-color: var(--border); }}
    button.secondary:hover {{ background: #202a40; }}
    .metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 10px; margin: 12px 0; }}
    .metric-card {{
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px;
    }}
    .metric-label {{ color: var(--muted); font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.04em; }}
    .metric-value {{ font-size: 1.1rem; font-weight: 700; margin-top: 2px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.82rem; margin-top: 10px; }}
    th, td {{ text-align: left; padding: 8px 6px; border-bottom: 1px solid var(--border); }}
    th {{ color: var(--muted); font-weight: 600; font-size: 0.75rem; text-transform: uppercase; }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.78rem; }}
    .status-pass {{ color: var(--ok); font-weight: 600; }}
    .status-fail {{ color: var(--err); font-weight: 600; }}
    .empty {{ color: var(--muted); font-size: 0.85rem; padding: 10px 0; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>Mekke Resale Intelligence — Bittensor Subnet Console</h1>
        <div class="subtitle">Option B: Verified Mercari Japan Collection + Instant Fair-Price Oracle</div>
      </div>
      <div class="badges">
        <span class="badge badge-info">Mekke.co B2B Gateway</span>
        <span id="mode-badge" class="badge {mode_class}">Mode: {mode_label}</span>
        <span id="audit-badge" class="badge badge-warn">Audit: loading...</span>
      </div>
    </header>

    <div class="grid">
      <section class="panel">
        <h2>Task 1: Verified Brand Search &amp; Liquidity</h2>
        <p class="panel-desc">Query normalized Mercari Japan listings, median JPY price, and sell-through ratio via <code>POST /resale/search</code>.</p>
        <div class="form-row">
          <select id="search-brand">
            <option value="Comme des Garcons">Comme des Garcons</option>
            <option value="Kapital">Kapital</option>
            <option value="Visvim">Visvim</option>
            <option value="Needles">Needles</option>
            <option value="Issey Miyake">Issey Miyake</option>
            <option value="Yohji Yamamoto">Yohji Yamamoto</option>
          </select>
          <input id="search-limit" type="number" min="1" max="50" value="8" style="max-width: 80px;" />
          <button id="search-btn" onclick="runSearch()">Search</button>
        </div>
        <div id="search-metrics" class="metrics"></div>
        <div id="search-results" class="empty">Select a brand and click Search.</div>
      </section>

      <section class="panel">
        <h2>Task 2: Instant Fair-Price Oracle</h2>
        <p class="panel-desc">Predict sold JPY price from masked item metadata via <code>POST /resale/estimate</code>.</p>
        <div class="form-grid">
          <input id="est-title" type="text" value="Comme des Garcons Homme Plus Wool Jacket" placeholder="Listing title" />
          <select id="est-brand">
            <option value="Comme des Garcons">Comme des Garcons</option>
            <option value="Kapital">Kapital</option>
            <option value="Visvim">Visvim</option>
            <option value="Needles">Needles</option>
            <option value="Issey Miyake">Issey Miyake</option>
            <option value="Yohji Yamamoto">Yohji Yamamoto</option>
          </select>
          <input id="est-category" type="text" value="Outerwear" placeholder="Category" />
          <select id="est-condition">
            <option value="new">new</option>
            <option value="like_new">like_new</option>
            <option value="good" selected>good</option>
            <option value="fair">fair</option>
            <option value="poor">poor</option>
          </select>
        </div>
        <div class="form-row">
          <button id="est-btn" onclick="runEstimate()">Estimate Fair Price</button>
        </div>
        <div id="est-metrics" class="metrics"></div>
        <div id="est-results" class="empty">Enter item metadata and click Estimate Fair Price.</div>
      </section>
    </div>

    <section class="panel">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
        <div>
          <h2>Incentive Mechanism &amp; <code>rescore.py</code> Deterministic Audit</h2>
          <p class="panel-desc" style="margin-bottom:0;">Latest validator round from <code>GET /audit/latest</code> proving honest &gt; weak &gt; random == liar == 0.0.</p>
        </div>
        <button class="secondary" onclick="loadAudit()">Refresh Audit</button>
      </div>
      <div id="audit-summary" class="metrics"></div>
      <div id="audit-table" class="empty">Loading audit logs...</div>
    </section>
  </div>

  <script>
    function esc(str) {{
      return String(str ?? "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
    }}
    function fmtJpy(n) {{
      return n == null ? "—" : "¥" + Number(n).toLocaleString("en-US");
    }}

    async function runSearch() {{
      const brand = document.getElementById("search-brand").value;
      const limit = Number(document.getElementById("search-limit").value || 8);
      const resBox = document.getElementById("search-results");
      resBox.textContent = "Querying...";
      try {{
        const resp = await fetch("/resale/search", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ brand, limit }})
        }});
        const data = await resp.json();
        const m = data.metrics || {{}};
        document.getElementById("search-metrics").innerHTML = `
          <div class="metric-card"><div class="metric-label">Median Price</div><div class="metric-value">${{fmtJpy(m.median_price_jpy)}}</div></div>
          <div class="metric-card"><div class="metric-label">Sell-Through</div><div class="metric-value">${{((m.sell_through_ratio || 0) * 100).toFixed(1)}}%</div></div>
          <div class="metric-card"><div class="metric-label">Listings</div><div class="metric-value">${{m.total_listings ?? 0}}</div></div>
          <div class="metric-card"><div class="metric-label">Source</div><div class="metric-value mono">${{esc(data.source)}}</div></div>
        `;
        const rows = (data.listings || []).map(item => `
          <tr>
            <td><a href="${{esc(item.url)}}" target="_blank" rel="noopener">${{esc(item.title)}}</a></td>
            <td>${{esc(item.status)}}</td>
            <td>${{esc(item.condition)}}</td>
            <td class="mono">${{fmtJpy(item.price_jpy)}}</td>
          </tr>
        `).join("");
        resBox.innerHTML = rows
          ? `<table><thead><tr><th>Listing</th><th>Status</th><th>Cond</th><th>Price</th></tr></thead><tbody>${{rows}}</tbody></table>`
          : `<div class="empty">No listings returned.</div>`;
      }} catch (err) {{
        resBox.textContent = "Search error: " + err.message;
      }}
    }}

    async function runEstimate() {{
      const title = document.getElementById("est-title").value;
      const brand = document.getElementById("est-brand").value;
      const category = document.getElementById("est-category").value;
      const condition = document.getElementById("est-condition").value;
      const resBox = document.getElementById("est-results");
      resBox.textContent = "Estimating...";
      try {{
        const resp = await fetch("/resale/estimate", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ title, brand, category, condition }})
        }});
        const data = await resp.json();
        document.getElementById("est-metrics").innerHTML = `
          <div class="metric-card"><div class="metric-label">Predicted Price</div><div class="metric-value">${{fmtJpy(data.predicted_price_jpy)}}</div></div>
          <div class="metric-card"><div class="metric-label">Confidence</div><div class="metric-value">${{((data.confidence || 0) * 100).toFixed(0)}}%</div></div>
          <div class="metric-card"><div class="metric-label">Method</div><div class="metric-value mono">${{esc(data.pricing_method)}}</div></div>
          <div class="metric-card"><div class="metric-label">Comparables</div><div class="metric-value">${{data.comparable_count ?? 0}}</div></div>
        `;
        const rows = (data.comparables || []).map(item => `
          <tr>
            <td><a href="${{esc(item.url)}}" target="_blank" rel="noopener">${{esc(item.title)}}</a></td>
            <td>${{esc(item.status)}}</td>
            <td class="mono">${{fmtJpy(item.price_jpy)}}</td>
          </tr>
        `).join("");
        resBox.innerHTML = rows
          ? `<table><thead><tr><th>Comparable</th><th>Status</th><th>Price</th></tr></thead><tbody>${{rows}}</tbody></table>`
          : `<div class="empty">No comparables returned.</div>`;
      }} catch (err) {{
        resBox.textContent = "Estimate error: " + err.message;
      }}
    }}

    async function loadAudit() {{
      const badge = document.getElementById("audit-badge");
      const summaryBox = document.getElementById("audit-summary");
      const tableBox = document.getElementById("audit-table");
      try {{
        const resp = await fetch("/audit/latest");
        const data = await resp.json();
        if (!data.found) {{
          badge.className = "badge badge-warn";
          badge.textContent = "Audit: no logs yet";
          summaryBox.innerHTML = "";
          tableBox.innerHTML = `<div class="empty">${{esc(data.message)}}</div>`;
          return;
        }}
        const ok = data.mismatches === 0;
        badge.className = ok ? "badge badge-ok" : "badge badge-err";
        badge.textContent = `${{data.mismatches}} mismatches`;

        const latest = data.latest_round || {{}};
        summaryBox.innerHTML = `
          <div class="metric-card"><div class="metric-label">Mismatches</div><div class="metric-value">${{data.mismatches}}</div></div>
          <div class="metric-card"><div class="metric-label">Rounds Audited</div><div class="metric-value">${{data.rounds}}</div></div>
          <div class="metric-card"><div class="metric-label">Miner Evals</div><div class="metric-value">${{data.miner_evals}}</div></div>
          <div class="metric-card"><div class="metric-label">Latest Round</div><div class="metric-value">#${{latest.round_index ?? "—"}}</div></div>
        `;
        const rows = (latest.miners || []).map(m => `
          <tr>
            <td class="mono">${{esc(m.uid)}}</td>
            <td class="mono">${{esc(m.url)}}</td>
            <td>${{esc(m.query_brand)}}</td>
            <td class="mono">${{Number(m.score || 0).toFixed(4)}}</td>
            <td class="mono">${{Number(m.task1_score || 0).toFixed(3)}} / ${{Number(m.task2_score || 0).toFixed(3)}}</td>
            <td class="mono">${{m.weight == null ? "—" : Number(m.weight).toFixed(4)}}</td>
            <td class="mono">${{m.latency_ms == null ? "—" : Number(m.latency_ms).toFixed(1) + " ms"}}</td>
            <td class="${{m.passed_gates ? "status-pass" : "status-fail"}}">${{m.passed_gates ? "PASS" : "FAIL (" + esc(m.gate_failure_reason || "gate") + ")"}}</td>
          </tr>
        `).join("");
        tableBox.innerHTML = rows
          ? `<table><thead><tr><th>UID</th><th>Miner</th><th>Brand</th><th>Score</th><th>T1 / T2</th><th>Weight</th><th>Latency</th><th>Gate Status</th></tr></thead><tbody>${{rows}}</tbody></table>`
          : `<div class="empty">No miner entries in latest round.</div>`;
      }} catch (err) {{
        badge.className = "badge badge-err";
        badge.textContent = "Audit error";
        tableBox.textContent = "Audit error: " + err.message;
      }}
    }}

    loadAudit();
  </script>
</body>
</html>"""


def create_gateway_app(
    miner_urls: Optional[list[str]] = None,
    offline_mode: bool = True,
    log_dirs: Optional[list[Path]] = None,
) -> FastAPI:
    """Create the FastAPI B2B / Mekke.co gateway application."""
    env_miners = [
        item.strip()
        for item in os.getenv("SUBNET_MINER_URLS", "").split(",")
        if item.strip()
    ]
    configured_miners = miner_urls if miner_urls is not None else env_miners
    configured_log_dirs = (
        list(log_dirs) if log_dirs is not None else [Path("logs"), Path("logs/demo")]
    )
    client = MercariClient(offline_mode=offline_mode)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with client:
            yield

    app = FastAPI(
        title="Mekke.co Resale Intelligence Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.miner_urls = configured_miners
    app.state.offline_mode = offline_mode
    app.state.log_dirs = configured_log_dirs
    app.state.client = client

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        return HTMLResponse(content=_render_dashboard_html(app.state.offline_mode))

    @app.get("/audit/latest")
    async def audit_latest() -> dict[str, Any]:
        latest_path = _find_latest_log_file(app.state.log_dirs)
        if latest_path is None:
            return {
                "found": False,
                "mismatches": 0,
                "message": "No validator logs found yet. Run ./scripts/demo.sh first.",
            }
        return _build_audit_summary(latest_path)

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "offline_mode": app.state.offline_mode,
            "configured_miners": app.state.miner_urls,
        }

    @app.post("/resale/search", response_model=ResaleSearchResponse)
    async def resale_search(req: ResaleSearchRequest) -> ResaleSearchResponse:
        synapse = ResaleIntelligenceSynapse(
            query_brand=req.brand,
            query_category=req.category,
            max_results=req.limit,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
        )
        miner_hit = await _query_miners_first(app.state.miner_urls, synapse)
        if miner_hit is not None:
            miner_url, parsed = miner_hit
            listings = parsed.listings[: req.limit]
            source = f"miner:{miner_url}"
        else:
            listings = await app.state.client.search(
                brand=req.brand,
                category=req.category,
                limit=req.limit,
            )
            source = "mercari_offline" if app.state.offline_mode else "mercari_live"

        return ResaleSearchResponse(
            source=source,
            brand=req.brand,
            category=req.category,
            listings=listings,
            metrics=compute_search_metrics(listings),
        )

    @app.post("/resale/estimate", response_model=ResaleEstimateResponse)
    async def resale_estimate(req: ResaleEstimateRequest) -> ResaleEstimateResponse:
        masked = MaskedSoldListing(
            title=req.title,
            brand=req.brand,
            category=req.category,
            condition=req.condition,
            size=req.size,
            description=req.description,
        )
        synapse = ResaleIntelligenceSynapse(
            query_brand=req.brand,
            query_category=req.category,
            max_results=10,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=masked,
        )
        miner_hit = await _query_miners_first(app.state.miner_urls, synapse)
        comparables = await app.state.client.search(brand=req.brand, category=None, limit=20)

        if miner_hit is not None and miner_hit[1].predicted_price_jpy is not None:
            miner_url, parsed = miner_hit
            predicted = parsed.predicted_price_jpy
            method = "subnet_miner_oracle"
            source = f"miner:{miner_url}"
            if parsed.listings:
                comparables = parsed.listings
        else:
            predicted, method = estimate_fair_price_jpy(masked, comparables)
            source = "mercari_offline" if app.state.offline_mode else "mercari_live"

        confidence = min(0.95, round(0.4 + 0.1 * min(len(comparables), 5), 2))
        return ResaleEstimateResponse(
            source=source,
            predicted_price_jpy=predicted,
            confidence=confidence,
            pricing_method=method,
            comparable_count=len(comparables),
            comparables=comparables[:5],
        )

    return app


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mekke.co B2B Resale Intelligence Gateway")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host.")
    parser.add_argument("--port", type=int, default=8080, help="Bind port.")
    parser.add_argument(
        "--miners",
        nargs="*",
        default=None,
        help="Optional miner URLs to query before falling back to MercariClient.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--offline",
        action="store_true",
        help="Use deterministic offline Mercari catalog (default).",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="Use live Mercari HTTP API.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    offline_mode = not args.live
    app = create_gateway_app(miner_urls=args.miners, offline_mode=offline_mode)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
