---
name: nse-microstructure-pilot
description: 'Production-Ready NSE Clearing Microstructure Scanner, Deterministic Single-Cleanest-Stock Selector (`best_bet`), Two-Tranche CNC/Swing Planner, Portfolio Margin/Surveillance Auditor & Live Zerodha Kite MCP Pilot. Ingests 9 public NSE clearing/derivatives/corporate feeds (`sec_bhavdata_full`, `mrg_trading`, `C_VAR1` slots 6..1, `combineoi` + `fo_secban`, `REG1_IND`, `CM_52_wk_High_low`, `BhavCopy_NSE_FO` UDiFF option walls & STF OI, `bulk`/`block` deals, `ind_close_all` + `/api/corporate-announcements` `voiceSummary` & `/api/event-calendar`) with Post-Budget-2026 4-segment statutory charges, 6-slab NSE price ticks, T+0 CNC SL + settled OCO GTT templates, binary-search net-rupee option exit solver, and NSE 15:15 CAS-aware scheduled monitoring. Triggers -- "cleanest stock to bet on", "best stock to buy", "best bet", "microstructure scan", "clean cash long", "mtf trap", "margin shock", "cnc trade plan", "stock setup", "audit holdings", "plan of action", "net profit gtt", "schedule stock check".'
---

# NSE Microstructure & CNC Execution Pilot (`nse-microstructure-pilot` v2)

End-to-end NSE clearing-data alpha discovery, deterministic **"Single Cleanest Stock to Bet On" (`best_bet`)** selection, single-stock fundamental/technical/options-pinning synthesis, Zerodha portfolio hygiene audit, and live Kite MCP execution workflow backed by two zero-dependency Python engines:

