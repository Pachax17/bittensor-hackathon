"""Mekke.co-inspired interactive Resale Intelligence & Bittensor Audit Console."""

from __future__ import annotations

import html
from typing import Optional


def render_dashboard_html(
    offline_mode: bool,
    miner_count: int,
    categories: list[str],
    brands: list[str],
    conditions: list[tuple[str, str]],
) -> str:
    """Render the spacious, interactive Mekke.co-inspired Resale Intelligence UI."""
    mode_label = "Offline Catalog" if offline_mode else "Live Mercari Japan"
    mode_class = "badge-neutral" if offline_mode else "badge-live"
    routing_text = (
        f"{miner_count} subnet miner{'s' if miner_count != 1 else ''} connected"
        if miner_count > 0
        else "Direct MercariClient mode"
    )

    brand_opts = "\n".join(
        f'<option value="{html.escape(b)}">{html.escape(b)}</option>'
        for b in brands
    )
    cat_opts = "\n".join(
        f'<option value="{html.escape(c)}">{html.escape(c)}</option>'
        for c in categories
    )
    est_cat_opts = "\n".join(
        f'<option value="{html.escape(c)}"{" selected" if c == "Outerwear" else ""}>{html.escape(c)}</option>'
        for c in categories
    )
    cond_opts = "\n".join(
        f'<option value="{html.escape(v)}"{" selected" if v == "good" else ""}>{html.escape(lbl)}</option>'
        for v, lbl in conditions
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Mekke 見っけ — Resale Intelligence Subnet</title>
  <style>
    :root {{
      --canvas: #f6f5f1;
      --card: #ffffff;
      --surface: #fbfaf8;
      --ink: #171717;
      --ink-soft: #4b5563;
      --muted: #78716c;
      --line: #e7e5e0;
      --line-strong: #d6d3cd;
      --emerald: #0f766e;
      --emerald-bg: #f0fdfa;
      --emerald-line: #99f6e4;
      --amber: #b45309;
      --amber-bg: #fffbeb;
      --amber-line: #fde68a;
      --crimson: #b91c1c;
      --crimson-bg: #fef2f2;
      --crimson-line: #fecaca;
      --radius: 12px;
      --shadow: 0 1px 3px rgba(17, 17, 17, 0.04), 0 8px 24px rgba(17, 17, 17, 0.03);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "Helvetica Neue", Arial, sans-serif;
      background: var(--canvas);
      color: var(--ink);
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }}
    a {{ color: inherit; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }}

    /* Header */
    .header {{
      background: var(--card);
      border-bottom: 1px solid var(--line);
    }}
    .header-inner {{
      max-width: 1120px;
      margin: 0 auto;
      padding: 22px 28px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
    }}
    .brand-title {{
      display: flex;
      align-items: baseline;
      gap: 10px;
      margin: 0;
      font-size: 22px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }}
    .brand-sub {{
      font-size: 12px;
      font-weight: 500;
      letter-spacing: 0.04em;
      color: var(--muted);
      text-transform: none;
    }}
    .header-desc {{
      margin: 4px 0 0;
      font-size: 13.5px;
      color: var(--ink-soft);
    }}
    .badges {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 500;
      border: 1px solid var(--line-strong);
      background: var(--surface);
      color: var(--ink-soft);
    }}
    .badge-dot {{ width: 7px; height: 7px; border-radius: 50%; background: var(--muted); }}
    .badge-live {{ background: var(--emerald-bg); border-color: var(--emerald-line); color: var(--emerald); }}
    .badge-live .badge-dot {{ background: var(--emerald); }}
    .badge-fail {{ background: var(--crimson-bg); border-color: var(--crimson-line); color: var(--crimson); }}
    .badge-fail .badge-dot {{ background: var(--crimson); }}

    /* Tab Navigation */
    .nav-bar {{
      background: var(--card);
      border-bottom: 1px solid var(--line);
      position: sticky;
      top: 0;
      z-index: 20;
    }}
    .nav-inner {{
      max-width: 1120px;
      margin: 0 auto;
      padding: 0 28px;
      display: flex;
      gap: 8px;
      overflow-x: auto;
    }}
    .tab-btn {{
      appearance: none;
      background: transparent;
      border: none;
      border-bottom: 2px solid transparent;
      padding: 14px 16px;
      font-size: 13.5px;
      font-weight: 500;
      color: var(--muted);
      cursor: pointer;
      white-space: nowrap;
      transition: color 0.15s, border-color 0.15s;
    }}
    .tab-btn:hover {{ color: var(--ink); }}
    .tab-btn.active {{
      color: var(--ink);
      border-bottom-color: var(--ink);
      font-weight: 600;
    }}

    /* Container */
    .main {{
      max-width: 1120px;
      margin: 0 auto;
      padding: 32px 28px 64px;
    }}
    .panel {{ display: none; }}
    .panel.active {{ display: block; }}

    .panel-grid {{
      display: grid;
      grid-template-columns: 360px 1fr;
      gap: 28px;
      align-items: start;
    }}
    @media (max-width: 900px) {{
      .panel-grid {{ grid-template-columns: 1fr; }}
    }}

    .card {{
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: var(--radius);
      padding: 26px;
      box-shadow: var(--shadow);
    }}
    .eyebrow {{
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--muted);
      margin-bottom: 6px;
    }}
    .card h2 {{
      margin: 0 0 8px;
      font-size: 19px;
      font-weight: 600;
      letter-spacing: -0.01em;
    }}
    .lead {{
      margin: 0 0 20px;
      font-size: 13.5px;
      color: var(--ink-soft);
    }}

    /* Quick-try Preset Chips */
    .chips-label {{
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      margin-bottom: 8px;
    }}
    .chips {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 20px;
    }}
    .chip {{
      border: 1px solid var(--line-strong);
      background: var(--surface);
      color: var(--ink-soft);
      border-radius: 999px;
      padding: 6px 12px;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
      transition: all 0.15s;
    }}
    .chip:hover {{
      border-color: var(--ink);
      color: var(--ink);
      background: #ffffff;
    }}

    /* Form */
    .field {{ margin-bottom: 14px; }}
    .field label {{
      display: block;
      font-size: 12px;
      font-weight: 500;
      color: var(--ink-soft);
      margin-bottom: 5px;
    }}
    .field select, .field input {{
      width: 100%;
      padding: 10px 12px;
      font-size: 13.5px;
      border: 1px solid var(--line-strong);
      border-radius: 8px;
      background: #fff;
      color: var(--ink);
      outline: none;
      transition: border-color 0.15s;
    }}
    .field select:focus, .field input:focus {{ border-color: var(--ink); }}
    .row-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}

    .btn-primary {{
      width: 100%;
      margin-top: 6px;
      padding: 11px 18px;
      border: none;
      border-radius: 999px;
      background: var(--ink);
      color: #fff;
      font-size: 13.5px;
      font-weight: 600;
      cursor: pointer;
      transition: opacity 0.15s, transform 0.1s;
    }}
    .btn-primary:hover {{ opacity: 0.88; }}
    .btn-primary:active {{ transform: scale(0.99); }}
    .btn-primary:disabled {{ opacity: 0.5; cursor: wait; }}

    .btn-secondary {{
      padding: 9px 16px;
      border-radius: 999px;
      border: 1px solid var(--ink);
      background: #fff;
      color: var(--ink);
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s;
    }}
    .btn-secondary:hover {{ background: var(--ink); color: #fff; }}
    .btn-secondary:disabled {{ opacity: 0.5; cursor: wait; }}

    /* KPI Strip */
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 14px;
      margin-bottom: 20px;
    }}
    @media (max-width: 720px) {{ .kpi-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
    .kpi {{
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 14px 16px;
    }}
    .kpi-label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }}
    .kpi-val {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}

    /* Visual Progress / Liquidity Bar */
    .bar-box {{
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 14px 16px;
      margin-bottom: 20px;
    }}
    .bar-head {{
      display: flex;
      justify-content: space-between;
      font-size: 12px;
      color: var(--ink-soft);
      margin-bottom: 8px;
    }}
    .bar-track {{
      height: 8px;
      border-radius: 999px;
      background: var(--line);
      overflow: hidden;
    }}
    .bar-fill {{
      height: 100%;
      border-radius: 999px;
      background: var(--emerald);
      transition: width 0.35s ease;
    }}

    /* Listing Cards */
    .listing-list {{ display: flex; flex-direction: column; gap: 10px; }}
    .listing-item {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      padding: 14px 16px;
      border: 1px solid var(--line);
      border-radius: 10px;
      background: #fff;
      transition: border-color 0.15s;
    }}
    .listing-item:hover {{ border-color: var(--line-strong); }}
    .listing-title {{
      font-size: 13.5px;
      font-weight: 500;
      text-decoration: none;
      display: block;
      margin-bottom: 4px;
    }}
    .listing-title:hover {{ text-decoration: underline; }}
    .listing-meta {{ font-size: 12px; color: var(--muted); }}
    .listing-right {{ text-align: right; flex-shrink: 0; }}
    .listing-price {{ font-size: 15px; font-weight: 700; }}
    .status-pill {{
      display: inline-block;
      margin-top: 4px;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
    }}
    .st-sale {{ background: var(--emerald-bg); color: var(--emerald); border: 1px solid var(--emerald-line); }}
    .st-sold {{ background: var(--surface); color: var(--muted); border: 1px solid var(--line-strong); }}

    /* Oracle Hero */
    .oracle-hero {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 20px;
      padding: 22px;
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: 10px;
      margin-bottom: 20px;
    }}
    .oracle-price {{ font-size: 32px; font-weight: 700; letter-spacing: -0.02em; }}

    /* Audit Score Bars */
    .miner-row {{
      padding: 16px 18px;
      border: 1px solid var(--line);
      border-radius: 10px;
      margin-bottom: 12px;
      background: #fff;
    }}
    .miner-top {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 10px;
    }}
    .score-track {{
      height: 10px;
      border-radius: 999px;
      background: var(--line);
      overflow: hidden;
      margin-bottom: 8px;
    }}
    .score-fill-good {{ background: var(--emerald); height: 100%; border-radius: 999px; transition: width 0.4s ease; }}
    .score-fill-weak {{ background: var(--amber); height: 100%; border-radius: 999px; transition: width 0.4s ease; }}
    .score-fill-zero {{ background: var(--crimson); height: 100%; border-radius: 999px; width: 0%; }}

    /* Story Cards */
    .story-grid {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 20px;
      margin-top: 28px;
    }}
    @media (max-width: 880px) {{ .story-grid {{ grid-template-columns: 1fr; }} }}
    .story-box {{
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: var(--radius);
      padding: 22px;
    }}
    .story-box h3 {{ margin: 0 0 8px; font-size: 15px; font-weight: 600; }}
    .story-box p {{ margin: 0; font-size: 13px; color: var(--ink-soft); }}

    .empty {{
      padding: 36px 20px;
      text-align: center;
      color: var(--muted);
      font-size: 13.5px;
      border: 1px dashed var(--line-strong);
      border-radius: 10px;
    }}
  </style>
