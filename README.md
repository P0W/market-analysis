# Market Analysis — Quantitative Derivatives Risk & Market Diagnostics Toolkit

Deterministic Python quantitative engines, NIFTY index options risk and execution workflow tools, and GitHub Copilot CLI extensions/skills for Indian (NSE/NIFTY) and US equity markets.

---

## 📂 Repository Structure

```text
market-analysis/
├── skills/
│   ├── nifty-spread-pilot/
│   │   ├── SKILL.md                    # NIFTY 50 Options Spread Pilot MCP workflow specification
│   │   ├── spread_engine.py            # Pure-Python Discounted Black-76 Greeks, Statutory Charges & Non-Linear F* OCO Engine
│   │   ├── spread_ledger.py            # Multi-leg & GTT grouping ledger (<=20-char Kite tags + overnight/GTT reconciliation)
│   │   ├── sketch_pilot.py             # Zero-infra Rough.js Sketch UI + SSE server (--demo stdlib & --live Copilot-SDK)
│   │   ├── ui/index.html               # Minimalist Rough.js live payoff, Greeks & OCO GTT dashboard
│   │   ├── test_spread_engine.py       # Analytical & finite-difference verification test suite
│   │   ├── test_spread_ledger.py       # Tag limits, async leg/GTT binding, ratchet history & reconciliation tests
│   │   └── test_sketch_pilot.py        # HTTP, SSE, curve math & broker-ID redaction unit tests
│   └── nse-microstructure-pilot/
│       ├── SKILL.md                    # NSE Clearing Microstructure, Two-Tranche CNC & Kite MCP Execution workflow
│       ├── nse_archive_scanner.py      # Untapped NSE clearing ingestion (Bhavcopy, MTF, C_VAR1, combineoi, REG1_IND)
│       ├── cnc_trade_planner.py        # 4-segment Indian statutory charges, Option Net-Target Solver & CNC OCO Planner
│       └── test_microstructure_pilot.py# Unit & mathematical verification test suite
└── market-quant-plugin/
    ├── .github/plugin/                 # Copilot CLI Plugin Marketplace manifest
    ├── plugin/
    │   ├── plugin.json                 # Plugin manifest (extension + skill)
    │   ├── com.github.copilot/         # Live ANSI Terminal HUD & Multi-Agent Telemetry Extension
    │   └── skills/market-quant/        # Cross-Sectional Market Diagnostics Engine & Skill
    ├── extension.test.mjs              # Node.js unit test suite for ANSI HUD & extension
    └── README.md                       # Plugin documentation
```

---

## ⚡ 1. NIFTY Spread Pilot (`skills/nifty-spread-pilot`)

Zero-dependency Python options risk engine (`spread_engine.py`) and Kite MCP workflow skill for evaluating, ranking, and managing vertical index option spreads (`BEAR_CALL`, `BULL_PUT`, `BULL_CALL`, `BEAR_PUT`) on NIFTY 50:

- **Discounted Black-76 & Put-Call Parity**:
  - Recovers implied forward $F = K + e^{rT}(C - P)$ from ATM Call/Put pairs and computes analytical 1st-order (`Delta`, `Gamma`, `Theta/day`, `Vega/1%`) and 2nd-order (`Vanna`, `Charm`, `Vomma`) Greeks using a safeguarded Newton-Raphson + bisection IV solver (`< 0.15 ms` per evaluation), verified against central finite differences.
- **Open Interest (OI) Wall / Shield Detection, Volatility Skew & Two-Tier Edge Gate**:
  - Computes chain-wide Call/Put OI walls (`max_call_oi_strike`, `secondary_call_oi_strike`, `max_put_oi_strike`, `secondary_put_oi_strike`, `chain_pcr_oi`), linearly interpolated 25-Delta Risk-Reversal Skew (`put_call_skew_25d_pct`), ATM $1\sigma$ horizon boundaries (`horizon_1sigma_pts`), and vertical IV skew edge in points (`skew_credit_edge_pts`).
  - Evaluates `150/200/250/300-pt` candidates across two explicit regimes: **`CORE_INCOME`** (`credit/width >= 18%`, `net_theta >= +1.5/day`, `0.16 <= |Delta| <= 0.42`) and **`HIGH_POP_1SD`** (`PoP >= 80%`, `effective_sigma_multiple >= 0.85x` across both short-leg IV and ATM IV, `credit/width >= 9%`, `net_roi_pct >= 9%`, backed by a verified primary/secondary OI wall or `>= 50%` wing OI concentration).
