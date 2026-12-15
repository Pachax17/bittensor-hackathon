"""Mekke.co-inspired interactive 72h Forecast, Baseline & Bittensor Audit Console."""

from __future__ import annotations

import html


def _origin_badge_info(data_origin: str, offline_mode: bool) -> tuple[str, str]:
    """Return (label, css_class) for honest data_origin disclosure."""
    if data_origin == "neon_production":
        return "Neon Production History", "badge-live"
    if data_origin == "prospective_live":
        return "Prospective Live", "badge-live"
    if data_origin == "live_mercari" and not offline_mode:
        return "Live Mercari Japan", "badge-live"
    return "Synthetic Simulation (Offline)", "badge-warn"


def render_dashboard_html(
    offline_mode: bool,
    miner_count: int,
    categories: list[str],
    brands: list[str],
    conditions: list[tuple[str, str]],
    data_origin: str = "synthetic_simulation",
) -> str:
    """Render the spacious, interactive Mekke.co-inspired 72h Forecast & Audit UI."""
    origin_label, origin_class = _origin_badge_info(data_origin, offline_mode)
    routing_text = (
        f"{miner_count} subnet miner{'s' if miner_count != 1 else ''} connected"
        if miner_count > 0
        else "Local calibration + baseline mode"
    )

    brand_opts = "\n".join(
        f'<option value="{html.escape(b)}">{html.escape(b)}</option>'
        for b in brands
    )
    brand_chips = "\n            ".join(
        f'<button type="button" class="chip" onclick="presetSearch(\'{html.escape(b, quote=True)}\', \'\')">{html.escape(b)}</button>'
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
  <title>Mekke 見っけ — 72h Resale Forecast Subnet</title>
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
    .badge-warn {{ background: var(--amber-bg); border-color: var(--amber-line); color: var(--amber); }}
    .badge-warn .badge-dot {{ background: var(--amber); }}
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
    .st-warn {{ background: var(--amber-bg); color: var(--amber); border: 1px solid var(--amber-line); }}
    .st-fail {{ background: var(--crimson-bg); color: var(--crimson); border: 1px solid var(--crimson-line); }}

    /* Tab 2 Dual Forecast Hero */
    .forecast-hero-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 16px;
      margin-bottom: 18px;
    }}
    @media (max-width: 720px) {{ .forecast-hero-grid {{ grid-template-columns: 1fr; }} }}
    .forecast-box {{
      padding: 20px;
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: 10px;
    }}
    .oracle-price {{ font-size: 32px; font-weight: 700; letter-spacing: -0.02em; margin: 4px 0; }}
    .vs-baseline {{
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--line);
      font-size: 12px;
      color: var(--ink-soft);
      display: flex;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }}

    /* Baseline table */
    .brand-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 12.5px;
    }}
    .brand-table th {{
      text-align: left;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      padding: 8px 10px;
      border-bottom: 1px solid var(--line);
    }}
    .brand-table td {{
      padding: 9px 10px;
      border-bottom: 1px solid var(--line);
    }}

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
        <h1 class="brand-title">Mekke 見っけ <span class="brand-sub">72h Resale Forecast Subnet</span></h1>
        <p class="header-desc">Predicting what sells within 72 hours on the secondhand market—and at what clearing price—verified via Commit-Reveal against PublicBaseline.</p>
      </div>
      <div class="badges">
        <span id="origin-badge" class="badge {origin_class}"><span class="badge-dot"></span>{html.escape(origin_label)}</span>
        <span class="badge"><span class="badge-dot"></span>{html.escape(routing_text)}</span>
        <span id="audit-badge" class="badge"><span class="badge-dot"></span>Audit: checking…</span>
      </div>
    </div>
  </header>

  <nav class="nav-bar" aria-label="Workspace Tabs">
    <div class="nav-inner">
      <button class="tab-btn active" data-tab="tab-search">01 · Brand Liquidity &amp; Baseline</button>
      <button class="tab-btn" data-tab="tab-oracle">02 · Prix juste &amp; Part vite (72h)</button>
      <button class="tab-btn" data-tab="tab-audit">03 · Commit-Reveal 72h &amp; Audit</button>
      <button class="tab-btn" data-tab="tab-status">04 · NetUID 722 Status</button>
    </div>
  </nav>

  <main class="main">
    <!-- TAB 1: BRAND LIQUIDITY & PUBLIC BASELINE -->
    <section id="tab-search" class="panel active">
      <div class="panel-grid">
        <div class="card">
          <div class="eyebrow">Market Feed &amp; Historical Calibration</div>
          <h2>Explore Brand Liquidity</h2>
          <p class="lead">Inspect Mercari Japan listings alongside empirical 72-hour sell-through baselines calibrated from resolved lifecycle data.</p>

          <div class="chips-label">Mekke.co 12 Real Brands</div>
          <div class="chips">
            {brand_chips}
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
              <input id="search-limit" type="number" min="1" max="500" value="50" />
            </div>
          </div>
          <button id="btn-search" class="btn-primary" type="button" onclick="runSearch()">Fetch Market Listings</button>
        </div>

        <div style="display:flex; flex-direction:column; gap:20px;">
          <div class="card">
            <div id="search-results">
              <div class="empty">Loading initial brand liquidity…</div>
            </div>
          </div>
          <div class="card">
            <div class="eyebrow">PublicBaseline &amp; CohortStore Stats</div>
            <h2 style="margin-bottom:6px;">Empirical Reference Benchmark</h2>
            <p class="lead">Miners must beat this Laplace-smoothed historical baseline to earn rewards.</p>
            <div id="baseline-stats-box"><div class="empty">Loading baseline statistics…</div></div>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 2: PRIX JUSTE & PART VITE (72H FORECAST) -->
    <section id="tab-oracle" class="panel">
      <div class="panel-grid">
        <div class="card">
          <div class="eyebrow">Mekke.co Product Signal · 72h Forecast</div>
          <h2>Prix juste &amp; Part vite</h2>
          <p class="lead">Estimate an item's clearing price (<strong>Prix juste ¥</strong>) and 72-hour sale probability (<strong>Part vite</strong>) compared directly to the <strong>Baseline Publique</strong>.</p>

          <div class="chips-label">Quick Presets</div>
          <div class="chips">
            <button type="button" class="chip" onclick="presetEst('Comme des Garcons', 'Outerwear', 'good', 'M', '28000')">CdG Jacket · ¥28,000</button>
            <button type="button" class="chip" onclick="presetEst('Undercover', 'Outerwear', 'like_new', '2', '42000')">Undercover · ¥42,000</button>
            <button type="button" class="chip" onclick="presetEst('Kapital', 'Bottoms', 'good', 'W32', '24000')">Kapital Denim · ¥24,000</button>
            <button type="button" class="chip" onclick="presetEst('Yohji Yamamoto', 'Outerwear', 'good', '3', '54000')">Yohji Coat · ¥54,000</button>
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
          <div class="row-2">
            <div class="field">
              <label for="est-listed-price">Listed Price ¥ (optional)</label>
              <input id="est-listed-price" type="number" min="100" step="100" value="28000" placeholder="e.g. 28000" />
            </div>
            <div class="field">
              <label for="est-title">Title / Notes (optional)</label>
              <input id="est-title" type="text" value="" placeholder="Auto-generated if blank" />
            </div>
          </div>
          <button id="btn-est" class="btn-primary" type="button" onclick="runEstimate()">Predict Prix juste &amp; 72h Velocity</button>
        </div>

        <div class="card">
          <div id="est-results">
            <div class="empty">Choose criteria on the left or click a quick preset to forecast <strong>Prix juste (¥)</strong> and <strong>Part vite (% vente sous 72 h)</strong>.</div>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 3: COMMIT-REVEAL 72H & AUDIT -->
    <section id="tab-audit" class="panel">
      <div class="card">
        <div style="display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:16px; margin-bottom:20px;">
          <div>
            <div class="eyebrow">Incentive Proof · Commit-Reveal 72h + Beat-the-Baseline V2.1</div>
            <h2 style="margin-bottom:4px;">5-Miner Competition &amp; Zero-Mismatch Replay</h2>
            <p class="lead" style="margin:0;">All 5 miners (<code>honest</code>, <code>tabular</code>, <code>baseline</code>, <code>jitter_copycat</code>, <code>liar</code>) commit salted SHA-256 predictions on a 200-item cohort. Lazy baselines, near-duplicate copycats, and tampered reveals score <code>0.0</code>, verified deterministically via <code>rescore.py</code>.</p>
          </div>
          <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
            <span id="audit-origin-badge" class="badge {origin_class}"><span class="badge-dot"></span>{html.escape(origin_label)}</span>
            <button id="btn-run-round" class="btn-secondary" type="button" onclick="runFreshRound()">Run Fresh V2 Round</button>
          </div>
        </div>
        <div id="audit-body"><div class="empty">Loading audit state…</div></div>
      </div>

      <div class="story-grid">
        <div class="story-box">
          <div class="eyebrow">01 · Origin (Mekke.co)</div>
          <h3>Pre-Existing Product, New Predictive Layer</h3>
          <p><strong>Mekke.co</strong> aggregates Japanese secondhand fashion and maintains historical <code>listing_lifecycle</code> snapshots in Neon Postgres. Read-only calibration turns that history into our transparent <code>PublicBaseline</code>.</p>
        </div>
        <div class="story-box">
          <div class="eyebrow">02 · Bittensor Edge</div>
          <h3>Paid to Predict, Not to Scrape</h3>
          <p><strong>We do not pay miners to scrape.</strong> Anyone can run a scraper; Bittensor rewards open model competition on <strong>72-hour sale probabilities &amp; clearing prices</strong>—paying <strong>only</strong> miners who strictly beat <code>PublicBaseline</code> on sealed SHA-256 commits.</p>
        </div>
        <div class="story-box">
          <div class="eyebrow">03 · Audit &amp; Expansion</div>
          <h3>0 Mismatches &amp; Multi-Asset Ready</h3>
          <p>Every <code>forecast_v2</code> round is replayed by <code>rescore.py</code> with <code>0 mismatches</code>. The exact same <code>ForecastChallenge</code> / <code>ItemOutcome</code> loop generalizes to luxury watches, automotive depreciation, and real estate.</p>
        </div>
      </div>
    </section>
    <!-- TAB 4: NETUID 722 STATUS -->
    <section id="tab-status" class="panel">
      <div class="card">
        <div style="display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:16px; margin-bottom:20px;">
          <div>
            <div class="eyebrow">Bittensor Testnet · NetUID 722 &amp; Corpus Telemetry</div>
            <h2 style="margin-bottom:4px;">On-Chain Registration, SetWeights &amp; Neon 80/20 Split</h2>
            <p class="lead" style="margin:0;">Read-only verification of NetUID 722 subnet status, latest on-chain <code>SetWeights</code> extrinsic, Neon lifecycle corpus split, and 5-miner benchmark logs.</p>
          </div>
          <div style="display:flex; align-items:center; gap:10px;">
            <button id="btn-refresh-status" class="btn-secondary" type="button" onclick="loadNetworkStatus()">Refresh Network Status</button>
          </div>
        </div>
        <div id="network-status-body"><div class="empty">Loading NetUID 722 status…</div></div>
      </div>
    </section>
  </main>

  <script>
    const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
    const fmtYen = (n) => (n === null || n === undefined) ? "—" : `¥${{Number(n).toLocaleString("en-US")}}`;
    const fmtPct = (p, digits = 1) => (p === null || p === undefined) ? "—" : `${{(Number(p) * 100).toFixed(digits)}}%`;
    const fmtSkill = (v) => (v === null || v === undefined) ? "—" : `${{Number(v) >= 0 ? "+" : ""}}${{(Number(v) * 100).toFixed(1)}}%`;

    function originDisplay(origin) {{
      if (origin === "neon_production") return {{ label: "Neon Production History", cls: "badge-live", pillCls: "st-sale" }};
      if (origin === "prospective_live") return {{ label: "Prospective Live", cls: "badge-live", pillCls: "st-sale" }};
      if (origin === "live_mercari") return {{ label: "Live Mercari Japan", cls: "badge-live", pillCls: "st-sale" }};
      return {{ label: "Synthetic Simulation (Offline)", cls: "badge-warn", pillCls: "st-warn" }};
    }}

    function updateOriginBadges(origin) {{
      const info = originDisplay(origin);
      ["origin-badge", "audit-origin-badge"].forEach((id) => {{
        const el = document.getElementById(id);
        if (el) {{
          el.className = `badge ${{info.cls}}`;
          el.innerHTML = `<span class="badge-dot"></span>${{esc(info.label)}}`;
        }}
      }});
    }}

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

    function presetEst(brand, cat, cond, size, listedPrice) {{
      document.getElementById("est-brand").value = brand;
      document.getElementById("est-category").value = cat;
      document.getElementById("est-condition").value = cond;
      document.getElementById("est-size").value = size;
      document.getElementById("est-listed-price").value = listedPrice || "";
      document.getElementById("est-title").value = "";
      runEstimate();
    }}

    async function loadBaselineStats() {{
      const box = document.getElementById("baseline-stats-box");
      try {{
        const res = await fetch("/baseline/stats");
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || `HTTP ${{res.status}}`);
        updateOriginBadges(d.data_origin);
        const h = d.history || {{}};
        const rows = (d.top_brands || []).slice(0, 6).map((b) => `
          <tr>
            <td><strong>${{esc(b.brand)}}</strong></td>
            <td>${{fmtPct(b.sale_rate_72h)}}</td>
            <td>${{fmtYen(b.median_price_jpy)}}</td>
            <td>${{b.sold_72h}} / ${{b.total}}</td>
          </tr>
        `).join("");

        box.innerHTML = `
          <div class="kpi-grid">
            <div class="kpi"><div class="kpi-label">Neon History</div><div class="kpi-val">${{h.neon_production_items ?? 0}}</div></div>
            <div class="kpi"><div class="kpi-label">Synthetic Items</div><div class="kpi-val">${{h.synthetic_items ?? 0}}</div></div>
            <div class="kpi"><div class="kpi-label">Global 72h Rate</div><div class="kpi-val">${{fmtPct(d.global_sale_rate_72h)}}</div></div>
            <div class="kpi"><div class="kpi-label">Global Median</div><div class="kpi-val">${{fmtYen(d.global_median_price_jpy)}}</div></div>
          </div>
          ${{rows ? `
            <table class="brand-table">
              <thead><tr><th>Brand</th><th>72h Sell Rate</th><th>Median Price</th><th>Sample (Sold/Total)</th></tr></thead>
              <tbody>${{rows}}</tbody>
            </table>
          ` : `<div class="empty">No brand buckets available.</div>`}}
        `;
      }} catch (err) {{
        box.innerHTML = `<div class="empty">Baseline stats error: ${{esc(err.message)}}</div>`;
      }}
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
            limit: Number(document.getElementById("search-limit").value || 50)
          }})
        }});
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || `HTTP ${{res.status}}`);
        const m = d.metrics || {{}};
        const soldPct = Math.round((m.sell_through_ratio || 0) * 100);
        const shownCount = (d.listings || []).length;
        const priceSplits = (m.median_sold_price_jpy || m.median_listed_price_jpy)
          ? ` · Sold med ${{fmtYen(m.median_sold_price_jpy)}} / Listed med ${{fmtYen(m.median_listed_price_jpy)}}`
          : "";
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
            <div class="kpi"><div class="kpi-label">Corpus Matches</div><div class="kpi-val">${{Number(m.total_listings ?? 0).toLocaleString("en-US")}}</div></div>
            <div class="kpi"><div class="kpi-label">Median Price</div><div class="kpi-val">${{fmtYen(m.median_price_jpy)}}</div></div>
            <div class="kpi"><div class="kpi-label">72h Sold Rate</div><div class="kpi-val">${{soldPct}}%</div></div>
            <div class="kpi"><div class="kpi-label">Showing Recent</div><div class="kpi-val">${{shownCount}}</div></div>
          </div>
          <div class="bar-box">
            <div class="bar-head"><span>Corpus Liquidity (${{Number(m.sold_count ?? 0).toLocaleString("en-US")}} sold / ${{Number(m.on_sale_count ?? 0).toLocaleString("en-US")}} active${{priceSplits}})</span><span class="mono">${{esc(d.source)}}</span></div>
            <div class="bar-track"><div class="bar-fill" style="width:${{soldPct}}%"></div></div>
          </div>
          ${{itemsHtml ? `<div class="listing-list">${{itemsHtml}}</div>` : `<div class="empty">No matching listings found for this filter.</div>`}}
        `;
      }} catch (err) {{
        out.innerHTML = `<div class="empty">Search error: ${{esc(err.message)}}</div>`;
      }} finally {{
        btn.disabled = false;
        btn.textContent = "Fetch Market Listings";
      }}
    }}

    async function runEstimate() {{
      const btn = document.getElementById("btn-est");
      const out = document.getElementById("est-results");
      btn.disabled = true;
      btn.textContent = "Forecasting…";
      try {{
        const titleVal = document.getElementById("est-title").value.trim();
        const sizeVal = document.getElementById("est-size").value.trim();
        const priceRaw = document.getElementById("est-listed-price").value.trim();
        const payload = {{
          title: titleVal || null,
          brand: document.getElementById("est-brand").value,
          category: document.getElementById("est-category").value,
          condition: document.getElementById("est-condition").value,
          size: sizeVal || null
        }};
        if (priceRaw && Number(priceRaw) > 0) {{
          payload.listed_price_jpy = Number(priceRaw);
        }}
        const res = await fetch("/resale/predict", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(payload)
        }});
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || `HTTP ${{res.status}}`);

        const fairPrice = d.fair_price_jpy ?? d.predicted_price_jpy;
        const basePrice = d.baseline_price_jpy;
        const probPct = Math.round((d.sale_prob_72h || 0) * 100);
        const baseProbPct = Math.round((d.baseline_sale_prob_72h || 0) * 100);
        const deltaPts = ((d.sale_prob_72h - d.baseline_sale_prob_72h) * 100).toFixed(1);
        const deltaLabel = Number(deltaPts) >= 0 ? `+${{deltaPts}} pts vs Baseline` : `${{deltaPts}} pts vs Baseline`;
        const originInfo = originDisplay(d.data_origin);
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
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:14px;">
            <div class="listing-meta">Item: <strong>${{esc(d.synthesized_title)}}</strong> · Method: <span class="mono">${{esc(d.pricing_method)}}</span></div>
            <span class="status-pill ${{originInfo.pillCls}}">${{esc(originInfo.label)}}</span>
          </div>

          <div class="forecast-hero-grid">
            <div class="forecast-box">
              <div class="eyebrow">Prix juste (¥) · Fair Clearing Price</div>
              <div class="oracle-price">${{fmtYen(fairPrice)}}</div>
              <div class="listing-meta">Confidence ${{confPct}}% (${{d.comparable_count ?? 0}} comparables)</div>
              <div class="vs-baseline">
                <span>Baseline Publique: <strong>${{fmtYen(basePrice)}}</strong></span>
                <span class="mono">${{esc(d.source)}}</span>
              </div>
            </div>

            <div class="forecast-box">
              <div class="eyebrow">Part vite (% vente sous 72 h)</div>
              <div style="display:flex; align-items:center; gap:12px; flex-wrap:wrap;">
                <div class="oracle-price">${{fmtPct(d.sale_prob_72h)}}</div>
                <span class="status-pill ${{d.sells_fast ? "st-sale" : "st-sold"}}">${{d.sells_fast ? "PART VITE · Sells Fast" : "Standard Velocity"}}</span>
              </div>
              <div class="bar-track" style="margin-top:8px;"><div class="bar-fill" style="width:${{probPct}}%"></div></div>
              <div class="vs-baseline">
                <span>Baseline Publique: <strong>${{baseProbPct}}%</strong></span>
                <span><strong>${{esc(deltaLabel)}}</strong></span>
              </div>
            </div>
          </div>

          ${{compsHtml ? `<div class="chips-label">Comparable Listings Used</div><div class="listing-list">${{compsHtml}}</div>` : `<div class="empty">No comparables found; brand prior used.</div>`}}
        `;
      }} catch (err) {{
        out.innerHTML = `<div class="empty">Forecast error: ${{esc(err.message)}}</div>`;
      }} finally {{
        btn.disabled = false;
        btn.textContent = "Predict Prix juste & 72h Velocity";
      }}
    }}

    function renderAudit(d) {{
      const badge = document.getElementById("audit-badge");
      const body = document.getElementById("audit-body");
      if (!d.found) {{
        badge.className = "badge";
        badge.innerHTML = `<span class="badge-dot"></span>Audit: no logs yet`;
        body.innerHTML = `<div class="empty">${{esc(d.message)}} Click <strong>Run Fresh V2 Round</strong> above to execute a Commit-Reveal 72h round now.</div>`;
        return;
      }}

      const ok = d.mismatches === 0;
      badge.className = `badge ${{ok ? "badge-live" : "badge-fail"}}`;
      badge.innerHTML = `<span class="badge-dot"></span>Audit: ${{d.mismatches}} mismatches`;

      const round = d.latest_round || {{}};
      const schemaVer = d.schema_version || round.schema_version || "v1";
      const dataOrigin = d.data_origin || round.data_origin || "synthetic_simulation";
      updateOriginBadges(dataOrigin);
      const originInfo = originDisplay(dataOrigin);
      const miners = round.miners || [];

      const rows = miners.map((m) => {{
        const pct = Math.round((m.score || 0) * 100);
        const wPct = Math.round((m.weight || 0) * 100);
        const barCls = !m.passed_gates || m.score === 0 ? "score-fill-zero" : (m.score >= 0.35 ? "score-fill-good" : "score-fill-weak");

        if (schemaVer === "forecast_v2") {{
          const hk = m.miner_hotkey || m.url || "-";
          const shortHk = hk.length > 18 ? `${{hk.slice(0, 8)}}…${{hk.slice(-6)}}` : hk;
          const modeLabel = (m.mode || "miner").toUpperCase();
          const beatBadge = m.beat_baseline
            ? `<span class="status-pill st-sale">BEAT BASELINE</span>`
            : `<span class="status-pill st-fail">0.0 (${{esc(m.gate_failure_reason || "gate_failed")}})</span>`;
          const commitText = m.commitment_verified === true
            ? "Commit Verified"
            : (m.commitment_verified === false ? "Commit Tampered" : "Commit Checked");
          return `
            <div class="miner-row">
              <div class="miner-top">
                <div>
                  <span class="status-pill ${{m.beat_baseline ? "st-sale" : "st-sold"}}">${{esc(modeLabel)}}</span>
                  <strong style="margin-left:6px;">UID ${{esc(m.uid ?? "-")}}</strong> ·
                  <span class="mono" title="${{esc(hk)}}">${{esc(shortHk)}}</span>
                </div>
                <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
                  ${{beatBadge}}
                  <span><strong>${{(m.score ?? 0).toFixed(3)}}</strong> score · <strong>${{wPct}}%</strong> weight</span>
                </div>
              </div>
              <div class="score-track"><div class="${{barCls}}" style="width:${{pct}}%"></div></div>
              <div class="listing-meta">
                Brier Skill: <strong>${{fmtSkill(m.brier_skill)}}</strong> ·
                Price Skill: <strong>${{fmtSkill(m.price_skill)}}</strong> ·
                Combined Skill: <strong>${{fmtSkill(m.combined_skill)}}</strong> ·
                ${{esc(commitText)}} ·
                Latency: ${{m.latency_ms !== null && m.latency_ms !== undefined ? `${{m.latency_ms.toFixed(1)}} ms` : "—"}}
              </div>
            </div>
          `;
        }}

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

      const cohortMeta = schemaVer === "forecast_v2"
        ? `<div class="bar-box"><div class="bar-head"><span>Schema: <strong class="mono">${{esc(schemaVer)}}</strong> · Cohort: <span class="mono">${{esc(round.cohort_id || "-")}}</span> (${{round.cohort_size ?? 0}} items)</span><span class="status-pill ${{originInfo.pillCls}}">${{esc(originInfo.label)}}</span></div><div class="listing-meta">Snapshot SHA-256: <span class="mono">${{esc(round.snapshot_hash || "—")}}</span></div></div>`
        : "";

      body.innerHTML = `
        <div class="kpi-grid">
          <div class="kpi"><div class="kpi-label">Replay Mismatches</div><div class="kpi-val">${{d.mismatches}}</div></div>
          <div class="kpi"><div class="kpi-label">Rounds Logged</div><div class="kpi-val">${{d.rounds}}</div></div>
          <div class="kpi"><div class="kpi-label">Evaluations</div><div class="kpi-val">${{d.miner_evals}}</div></div>
          <div class="kpi"><div class="kpi-label">Log File</div><div class="kpi-val mono" style="font-size:12px;word-break:break-all;">${{esc(d.file)}}</div></div>
        </div>
        ${{cohortMeta}}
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
      btn.textContent = "Running V2 Commit-Reveal…";
      try {{
        const res = await fetch("/audit/run", {{ method: "POST" }});
        renderAudit(await res.json());
      }} catch (err) {{
        document.getElementById("audit-body").innerHTML = `<div class="empty">Round error: ${{esc(err.message)}}</div>`;
      }} finally {{
        btn.disabled = false;
        btn.textContent = "Run Fresh V2 Round";
      }}
    }}

    async function loadNetworkStatus() {{
      const box = document.getElementById("network-status-body");
      const btn = document.getElementById("btn-refresh-status");
      if (btn) btn.disabled = true;
      try {{
        const res = await fetch("/network/status");
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || `HTTP ${{res.status}}`);

        const corpus = d.corpus || {{}};
        const tn = d.latest_testnet_round || {{}};
        const demo = d.latest_demo_round || {{}};
        const sw = tn.onchain_set_weights || null;
        const swLabel = sw && sw.success ? `OK · ${{sw.extrinsic_id || "confirmed"}}` : (tn.found ? "Logged" : "Pending");
        const totalMismatches = (tn.mismatches ?? 0) + (demo.mismatches ?? 0);

        const renderRoundTable = (title, roundData) => {{
          if (!roundData || !roundData.found) {{
            return `<div class="bar-box"><div class="bar-head"><strong>${{esc(title)}}</strong><span>No validator logs yet</span></div></div>`;
          }}
          const miners = (roundData.miners || []).map((m) => `
            <tr>
              <td><span class="status-pill ${{m.beat_baseline ? "st-sale" : "st-sold"}}">${{esc((m.mode || "miner").toUpperCase())}}</span></td>
              <td class="mono">${{esc(m.uid ?? "-")}}</td>
              <td><strong>${{Number(m.score ?? 0).toFixed(4)}}</strong></td>
              <td>${{((m.weight ?? 0) * 100).toFixed(1)}}%</td>
              <td class="mono">${{esc(m.gate_failure_reason || (m.beat_baseline ? "beat_baseline" : "—"))}}</td>
            </tr>
          `).join("");
          const swMeta = roundData.onchain_set_weights
            ? ` · SetWeights: <span class="mono">${{esc(roundData.onchain_set_weights.extrinsic_id || "—")}}</span> (block <span class="mono">${{esc((roundData.onchain_set_weights.block_hash || "").slice(0, 14))}}…</span>)`
            : "";
          return `
            <div class="bar-box" style="margin-bottom:18px;">
              <div class="bar-head">
                <span><strong>${{esc(title)}}</strong> · Cohort <span class="mono">${{esc(roundData.cohort_id || "-")}}</span> (${{roundData.cohort_size ?? 0}} items)</span>
                <span class="status-pill ${{roundData.mismatches === 0 ? "st-sale" : "st-fail"}}">${{roundData.mismatches ?? 0}} mismatches</span>
              </div>
              <div class="listing-meta" style="margin-bottom:10px;">
                Origin: <strong>${{esc(roundData.data_origin || "-")}}</strong> ·
                Pricing: <span class="mono">${{esc(roundData.pricing_mode || "fixed_price")}}</span> ·
                Timestamp: <span class="mono">${{esc(roundData.timestamp || "-")}}</span>${{swMeta}}
              </div>
              ${{miners ? `
                <table class="brand-table">
                  <thead><tr><th>Mode</th><th>UID</th><th>Score</th><th>Weight</th><th>Gate / Status</th></tr></thead>
                  <tbody>${{miners}}</tbody>
                </table>
              ` : `<div class="empty">No miner entries recorded.</div>`}}
            </div>
          `;
        }};

        box.innerHTML = `
          <div class="kpi-grid">
            <div class="kpi"><div class="kpi-label">Bittensor NetUID</div><div class="kpi-val">${{d.netuid ?? "—"}}</div></div>
            <div class="kpi"><div class="kpi-label">On-Chain SetWeights</div><div class="kpi-val" style="font-size:15px;">${{esc(swLabel)}}</div></div>
            <div class="kpi"><div class="kpi-label">Neon 80/20 Corpus</div><div class="kpi-val">${{Number(corpus.total_records ?? 0).toLocaleString("en-US")}}</div><div class="listing-meta">${{Number(corpus.train_records ?? 0).toLocaleString("en-US")}} train / ${{Number(corpus.holdout_records ?? 0).toLocaleString("en-US")}} holdout · ${{corpus.brands_count ?? 0}} brands</div></div>
            <div class="kpi"><div class="kpi-label">Rescore Mismatches</div><div class="kpi-val">${{totalMismatches}}</div></div>
          </div>
          ${{renderRoundTable("Latest Testnet On-Chain Round (logs/testnet)", tn)}}
          ${{renderRoundTable("Latest 5-Miner Localnet / Demo Benchmark (logs/demo)", demo)}}
        `;
      }} catch (err) {{
        box.innerHTML = `<div class="empty">Network status error: ${{esc(err.message)}}</div>`;
      }} finally {{
        if (btn) btn.disabled = false;
      }}
    }}

    loadBaselineStats();
    runSearch();
    loadAudit();
    loadNetworkStatus();
  </script>
</body>
</html>"""