</head>
<body>
  <header class="header">
    <div class="header-inner">
      <div>
        <h1 class="brand-title">Mekke 見っけ <span class="brand-sub">Resale Intelligence Subnet</span></h1>
        <p class="header-desc">One unified second-hand market index &amp; fair-price oracle, verified by Bittensor miners.</p>
      </div>
      <div class="badges">
        <span class="badge {mode_class}"><span class="badge-dot"></span>{html.escape(mode_label)}</span>
        <span class="badge"><span class="badge-dot"></span>{html.escape(routing_text)}</span>
        <span id="audit-badge" class="badge"><span class="badge-dot"></span>Audit: checking…</span>
      </div>
    </div>
  </header>

  <nav class="nav-bar" aria-label="Workspace Tabs">
    <div class="nav-inner">
      <button class="tab-btn active" data-tab="tab-search">01 · Brand Liquidity</button>
      <button class="tab-btn" data-tab="tab-oracle">02 · Fair-Price Oracle</button>
      <button class="tab-btn" data-tab="tab-audit">03 · Bittensor Audit &amp; Vision</button>
    </div>
  </nav>

  <main class="main">
    <!-- TAB 1: BRAND LIQUIDITY -->
    <section id="tab-search" class="panel active">
      <div class="panel-grid">
        <div class="card">
          <div class="eyebrow">Task 1 · Verified Collection</div>
          <h2>Explore Brand Liquidity</h2>
          <p class="lead">Query live or mock Mercari Japan inventory. Miners are penalized to 0.0 if any URL, brand, or price fails verification.</p>

          <div class="chips-label">Quick Presets</div>
          <div class="chips">
            <button type="button" class="chip" onclick="presetSearch('Comme des Garcons', '')">CdG · All</button>
            <button type="button" class="chip" onclick="presetSearch('Kapital', 'Outerwear')">Kapital · Outerwear</button>
            <button type="button" class="chip" onclick="presetSearch('Visvim', 'Outerwear')">Visvim · Outerwear</button>
            <button type="button" class="chip" onclick="presetSearch('Needles', 'Bottoms')">Needles · Bottoms</button>
            <button type="button" class="chip" onclick="presetSearch('Yohji Yamamoto', '')">Yohji · All</button>
          </div>

          <div class="field">
            <label for="search-brand">Designer Brand</label>
            <select id="search-brand">{brand_opts}</select>
          </div>
          <div class="row-2">
            <div class="field">
              <label for="search-category">Category</label>
              <select id="search-category">
                <option value="">All categories</option>
                {cat_opts}
              </select>
            </div>
            <div class="field">
              <label for="search-limit">Max Results</label>
              <input id="search-limit" type="number" min="1" max="50" value="8" />
            </div>
          </div>
          <button id="btn-search" class="btn-primary" type="button" onclick="runSearch()">Fetch Verified Listings</button>
        </div>

        <div class="card">
          <div id="search-results">
            <div class="empty">Loading initial brand liquidity…</div>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 2: FAIR-PRICE ORACLE -->
    <section id="tab-oracle" class="panel">
      <div class="panel-grid">
        <div class="card">
          <div class="eyebrow">Task 2 · Fair-Price Oracle</div>
          <h2>Estimate Resale Value</h2>
          <p class="lead">Select structured item criteria—no full title required. Miners compete on price accuracy against real sold items.</p>

          <div class="chips-label">Quick Presets</div>
          <div class="chips">
            <button type="button" class="chip" onclick="presetEst('Comme des Garcons', 'Outerwear', 'good', 'M')">CdG Jacket · M</button>
            <button type="button" class="chip" onclick="presetEst('Kapital', 'Bottoms', 'good', 'W32')">Kapital Denim · W32</button>
            <button type="button" class="chip" onclick="presetEst('Visvim', 'Outerwear', 'like_new', '2')">Visvim Coat · Size 2</button>
          </div>

          <div class="row-2">
            <div class="field">
              <label for="est-brand">Designer Brand</label>
              <select id="est-brand">{brand_opts}</select>
            </div>
            <div class="field">
              <label for="est-category">Category</label>
              <select id="est-category">{est_cat_opts}</select>
            </div>
          </div>
          <div class="row-2">
            <div class="field">
              <label for="est-condition">Condition</label>
              <select id="est-condition">{cond_opts}</select>
            </div>
            <div class="field">
              <label for="est-size">Size (optional)</label>
              <input id="est-size" type="text" value="M" placeholder="M, L, 2, W32" />
            </div>
          </div>
          <div class="field">
            <label for="est-title">Title / Notes (optional)</label>
            <input id="est-title" type="text" value="" placeholder="Auto-generated if left blank" />
          </div>
          <button id="btn-est" class="btn-primary" type="button" onclick="runEstimate()">Predict Fair Price (JPY)</button>
        </div>

        <div class="card">
          <div id="est-results">
            <div class="empty">Choose criteria on the left or click a quick preset to run the oracle.</div>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 3: BITTENSOR AUDIT & VISION -->
    <section id="tab-audit" class="panel">
      <div class="card">
        <div style="display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:16px; margin-bottom:20px;">
          <div>
            <div class="eyebrow">Incentive Proof &amp; Deterministic Audit</div>
            <h2 style="margin-bottom:4px;">Live 4-Miner Competition &amp; Zero-Mismatch Replay</h2>
            <p class="lead" style="margin:0;">Every round assigns unique per-miner challenges (blocking copycats) and replays scores via <code>rescore.py</code>.</p>
          </div>
          <button id="btn-run-round" class="btn-secondary" type="button" onclick="runFreshRound()">Run Fresh Demo Round</button>
        </div>
        <div id="audit-body"><div class="empty">Loading audit state…</div></div>
      </div>

      <div class="story-grid">
        <div class="story-box">
          <div class="eyebrow">01 · Origin</div>
          <h3>Why I Built This (Mekke.co)</h3>
          <p>Second-hand buyers waste hours jumping between Mercari, Vinted, Grailed, and Yahoo Auctions. Mekke aggregates fragmented resale markets into one verified index with real sold-price transparency.</p>
        </div>
        <div class="story-box">
          <div class="eyebrow">02 · Bittensor Edge</div>
          <h3>Why Decentralized Miners?</h3>
          <p>Centralized scrapers get IP-blocked and cannot scale across every language and brand taxonomy. Bittensor pays honest, geo-distributed miners TAO while validators spot-check claims and slash liars to <code>0.0</code>.</p>
        </div>
        <div class="story-box">
          <div class="eyebrow">03 · Expansion</div>
          <h3>Beyond Fashion</h3>
          <p>Mercari fashion is our proving ground. The same verified liquidity + price oracle generalizes to <strong>watches, automobiles, and real estate</strong>—giving primary-market brands &amp; OEMs real-time secondary demand signals.</p>
        </div>
      </div>
    </section>
  </main>

  <script>
    const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
    const fmtYen = (n) => (n === null || n === undefined) ? "—" : `¥${{Number(n).toLocaleString("en-US")}}`;

    document.querySelectorAll(".tab-btn").forEach((btn) => {{
      btn.addEventListener("click", () => {{
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
        btn.classList.add("active");
        document.getElementById(btn.dataset.tab).classList.add("active");
      }});
    }});

    function presetSearch(brand, cat) {{
      document.getElementById("search-brand").value = brand;
      document.getElementById("search-category").value = cat;
      runSearch();
    }}

    function presetEst(brand, cat, cond, size) {{
      document.getElementById("est-brand").value = brand;
      document.getElementById("est-category").value = cat;
      document.getElementById("est-condition").value = cond;
      document.getElementById("est-size").value = size;
      document.getElementById("est-title").value = "";
      runEstimate();
    }}

    async function runSearch() {{
      const btn = document.getElementById("btn-search");
      const out = document.getElementById("search-results");
      btn.disabled = true;
      btn.textContent = "Fetching…";
      try {{
        const res = await fetch("/resale/search", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            brand: document.getElementById("search-brand").value,
            category: document.getElementById("search-category").value || null,
            limit: Number(document.getElementById("search-limit").value || 8)
          }})
        }});
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || `HTTP ${{res.status}}`);
        const m = d.metrics || {{}};
        const soldPct = Math.round((m.sell_through_ratio || 0) * 100);
        const itemsHtml = (d.listings || []).map((it) => `
          <div class="listing-item">
            <div>
              <a class="listing-title" href="${{esc(it.url)}}" target="_blank" rel="noopener">${{esc(it.title)}}</a>
              <div class="listing-meta">${{esc(it.brand)}} · ${{esc(it.category)}} · ${{esc(it.condition)}} · <span class="mono">${{esc(it.item_id)}}</span></div>
            </div>
            <div class="listing-right">
              <div class="listing-price">${{fmtYen(it.price_jpy)}}</div>
              <span class="status-pill ${{it.status === "on_sale" ? "st-sale" : "st-sold"}}">${{it.status === "on_sale" ? "ON SALE" : "SOLD"}}</span>
            </div>
          </div>
        `).join("");

        out.innerHTML = `
          <div class="kpi-grid">
            <div class="kpi"><div class="kpi-label">Listings</div><div class="kpi-val">${{m.total_listings ?? 0}}</div></div>
            <div class="kpi"><div class="kpi-label">Median Price</div><div class="kpi-val">${{fmtYen(m.median_price_jpy)}}</div></div>
            <div class="kpi"><div class="kpi-label">Sell-Through</div><div class="kpi-val">${{soldPct}}%</div></div>
            <div class="kpi"><div class="kpi-label">Range</div><div class="kpi-val" style="font-size:14px;">${{fmtYen(m.min_price_jpy)}} – ${{fmtYen(m.max_price_jpy)}}</div></div>
          </div>
          <div class="bar-box">
            <div class="bar-head"><span>Market Liquidity (${{m.sold_count ?? 0}} sold / ${{m.on_sale_count ?? 0}} active)</span><span class="mono">${{esc(d.source)}}</span></div>
            <div class="bar-track"><div class="bar-fill" style="width:${{soldPct}}%"></div></div>
          </div>
          ${{itemsHtml ? `<div class="listing-list">${{itemsHtml}}</div>` : `<div class="empty">No matching listings found for this filter.</div>`}}
        `;
      }} catch (err) {{
        out.innerHTML = `<div class="empty">Search error: ${{esc(err.message)}}</div>`;
      }} finally {{
        btn.disabled = false;
        btn.textContent = "Fetch Verified Listings";
      }}
    }}

    async function runEstimate() {{
      const btn = document.getElementById("btn-est");
      const out = document.getElementById("est-results");
      btn.disabled = true;
      btn.textContent = "Estimating…";
      try {{
        const titleVal = document.getElementById("est-title").value.trim();
        const sizeVal = document.getElementById("est-size").value.trim();
        const res = await fetch("/resale/estimate", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            title: titleVal || null,
            brand: document.getElementById("est-brand").value,
            category: document.getElementById("est-category").value,
            condition: document.getElementById("est-condition").value,
            size: sizeVal || null
          }})
        }});
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || `HTTP ${{res.status}}`);
        const confPct = Math.round((d.confidence || 0) * 100);
        const compsHtml = (d.comparables || []).map((it) => `
          <div class="listing-item">
            <div>
              <a class="listing-title" href="${{esc(it.url)}}" target="_blank" rel="noopener">${{esc(it.title)}}</a>
              <div class="listing-meta">${{esc(it.category)}} · ${{esc(it.condition)}}</div>
            </div>
            <div class="listing-right">
              <div class="listing-price">${{fmtYen(it.price_jpy)}}</div>
              <span class="status-pill ${{it.status === "on_sale" ? "st-sale" : "st-sold"}}">${{it.status === "on_sale" ? "ON SALE" : "SOLD"}}</span>
            </div>
          </div>
        `).join("");

        out.innerHTML = `
          <div class="oracle-hero">
            <div>
              <div class="eyebrow">Predicted Fair Resale Price</div>
              <div class="oracle-price">${{fmtYen(d.predicted_price_jpy)}}</div>
              <div class="listing-meta" style="margin-top:4px;">Item: <strong>${{esc(d.synthesized_title)}}</strong> · Method: <span class="mono">${{esc(d.pricing_method)}}</span></div>
            </div>
            <div style="min-width:170px;">
              <div class="bar-head"><span>Confidence</span><strong>${{confPct}}%</strong></div>
              <div class="bar-track"><div class="bar-fill" style="width:${{confPct}}%"></div></div>
              <div class="listing-meta" style="margin-top:6px;">${{d.comparable_count ?? 0}} comparables · <span class="mono">${{esc(d.source)}}</span></div>
            </div>
          </div>
          ${{compsHtml ? `<div class="chips-label">Comparable Listings Used</div><div class="listing-list">${{compsHtml}}</div>` : `<div class="empty">No comparables found; brand prior used.</div>`}}
        `;
      }} catch (err) {{
        out.innerHTML = `<div class="empty">Estimate error: ${{esc(err.message)}}</div>`;
      }} finally {{
        btn.disabled = false;
        btn.textContent = "Predict Fair Price (JPY)";
      }}
    }}

    function renderAudit(d) {{
      const badge = document.getElementById("audit-badge");
      const body = document.getElementById("audit-body");
      if (!d.found) {{
        badge.className = "badge";
        badge.innerHTML = `<span class="badge-dot"></span>Audit: no logs yet`;
        body.innerHTML = `<div class="empty">${{esc(d.message)}} Click <strong>Run Fresh Demo Round</strong> above to generate one now.</div>`;
        return;
      }}
      const ok = d.mismatches === 0;
      badge.className = `badge ${{ok ? "badge-live" : "badge-fail"}}`;
      badge.innerHTML = `<span class="badge-dot"></span>Audit: ${{d.mismatches}} mismatches`;
      const miners = (d.latest_round && d.latest_round.miners) || [];
      const rows = miners.map((m) => {{
        const pct = Math.round((m.score || 0) * 100);
        const wPct = Math.round((m.weight || 0) * 100);
        const barCls = !m.passed_gates || m.score === 0 ? "score-fill-zero" : (m.score >= 0.7 ? "score-fill-good" : "score-fill-weak");
        const gateText = m.passed_gates ? "PASSED ALL GATES" : `SLASHED (${{m.gate_failure_reason || "gate_failed"}})`;
        return `
          <div class="miner-row">
            <div class="miner-top">
              <div><strong>UID ${{esc(m.uid ?? "-")}}</strong> · <span class="mono">${{esc(m.url)}}</span> · Brand: <strong>${{esc(m.query_brand)}}</strong></div>
              <div><strong>${{(m.score ?? 0).toFixed(3)}}</strong> score · <strong>${{wPct}}%</strong> weight</div>
            </div>
            <div class="score-track"><div class="${{barCls}}" style="width:${{pct}}%"></div></div>
            <div class="listing-meta">Task 1: ${{(m.task1_score ?? 0).toFixed(2)}} · Task 2: ${{(m.task2_score ?? 0).toFixed(2)}} · Latency: ${{m.latency_ms !== null && m.latency_ms !== undefined ? `${{m.latency_ms.toFixed(1)}} ms` : "—"}} · <strong>${{esc(gateText)}}</strong></div>
          </div>
        `;
      }}).join("");

      body.innerHTML = `
        <div class="kpi-grid">
          <div class="kpi"><div class="kpi-label">Replay Mismatches</div><div class="kpi-val">${{d.mismatches}}</div></div>
          <div class="kpi"><div class="kpi-label">Rounds Logged</div><div class="kpi-val">${{d.rounds}}</div></div>
          <div class="kpi"><div class="kpi-label">Evaluations</div><div class="kpi-val">${{d.miner_evals}}</div></div>
          <div class="kpi"><div class="kpi-label">Log File</div><div class="kpi-val mono" style="font-size:12px;word-break:break-all;">${{esc(d.file)}}</div></div>
        </div>
        ${{rows}}
      `;
    }}

    async function loadAudit() {{
      try {{
        const res = await fetch("/audit/latest");
        renderAudit(await res.json());
      }} catch (err) {{
        document.getElementById("audit-body").innerHTML = `<div class="empty">Audit error: ${{esc(err.message)}}</div>`;
      }}
    }}

    async function runFreshRound() {{
      const btn = document.getElementById("btn-run-round");
      btn.disabled = true;
      btn.textContent = "Running 4-Miner Round…";
      try {{
        const res = await fetch("/audit/run", {{ method: "POST" }});
        renderAudit(await res.json());
      }} catch (err) {{
        document.getElementById("audit-body").innerHTML = `<div class="empty">Round error: ${{esc(err.message)}}</div>`;
      }} finally {{
        btn.disabled = false;
        btn.textContent = "Run Fresh Demo Round";
      }}
    }}

    runSearch();
    loadAudit();
  </script>
</body>
</html>"""