- **Itemized Zerodha + NSE Statutory Charges**:
  - Deducts exact round-trip brokerage, STT on sell turnover, NSE exchange turnover charges, SEBI/IPFT fees, stamp duty on buy turnover, and 18% GST from every target, breakeven, and scenario payoff calculation.
- **Non-Linear $F^*$ Root-Finder & Margin-Aware Two-Leg OCO GTT Exit Sequencing**:
  - Because broker `two-leg` GTTs are independent single-instrument triggers rather than atomic exchange spread orders, the engine sequences triggers and limit buffers so the **short leg is bought back before the long hedge leg is sold**, preventing naked-short peak-margin penalties.
  - `NO_LOSS_PROFIT_LOCK_OCO`: Solves via bisection (with sticky-delta IV stress bumps) for the underlying forward level $F^*$ where the model-implied worst-case limit fill (`short_upper_limit - long_upper_limit`) preserves $\ge ₹0$ net profit after statutory charges under continuous-market fill assumptions (subject to overnight/intraday gap risk beyond the limit buffer).
  - `PROFIT_LOCK_INFEASIBLE`: Flags thin profit cushions that cannot absorb GTT limit-order slippage buffers without risking a net loss.
  - `LOSS_MINIMIZATION_OCO`: When a spread is underwater inside its risk cap, sets the Lower GTT trigger to cost-breakeven scratch ($E_{\text{zero}}$) and the Upper GTT trigger to cap loss ahead of the short-strike Gamma wall ($|\Delta_s| < 0.48$).
  - `CLOSE_ALL_IMMEDIATELY`: Priority exit gate on executable touch target hit, loss-cap breach, short-strike Gamma wall ($|\Delta_s| \ge 0.48$), structural spot invalidation, or $\ge 15:15\text{ IST}$ intraday cutoff.
- **Deterministic Multi-Leg Order & GTT Grouping Ledger (`spread_ledger.py`)**:
  - Generates unique 16-character alphanumeric `group_tag`s and validated `<=20`-character Zerodha `kite-orders` tags (`<group_tag><E|X|R><slot>`, e.g., `NSP26D08C26200A1EL` / `ES` / `XS` / `XL` for 2-leg spreads, or `ES1`..`EL2` for 4-leg Iron Condors).
  - Explicitly binds every asynchronous leg order and every resting Zerodha GTT (`trigger_id`) to its exact `(spread_id, leg_id)` in a privacy-redacted local ledger (`~/.copilot/nifty-spread-pilot-state/spread_ledger.json`), bridging Zerodha's overnight position netting and untagged GTT triggers while detecting `SHORT_FLAT_CONFIRMED` and orphan active GTTs.

### Run Unit Tests
```powershell
python skills\nifty-spread-pilot\test_spread_engine.py -v
python skills\nifty-spread-pilot\test_spread_ledger.py -v
python skills\nifty-spread-pilot\test_sketch_pilot.py -v
```

### Launch Live Hand-Drawn Sketch UI (`sketch_pilot.py`)
Zero-build web UI (`Rough.js` + Server-Sent Events) rendering live Expiry vs Today Discounted Black-76 Net Payoff curves, hatched `F*` OCO GTT zones, itemized statutory charges, 1st/2nd-order Greeks, and 4-row scenario payoffs:

```powershell
# 1. Public Demo Mode (100% Python stdlib, zero credentials — simulates live Black-76 ticks across 4 presets)
python skills\nifty-spread-pilot\sketch_pilot.py --demo --port 8765 --open-browser

# 2. Live Copilot-SDK Mode (periodically runs /nifty-spread-pilot over Kite MCP with a read-only guard)
pip install github-copilot-sdk
python skills\nifty-spread-pilot\sketch_pilot.py --live --interval 300 --port 8765 --open-browser
```

---

## 🏛️ 2. NSE Microstructure & CNC Execution Pilot (`skills/nse-microstructure-pilot`)

Zero-dependency NSE clearing-archive alpha engine (`nse_archive_scanner.py`), Post-Budget-2026 four-segment statutory charges & execution planner (`cnc_trade_planner.py`), and Zerodha Kite MCP workflow skill for deterministic **"Single Cleanest Stock to Bet On" (`best_bet`)** selection, Two-Tranche CNC execution, and portfolio hygiene:

- **9-Feed Parallel NSE Clearing, Derivatives & Corporate Ingestion (`nse_archive_scanner.py`)**:
  - Cross-joins `sec_bhavdata_full` (`DATE1` stale-holiday defense, `DELIV_QTY="-"` handling, consecutive-session split/bonus back-adjustment incl. 1:10 bonuses, unverified-gap quarantine), `mrg_trading` (`Reporting date` preamble + 5-day MTF share delta & `mtf_exit_days`), `C_VAR1` (intraday slots `6..1` across `EQ`/`BE`/`BZ`), `combineoi` + `fo_secban` (`"No Fresh Positions"` ban detection + `FutEq OI`), `REG1_IND` (hard ASM/GSM/IRP/Pledge/Default/SMS/`<100 PANs` blocks vs soft flags), `CM_52_wk_High_low` (adjusted 52W highs), `BhavCopy_NSE_FO` UDiFF (`STF` futures OI buildup + nearest `CE`/`PE` OI walls), `bulk`/`block` deals, `ind_close_all`, and `/api/corporate-announcements` (`voiceSummary`) + `/api/event-calendar` (5-day binary event blocker).
  - Provides **`best_bet`** (end-to-end deterministic #1 cleanest setup selector with `NO_CLEAN_BET` breadth/completeness gates and `rejection_ledger`), **`scan`** (`CLEAN_CASH_LONG`, `MTF_BAN_TRAP_SHORT`, `MARGIN_SHOCK_SHORT`), **`stock`**, and **`audit_holdings`**.
- **Post-Budget-2026 Charges, 6-Slab NSE Ticks, Binary-Search Option Solver & CAS-Aware CNC Planner (`cnc_trade_planner.py`)**:
  - Computes itemized Zerodha + NSE round-trip charges across `CNC_DELIVERY` (incl. `₹15.34` CDSL DP sell fee), `MIS_INTRADAY`, `NFO_FUTURES` (`0.05%` sell STT), and `NFO_OPTIONS` (`0.15%` sell STT), plus an integer-tick binary-search **Option Net-Profit Exit Solver** (`solve_option_exit_for_net_profit`) with Zerodha `3%` NFO GTT spacing verification.
  - Enforces fail-closed **Call-Wall Breakeven & 52W-High Pinning Gates**, 6 NSE equity price-band tick slabs (`₹0.01` to `₹5.00`), conservative limit-to-limit `net_rr` across both tranches, T+0 `DAY CNC SL` + settled Two-Leg `SELL` OCO GTT templates, and **NSE 3-Aug-2026 `15:15 IST` Closing Auction Session (CAS)** aware monitoring (`evaluate_intraday_pulse`).

### Run Unit Tests
```powershell
python skills\nse-microstructure-pilot\test_microstructure_pilot.py -v
```

---

## 📊 3. Market-Quant Plugin (`market-quant-plugin`)

Copilot CLI Extension and Skill combining a deterministic Python market diagnostics engine (`market_quant_engine.py`) with a live ANSI terminal HUD (`ansi-hud.mjs`) and SHA-256 data-grounding verification (`market_quant_verify_report`):

- **Cross-Sectional Price/Volume & Spot-vs-ETF Flow Diagnostics**: Computes `CMF(20)`, `RSI(14)`, 20-day Up/Down volume ratios, and cash-ETF (`BeES`/`SPDR`) vs. spot-index flow spreads, enforcing non-zero volume data-quality gates (`cmf_invalid_symbols`) so zero-volume indices (`IndiaVIX`, `USDINR`, `US10Y`, `DXY`) are excluded from volume-weighted metrics.
- **Intraday Hourly Return/Volatility Profile & Volume Profile**: Aggregates 60-day 1-hour session return/volatility distributions (opening vs. mid-session vs. closing execution windows) and 120-day range-distributed volume profiles (`POC`, `VAL`, `VAH`, low-volume nodes).
- **Statistically Gated Regime Estimators**: Computes Variogram and Rescaled-Range ($R/S$) Hurst exponents (gated by standard-error z-scores), 1-year Bollinger Bandwidth percentiles, and exploratory detrended spectral periodograms (explicitly suppressed via `fft_reliable = false` when harmonic variance share falls below threshold).
- **Deterministic Grounding Audit**: Injects SHA-256 dataset hashes and machine-readable ground truth (`quorum_grounding.json`, `data_quality.json`) into multi-agent research runs and deterministically audits generated Markdown reports against the underlying CSV/JSON matrices.

### Run Extension Tests
```powershell
node --test market-quant-plugin\extension.test.mjs
```