- **`nse_archive_scanner.py`**: Parallel `ThreadPoolExecutor` ingestion & fail-closed cross-sectional scoring across **9 NSE public feeds**:
  1. `sec_bhavdata_full_DDMMYYYY.csv` (`DATE1` holiday defense, `DELIV_QTY="-"` preservation, consecutive-session split/bonus back-adjustment incl. 1:10 bonuses, unverified-gap quarantine, `SMA20`-seeded `EMA20`, `SMA50`, `SMA100`, `CLV`, 20D median turnover, prior-month reference close),
  2. `mrg_trading_DDMMYY.zip` (`Reporting date` preamble verification + `ELIGIBLE_PRESENT` / `DISAPPEARED_HALT_OR_RENAME` / `NOT_IN_MTF_REPORT`),
  3. `C_VAR1_DDMMYYYY_6..1.DAT` (intraday slots `6 -> 1` across `EQ`, `BE`, `BZ`; fail-closed `margin_known`),
  4. `combineoi_DDMMYYYY.zip` + `fo_secban_DDMMYYYY.csv` (`"No Fresh Positions"` / non-numeric ban limit + `MWPL%` + `FutEq OI`),
  5. `REG1_INDddmmyy.csv` (header-mapped hard blocks: ASM, GSM, IRP, Default, ICA, Pledge, Add-on PB, Unsolicited SMS, Social Media, ESM, BZ/SZ, Suspended `S`, `<100 unique PANs`; soft flags: `LOSS_MAKING`, `PE > 50`),
  6. `CM_52_wk_High_low_DDMMYYYY.csv` (official corporate-action-adjusted 52-week High & Low),
  7. `BhavCopy_NSE_FO_0_0_0_YYYYMMDD_F_0000.csv.zip` (UDiFF Stock Futures `STF` OI buildup + nearest-expiry `CE`/`PE` OI walls & `lot_size`),
  8. `bulk.csv` + `block.csv` + `ind_close_all_DDMMYYYY.csv` (net institutional/promoter block-sale filter + Nifty/market breadth gate),
  9. `/api/corporate-announcements` (including NSE's PDF `voiceSummary` digest) + `/api/event-calendar` (blocks blind CNC entries within 5 calendar days of binary earnings/board meetings).
- **`cnc_trade_planner.py`**: Sub-millisecond **Post-Budget-2026** four-segment Zerodha + NSE statutory charges engine (`CNC_DELIVERY` incl. `₹15.34` CDSL DP sell fee, `MIS_INTRADAY`, `NFO_FUTURES` `0.05%` sell STT, `NFO_OPTIONS` `0.15%` sell STT), integer-tick binary-search Option Net-Profit Exit Solver (`0.05` & `0.01` ticks + Zerodha `3%` NFO GTT spacing check), 6-slab NSE equity tick inference, fail-closed Two-Tranche CNC Planner (enforcing conservative limit-to-limit `net_rr` across both tranches), T+0 `DAY CNC SL` + settled Two-Leg `SELL` OCO GTT templates, and **NSE `15:15 IST` Closing Auction Session (CAS)** aware scheduled pulse evaluator.

> **PowerShell Invocation Rule**: Always pipe JSON payloads over **stdin** (`'{"mode":...}' | python ...`) instead of `argv[1]` so Windows PowerShell never strips inner double quotes.

---

## Core Operating Rules (Non-Negotiable)

1. **Step 0 — Zerodha Kite MCP Read vs. Write Token Quirk (`06:00 IST` Daily Reset)**:
   - Zerodha resets trading tokens daily at **`06:00:00 IST`**. Read-only MCP calls (`kite-portfolio`, `kite-market`) can succeed via cached session state while mutations (`kite-orders` with `approval_method="auto"`, `kite-gtt`) fail with `"Insufficient permission for that call"`.
   - **Pre-Flight Check**: Call `kite-session(mode="status")`. If expired, call `kite-session(mode="logout")` then `kite-session(mode="status")`. On the **first `kite-orders` mutation of the day**, if `approval_method="auto"` fails or `future_orders_allowed` is false, retry **once** with **`approval_method="browser"`**, share `approval_url` with the user, and poll `kite-orders(mode="approval_status", approval_id=...)` (never duplicate a pending order call).

2. **Fail-Closed Provenance & Honest `NO_CLEAN_BET` Gate**:
   - Missing clearing files (`mrg_trading < 2` snapshots, missing `C_VAR1`, missing `REG1_IND`), missing `DELIV_QTY == "-"`, unverified price discontinuities, net bulk/block dumping (`>= ₹15 Cr`), upcoming 5-day binary earnings/board meetings, or weak market breadth (`% > SMA50 < 22%`) **immediately disqualify** long recommendations (`NO_CLEAN_BET`). Never substitute optimistic defaults for missing risk data.

3. **Never Chase Overhead Call Walls or 52-Week Highs (`Two-Tranche CNC + NSE 15:15 CAS Rule`)**:
   - When spot sits inside `0.65 × ATR(14)` of a heavy Call OI wall (or writer breakeven `strike + call_ltp`) or within `1.15 × ATR(14)` below the true 52-week high with `RSI(14) >= 70`, **refuse market-chasing** (`DO_NOT_CHASE_REST_PULLBACK_LIMIT`):
     - **Tranche 1 (`50%` size — Resting `CNC LIMIT BUY`)**: Rest at the consolidation ceiling / Put-wall confluence (`<= flag_high` and `< spot`), cutting stop distance (`structural_stop < flag_low`) so conservative worst-case limit-to-limit `net_rr >= 2.2x` after round-trip CNC charges.
     - **Tranche 2 (`50%` size — Pre-CAS Closing Breakout)**: Effective **3-Aug-2026**, NSE ends continuous equity trading for F&O stocks at **`15:15 IST`** (followed by the `15:15–15:30 IST` Closing Auction Session, and F&O GTTs stop at `15:15`). Execute Tranche 2 **only during `15:00–15:14 IST`** (`15:10–15:27 IST` for non-F&O stocks) if spot holds above `max(52W_High, Call_Wall_Breakeven) + buffer` AND `spot >= VWAP` AND Futures OI isn't unwinding.
   - **T+0 Protection**: Because Zerodha CNC `SELL` GTT triggers require CDSL eDIS/DDPI TPIN authorization unless POA/DDPI is active, protect any **same-day (`T+0`) fill** immediately with `kite_order_templates.post_fill_protection_for_tranche_1.intraday_day_cnc_sl_order` (`DAY CNC SL`), and arm `two_leg_sell_oco_gtt` once DDPI/TPIN is confirmed.

4. **Exact Net-After-Charges Math & Strict Mutation Confirmation**:
   - Always compute round-trip charges via `cnc_trade_planner.py` (`compute_indian_charges` or `solve_option_exit_for_net_profit`). Present exact symbol, product, quantity, prices, and the 4-row Net Payoff Table before any live order/GTT mutation. Scheduled background monitors stay **100% read-only**.

---

## Workflow 0: Single Cleanest Stock to Bet On (`best_bet` — Default Flagship Mode)

When the user asks *"what is the cleanest stock to bet on right now? / give me the #1 institutional setup"*:

1. Run the end-to-end `best_bet` pipeline (scans 110+ split-adjusted sessions + all 9 NSE feeds in parallel, vets top 15 finalists against `/api/event-calendar` + `/api/corporate-announcements` `voiceSummary`, auto-extracts UDiFF option walls + `CM_52_wk_High_low`, builds Two-Tranche CNC plans, and enforces `min_net_rr`):
   ```powershell
   '{"mode":"best_bet","params":{"capital_inr":150000,"min_net_rr":2.2}}' | python "C:\Users\prashants\projects\market-analysis\skills\nse-microstructure-pilot\nse_archive_scanner.py"
   ```
2. If `verdict == "CLEAN_BET_FOUND"` and Kite MCP is connected during market hours, run a single `kite-market(mode="quote")` check on `winner_symbol` (and its nearest `FUT`/`CE` wall) to verify live spot vs `tranche_1_pullback_limit_buy`.
3. Present:
   - **Market Regime & Breadth** (`% > SMA50`, `A/D ratio`, `Nifty 50` / `Nifty 500`),
   - **#1 Winner (`best_bet`)** (`composite_conviction_score`, `execution_readiness`, delivery vs MTF delta, `STF`/`FutEq` OI buildup, `voiceSummary` catalyst, Two-Tranche CNC levels, and 4-row Net-After-Charges Payoff Table),
   - **Top 2 Runners-Up** + **Rejection Ledger** (why flashier stocks failed Net-R:R, binary-event, or hygiene gates).

---

## Workflow 1: Cross-Sectional 3-Regime NSE Clearing Scan (`scan`)

When the user wants a broader watchlist across all three institutional regimes (`clean_cash_longs`, `mtf_ban_trap_shorts`, `margin_shock_shorts`):

```powershell
'{"mode":"scan","params":{"sessions":65,"top_n":8}}' | python "C:\Users\prashants\projects\market-analysis\skills\nse-microstructure-pilot\nse_archive_scanner.py"
```
- Note `execution_route` on short alerts (`FNO_PUT_OR_FUT_SHORT_ELIGIBLE` vs `FNO_BLOCKED_IN_BAN_INTRADAY_MIS_ONLY` vs `CASH_ONLY_MIS_INTRADAY_OR_AVOID_LONG` — cash equities cannot be shorted overnight on CNC).

---

## Workflow 2: Single-Stock Deep Dossier & Two-Tranche CNC Plan (`stock` + `plan_cnc`)

When the user asks *"what is the plan of action on `<SYMBOL>`? / analyze `<SYMBOL>`"*:

1. Run `mode="stock"` (auto-populates adjusted 52W High/Low, UDiFF Call/Put walls, `STF` OI, `REG1_IND`, `C_VAR1`, `mrg_trading`, `bulk/block`, `event-calendar`, `voiceSummary` filings, and `cnc_trade_plan` in one shot; optionally pass `live_spot` from `kite-market`):
   ```powershell
   '{"mode":"stock","params":{"symbol":"ANGELONE","sessions":110,"capital_inr":150000}}' | python "C:\Users\prashants\projects\market-analysis\skills\nse-microstructure-pilot\nse_archive_scanner.py"
   ```
2. Deliver the **3-Layer Verdict** (Microstructure + Primary Filings -> Technicals + Option-Wall Pinning -> Two-Tranche CNC Levels & 4-Row Net Payoff Table).

---

## Workflow 3: Portfolio Hygiene, Margin-Shock & Tax-Loss Harvest Audit (`audit_holdings`)

```powershell
'{"mode":"audit_holdings","params":{"holdings":[{"symbol":"EICHERMOT","pnl_inr":185000},{"symbol":"ATHERENERG","pnl_inr":12000},{"symbol":"GOLDBEES","pnl_inr":-31800}]}}' | python "C:\Users\prashants\projects\market-analysis\skills\nse-microstructure-pilot\nse_archive_scanner.py"
```

---

## Workflow 4: Intraday Tape Pulse (`pulse`) & Binary-Search Option Exit Solver (`option_exit`)

1. **Intraday Tape Gate (`pulse`)**:
   ```powershell
   '{"mode":"pulse","params":{"symbol":"ANGELONE","is_fno_stock":true,"spot_ltp":346.75,"spot_vwap":347.99,"day_high":352.00,"day_low":345.20,"buy_qty":374000,"sell_qty":841000,"tranche_1_limit":343.50,"stop_trigger":336.40,"breakout_trigger_1515":360.60,"swing_target":384.00,"order_status":"OPEN","filled_qty":0,"pending_qty":215,"fut_oi":37300000,"prev_fut_oi":37542500,"ist_hhmm":"11:12"}}' | python "C:\Users\prashants\projects\market-analysis\skills\nse-microstructure-pilot\cnc_trade_planner.py"
   ```
2. **Exact Net-Rupee Option Exit GTT Solver (`option_exit`)**:
   ```powershell
   '{"mode":"option_exit","params":{"position_side":"SHORT","entry_price":2.45,"quantity":1725,"target_net_inr":3000,"current_ltp":0.75}}' | python "C:\Users\prashants\projects\market-analysis\skills\nse-microstructure-pilot\cnc_trade_planner.py"
   ```

---

## Workflow 5: CAS-Aware Latency-Adjusted Scheduled Monitoring (`manage_schedule`)

- **Recommended Cron (`"08,38 9-15 * * 1-5"`)**:
  - Because continuous trading for NSE F&O stocks ends at **`15:15 IST`** (CAS `15:15–15:30 IST`), firing at **`:08` and `:38` IST** absorbs ~1–2 minutes of LLM + MCP latency so the **`15:08 IST`** wake evaluates at **`15:09–15:11 IST`** (giving 4–5 minutes of continuous liquidity before `15:15` CAS!), and the **`15:38 IST`** wake performs final EOD wrap-up + calls `manage_schedule(action="stop")`!
- **Read-Only Prompt Discipline**: Keep scheduled prompts strictly 2 parallel read-only calls (`kite-orders(mode="list", limit=20)` + `kite-market(mode="quote")`), check partial fills (`filled_quantity > 0`), alert the user for confirmation on any trigger, and auto-stop the schedule at `>= 15:31 IST`.
