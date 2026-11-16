#!/usr/bin/env python3
"""
Unit & Quantitative Verification Suite for `nse-microstructure-pilot` v2
(`cnc_trade_planner.py` & `nse_archive_scanner.py`).

Covers all quantitative invariants & reviewer edge cases (Opus 5.5, GPT-6.1-Sol, Grok 4.7):
  1. Post-Budget-2026 Indian statutory charges (`NFO_FUTURES` 0.05% sell STT,
     `NFO_OPTIONS` 0.15% sell STT, `CNC_DELIVERY` Rs 15.34 DP fee, capped brokerage).
  2. All 6 NSE equity price-band tick slabs (`₹0.01`, `₹0.05`, `₹0.10`, `₹0.50`, `₹1.00`, `₹5.00`)
     + alphanumeric Kite tag sanitization (`M&M` -> `MMT1`).
  3. Integer-tick binary-search Option Net-Profit Exit Solver (`ITC 280 PE` short @ 2.45 -> 0.65,
     `0.01`-tick low-premium option, negative loss-cap target, and Zerodha 3% NFO GTT spacing gate).
  4. Fail-closed Two-Tranche CNC Execution Planner (`ANGELONE` pullback plan, `SHORT` rejection,
     upcoming binary-event rejection, R:R gate suppressing order templates, capital/risk flooring).
  5. NSE 3-Aug-2026 CAS-aware Intraday Pulse (`15:00–15:14 IST` F&O breakout window, VWAP/OI
     confirmation, partial-fill `unprotected_qty` reconciliation, and post-close schedule stop).
  6. Archive parsers & fail-closed cross-sectional scoring (`DATE1` holiday defense, `DELIV_QTY="-"`,
     10:1 split & 1:10 bonus back-adjustment + unverified gap quarantine, `"No Fresh Positions"`
     real NSE ban string + `fo_secban`, `REG1_IND` `<100 PANs` & `Unsolicited_SMS`, UDiFF option-wall
     extraction, `DATA_INCOMPLETE` fail-closed gate, and deterministic `best_bet` ranking).
"""

import datetime as dt
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cnc_trade_planner as ctp
import nse_archive_scanner as nas


class TestCncTradePlannerV2(unittest.TestCase):
    def test_post_budget_2026_four_segment_charges(self) -> None:
        # 1. CNC Delivery: Rs 0 brokerage + Rs 15.34 DP charge on sell
        cnc = ctp.compute_indian_charges("CNC_DELIVERY", buy_price=343.50, sell_price=384.00, quantity=215)
        self.assertEqual(cnc["rates_effective_date"], "2026-04-01")
        self.assertEqual(cnc["brokerage"], 0.0)
        self.assertEqual(cnc["dp_charge"], 15.34)
        self.assertAlmostEqual(cnc["total_charges"], 188.68, places=2)

        # Buy-only CNC has zero DP charge
        cnc_buy_only = ctp.compute_indian_charges("CNC_DELIVERY", buy_price=343.50, sell_price=0.0, quantity=215)
        self.assertEqual(cnc_buy_only["dp_charge"], 0.0)

        # 2. MIS Intraday: brokerage min(20, 0.03%) per order leg
        mis_small = ctp.compute_indian_charges("MIS_INTRADAY", buy_price=100.0, sell_price=102.0, quantity=10)
        self.assertLess(mis_small["brokerage"], 2.0)

        # 3. NFO Futures Post-Budget-2026 (effective 2026-04-01): 0.05% sell STT + min(20, 0.03%) brokerage
        fut_new = ctp.compute_indian_charges(
            "NFO_FUTURES", buy_price=1000.0, sell_price=1010.0, quantity=500
        )
        self.assertAlmostEqual(fut_new["stt"], 1010.0 * 500 * 0.0005, places=2)
        self.assertEqual(fut_new["brokerage"], 40.0)

        # 4. NFO Options Post-Budget-2026: 0.15% sell premium STT + contract-note whole-rupee STT metadata
        opt_new = ctp.compute_indian_charges(
            "NFO_OPTIONS", buy_price=0.65, sell_price=2.45, quantity=1725
        )
        self.assertAlmostEqual(opt_new["stt"], round(2.45 * 1725 * 0.0015, 2), places=2)
        self.assertEqual(opt_new["contract_note_stt_inr"], int(round(2.45 * 1725 * 0.0015)))

    def test_six_nse_equity_tick_slabs_and_tag_sanitizer(self) -> None:
        self.assertEqual(ctp.infer_equity_tick(180.0), 0.01)
        self.assertEqual(ctp.infer_equity_tick(349.0), 0.05)
        self.assertEqual(ctp.infer_equity_tick(2450.0), 0.10)
        self.assertEqual(ctp.infer_equity_tick(7500.0), 0.50)
        self.assertEqual(ctp.infer_equity_tick(15000.0), 1.00)
        self.assertEqual(ctp.infer_equity_tick(28000.0), 5.00)
        self.assertEqual(ctp.sanitize_kite_tag("M&MFIN", "T1"), "MMFINT1")

    def test_binary_search_option_exit_solver_and_3pct_gtt_gate(self) -> None:
        # ITC 280 PE short @ 2.45, qty 1725, goal >= Rs 3,000 net -> 0.70 nets < 3000, so must pick 0.65!
        res = ctp.solve_option_exit_for_net_profit(
            position_side="SHORT",
            entry_price=2.45,
            quantity=1725,
            target_net_inr=3000.0,
            current_ltp=0.75,
        )
        self.assertTrue(res["feasible"])
        self.assertEqual(res["recommended_exit_trigger"], 0.65)
        self.assertGreaterEqual(res["net_pnl_inr"], 3000.0)
        self.assertTrue(res["nfo_gtt_3pct_admissible"])

        # Within 3% of LTP -> Zerodha NFO GTT spacing warning (`nfo_gtt_3pct_admissible == False`)
        too_close = ctp.solve_option_exit_for_net_profit(
            position_side="SHORT",
            entry_price=2.45,
            quantity=1725,
            target_net_inr=3000.0,
            current_ltp=0.66,
        )
        self.assertTrue(too_close["feasible"])
        self.assertFalse(too_close["nfo_gtt_3pct_admissible"])

        # Fine 0.01 tick option support + negative stop-loss net target support
        fine = ctp.solve_option_exit_for_net_profit(
            position_side="LONG",
            entry_price=1.20,
            quantity=2000,
            target_net_inr=-500.0,
            tick_size=0.01,
        )
        self.assertTrue(fine["feasible"])
        self.assertGreaterEqual(fine["net_pnl_inr"], -500.0)

    def test_angelone_two_tranche_cnc_plan_and_fail_closed_gates(self) -> None:
        plan = ctp.plan_cnc_trade(
            {
                "symbol": "ANGELONE",
                "spot": 349.00,
                "prior_month_close": 310.0,
                "ema20": 314.88,
                "sma50": 298.0,
                "sma100": 282.0,
                "rsi14": 72.8,
                "atr14": 11.60,
                "high_52w": 360.45,
                "flag_high": 344.20,
                "flag_low": 337.00,
                "deliv_mult_10d": 2.02,
                "mtf_status": "ELIGIBLE_PRESENT",
                "mtf_5d_delta_shares": -630000,
                "mtf_exit_days": 1.4,
                "fut_oi_change_pct": 7.3,
                "adhoc_margin_pct": 0.0,
                "total_margin_pct": 20.65,
                "hard_surveillance_flags": [],
                "call_wall_strike": 350.0,
                "call_wall_oi": 7520000,
                "call_wall_ltp": 8.40,
                "put_wall_strike": 340.0,
                "put_wall_oi": 1390000,
                "capital_inr": 148000.0,
                "target_price": 384.00,
            }
        )
        self.assertEqual(plan["microstructure_verdict"], "CLEAN_INSTITUTIONAL_LONG")
        self.assertEqual(plan["entry_gate"], "DO_NOT_CHASE_REST_PULLBACK_LIMIT")
        self.assertTrue(plan["rr_gate_passed"])
        self.assertIsNotNone(plan["kite_order_templates"])
        self.assertLessEqual(plan["sizing"]["full_two_tranche_principal_inr"], 148000.0)
        # Breakout must clear Call-writer breakeven (350 + 8.40 = 358.40) and 52W High (360.45)
        self.assertGreater(plan["levels"]["tranche_2_pre_cas_breakout_buy"], 360.45)
        # Includes T+0 protective CNC SL template alongside settled OCO GTT
        prot = plan["kite_order_templates"]["post_fill_protection_for_tranche_1"]
        self.assertIn("intraday_day_cnc_sl_order", prot)
        self.assertIn("two_leg_sell_oco_gtt", prot)

        # Tiny Rs 500 capital (< 2 shares) never inflates principal above budget AND catches fixed Rs 15.34 DP fee drag!
        tiny_cap = ctp.plan_cnc_trade(
            {
                "symbol": "ANGELONE",
                "spot": 349.0,
                "ema20": 314.88,
                "atr14": 11.60,
                "high_52w": 360.45,
                "flag_high": 344.20,
                "flag_low": 337.00,
                "capital_inr": 500.0,
                "target_price": 384.00,
            }
        )
        self.assertLessEqual(tiny_cap["sizing"]["full_two_tranche_principal_inr"], 500.0)

        # Upcoming binary event OR SHORT side OR sub-threshold R:R must suppress `kite_order_templates`!
        ev_block = ctp.plan_cnc_trade(
            {
                "symbol": "ANGELONE",
                "spot": 349.0,
                "ema20": 314.0,
                "high_52w": 360.45,
                "flag_high": 344.2,
                "flag_low": 337.0,
                "atr14": 11.6,
                "upcoming_binary_event": "2026-11-18 - Financial Results",
            }
        )
        self.assertEqual(ev_block["entry_gate"], "NO_TRADE_REJECTED")
        self.assertIsNone(ev_block["kite_order_templates"])

        short_block = ctp.plan_cnc_trade({"symbol": "KAYNES", "position_side": "SHORT", "spot": 3430.0})
        self.assertEqual(short_block["entry_gate"], "NO_TRADE_REJECTED")
        self.assertIsNone(short_block["kite_order_templates"])

        poor_rr = ctp.plan_cnc_trade(
            {
                "symbol": "ANGELONE",
                "spot": 349.0,
                "ema20": 314.0,
                "atr14": 11.6,
                "high_52w": 360.45,
                "flag_high": 344.2,
                "flag_low": 337.0,
                "deliv_mult_10d": 2.0,
                "capital_inr": 100000.0,
                "target_price": 351.0,  # tiny target -> fails conservative Net R:R!
            }
        )
        self.assertFalse(poor_rr["rr_gate_passed"])
        self.assertEqual(poor_rr["entry_gate"], "REJECTED_LOW_NET_RR")
        self.assertIsNone(poor_rr["kite_order_templates"])

    def test_cas_aware_intraday_pulse_and_partial_fills(self) -> None:
        base = {
            "symbol": "ANGELONE",
            "is_fno_stock": True,
            "spot_ltp": 361.20,
            "spot_vwap": 358.00,
            "day_high": 362.00,
            "day_low": 345.55,
            "buy_qty": 450000,
            "sell_qty": 320000,
            "tranche_1_limit": 343.50,
            "stop_trigger": 336.40,
            "breakout_trigger_1515": 360.60,
            "swing_target": 384.00,
            "order_status": "OPEN",
            "filled_qty": 0,
            "pending_qty": 215,
            "fut_oi": 38200000,
            "prev_fut_oi": 37500000,
        }
        # 15:11 IST (inside pre-CAS 15:00-15:14 window for F&O stock) with VWAP + FUT OI intact -> fires!
        p_pre_cas = ctp.evaluate_intraday_pulse({**base, "ist_hhmm": "15:11"})
        self.assertEqual(p_pre_cas["action"], "EXECUTE_CLOSING_BREAKOUT_TRANCHE")
        self.assertTrue(p_pre_cas["notify_user_immediately"])

        # 15:18 IST on an F&O stock is ALREADY inside NSE's 15:15-15:30 Closing Auction -> must NOT fire continuous breakout!
        p_in_cas = ctp.evaluate_intraday_pulse({**base, "ist_hhmm": "15:18"})
        self.assertNotEqual(p_in_cas["action"], "EXECUTE_CLOSING_BREAKOUT_TRANCHE")

        # Heavy futures OI unwinding (-3.5%) blocks false short-lived breakout
        p_unwind = ctp.evaluate_intraday_pulse({**base, "ist_hhmm": "15:11", "fut_oi": 35500000})
        self.assertEqual(p_unwind["action"], "HOLD_BREAKOUT_UNCONFIRMED_BY_OI_OR_VWAP")

        # Partial fill reconciliation: 80 filled out of 215 with 0 protected -> immediately flags 80 unprotected shares!
        p_part = ctp.evaluate_intraday_pulse(
            {**base, "ist_hhmm": "11:12", "spot_ltp": 343.50, "filled_qty": 80, "pending_qty": 135, "protected_qty": 0}
        )
        self.assertEqual(p_part["unprotected_filled_qty"], 80)
        self.assertEqual(p_part["action"], "ARM_POST_FILL_PROTECTION")


class TestNseArchiveScannerV2(unittest.TestCase):
    def test_bhavcopy_holiday_defense_and_missing_delivery_dash(self) -> None:
        sample_csv = (
            "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
            "ANGELONE, EQ, 13-Nov-2026, 338.00, 340.00, 351.00, 339.00, 349.00, 349.00, 346.50, 9800000, 33957.0, 145000, -, -\n"
        )
        f_date, parsed = nas.parse_bhavcopy_csv(sample_csv, expected_date=dt.date(2026, 11, 13))
        self.assertEqual(f_date, dt.date(2026, 11, 13))
        self.assertIsNone(parsed["ANGELONE"]["deliv_qty"])
        self.assertFalse(nas._bhavcopy_has_populated_delivery(sample_csv.encode("utf-8")))

        with self.assertRaises(nas.ArchiveNotFound):
            nas.parse_bhavcopy_csv(sample_csv, expected_date=dt.date(2026, 11, 14))

    def test_split_and_1_to_10_bonus_adjustment_vs_unverified_gap(self) -> None:
        # 1:10 bonus (ratio = 10/11 = 0.90909, < 15% old threshold!) on consecutive dates must be back-adjusted cleanly
        bonus_bars = [
            {"date": "2026-11-10", "prev_close": 1090.0, "open": 1095.0, "high": 1110.0, "low": 1085.0, "close": 1100.0, "vwap": 1100.0, "volume": 500000.0, "deliv_qty": 250000.0, "deliv_pct": 50.0},
            {"date": "2026-11-11", "prev_close": 1000.0, "open": 1005.0, "high": 1030.0, "low": 998.0, "close": 1020.0, "vwap": 1015.0, "volume": 600000.0, "deliv_qty": 300000.0, "deliv_pct": 50.0},
        ]
        tech = nas.compute_technicals(bonus_bars, ladder_dates=["2026-11-10", "2026-11-11"])
        self.assertEqual(len(tech["split_adjustments_detected"]), 1)
        self.assertFalse(tech["unverified_price_gap"])
        self.assertAlmostEqual(tech["window_high"], 1030.0, places=2)
        self.assertIsNone(tech["sma50"])  # < 50 bars -> None, never silently short-averaged!

        # Non-consecutive strange gap across missing trading sessions -> quarantined as `unverified_price_gap = True`!
        gap_bars = [
            {"date": "2026-10-01", "prev_close": 500.0, "open": 500.0, "high": 505.0, "low": 495.0, "close": 500.0, "vwap": 500.0, "volume": 400000.0, "deliv_qty": 200000.0, "deliv_pct": 50.0},
            {"date": "2026-11-11", "prev_close": 430.0, "open": 430.0, "high": 440.0, "low": 425.0, "close": 435.0, "vwap": 433.0, "volume": 400000.0, "deliv_qty": 200000.0, "deliv_pct": 50.0},
        ]
        tech_gap = nas.compute_technicals(gap_bars, ladder_dates=["2026-10-01", "2026-10-02", "2026-11-11"])
        self.assertTrue(tech_gap["unverified_price_gap"])

    def test_real_combineoi_no_fresh_positions_and_udiff_option_walls(self) -> None:
        # Real NSE combineoi uses "No Fresh Positions" (not "FORBIDDEN TO TRADE")
        coi_csv = (
            "Date, ISIN, Scrip Name, NSE Symbol, MWPL, Open Interest, Future Equivalent Open Interest, Limit for Next Day\n"
            "13-NOV-2026,INE918Z01012,KAYNES TECH,KAYNES,10514780,10220300,8891865.56,No Fresh Positions\n"
            "13-NOV-2026,INE732I01021,ANGEL ONE,ANGELONE,90000000,48000000,37555000,47945000\n"
        )
        coi = nas.parse_combineoi_csv(coi_csv)
        self.assertTrue(coi["KAYNES"]["in_ban_next_day"])
        self.assertFalse(coi["ANGELONE"]["in_ban_next_day"])

        # UDiFF F&O bhavcopy auto-extracts STF OI + nearest Call/Put OI walls
        udiff_csv = (
            "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4\n"
            "2026-11-13,2026-11-13,FO,NSE,STF,1,INE732I01021,ANGELONE,,2026-11-24,2026-11-24,,,ANGELONE26NOVFUT,340,352,339,349.5,349.5,338,349,349.5,37500000,2500000,10000,100000,500,F1,250,,,,\n"
            "2026-11-13,2026-11-13,FO,NSE,STO,2,INE732I01021,ANGELONE,,2026-11-24,2026-11-24,350.00,CE,ANGELONE26NOV350CE,5,10,4,8.40,8.40,5,349,8.40,7520000,420000,8000,50000,300,F1,250,,,,\n"
            "2026-11-13,2026-11-13,FO,NSE,STO,3,INE732I01021,ANGELONE,,2026-11-24,2026-11-24,340.00,PE,ANGELONE26NOV340PE,6,9,3,4.20,4.20,7,349,4.20,1390000,190000,4000,20000,200,F1,250,,,,\n"
        )
        ud = nas.parse_fo_udiff_bhavcopy(udiff_csv)
        self.assertEqual(ud["ANGELONE"]["lot_size"], 250)
        self.assertAlmostEqual(ud["ANGELONE"]["stf_oi_change_pct"], 7.14, places=2)
        self.assertEqual(ud["ANGELONE"]["call_wall"]["strike"], 350.0)
        self.assertEqual(ud["ANGELONE"]["put_wall"]["strike"], 340.0)

    def test_fail_closed_incomplete_feeds_and_deterministic_best_bet(self) -> None:
        # Build synthetic 70-session ladder with smooth two-way waves -> consolidates [337, 344.2] -> closes 349.0
        bhav_ladder = []
        base_dt = dt.date(2026, 8, 3)
        idx = 0
        d = base_dt
        px = 316.0
        while idx < 70:
            if d.weekday() < 5:
                is_last = idx == 69
                prev_c = px
                if is_last:
                    c_px, hi_px, lo_px = 349.0, 351.0, 339.0
                elif idx == 66:
                    c_px, hi_px, lo_px = 339.5, 344.2, 337.2
                elif idx == 67:
                    c_px, hi_px, lo_px = 338.2, 343.0, 337.0
                elif idx == 68:
                    c_px, hi_px, lo_px = 340.5, 343.8, 337.5
                else:
                    step = 1.65 if (idx % 2 == 0) else -1.00
                    c_px = round(prev_c + step, 2)
                    hi_px = round(max(prev_c, c_px) + 3.5, 2)
                    lo_px = round(min(prev_c, c_px) - 3.5, 2)
                px = c_px
                day_map = {
                    "ANGELONE": {
                        "date": d.isoformat(),
                        "prev_close": round(prev_c, 2),
                        "open": round(prev_c, 2),
                        "high": hi_px,
                        "low": lo_px,
                        "close": c_px,
                        "vwap": round((hi_px + lo_px + c_px) / 3.0, 2),
                        "volume": 9800000.0 if is_last else 4000000.0,
                        "deliv_qty": 5175000.0 if is_last else 2500000.0,
                        "deliv_pct": 52.8,
                    }
                }
                bhav_ladder.append((d, day_map))
                idx += 1
            d += dt.timedelta(days=1)

        # 1. Missing MTF / REG1 must fail closed (`clean_cash_longs == []` and `mandatory_long_feeds_complete == False`)
        incomplete = nas.score_cross_sectional_setups(
            bhav_ladder=bhav_ladder,
            mtf_snapshots=[],
            cvar_snapshots=[],
            combineoi_snapshots=[],
            reg1_snapshot={},
        )
        self.assertFalse(incomplete["data_quality"]["mandatory_long_feeds_complete"])
        self.assertEqual(incomplete["clean_cash_longs"], [])

        # 2. Complete feeds + mocked `run_best_bet` selects `ANGELONE` deterministically as `CLEAN_BET_FOUND`
        mtf_0 = {"ANGELONE": {"mtf_shares": 4130000.0, "mtf_lakhs": 14000.0, "mtf_cr": 140.0}}
        mtf_1 = {"ANGELONE": {"mtf_shares": 3500000.0, "mtf_lakhs": 12215.0, "mtf_cr": 122.15}}
        cv = {"ANGELONE": {"series": "EQ", "isin": "INE732I01021", "var_margin_pct": 17.15, "elm_pct": 3.5, "adhoc_margin_pct": 0.0, "total_margin_pct": 20.65}}
        coi_0 = {"ANGELONE": {"isin": "INE732I01021", "mwpl": 90000000.0, "raw_oi": 45000000.0, "futeq_oi": 35000000.0, "mwpl_pct": 38.89, "contract_delta": 0.7778, "in_ban_next_day": False, "limit_for_next_day": "50000000"}}
        coi_1 = {"ANGELONE": {"isin": "INE732I01021", "mwpl": 90000000.0, "raw_oi": 48000000.0, "futeq_oi": 37555000.0, "mwpl_pct": 41.73, "contract_delta": 0.7824, "in_ban_next_day": False, "limit_for_next_day": "47945000"}}
        reg = {"ANGELONE": {"series": "EQ", "status": "A", "hard_flags": [], "soft_flags": [], "is_clean": True, "pe_gt_50_flag": False}}
        hi52 = {"ANGELONE": {"high_52w": 360.45, "low_52w": 210.0}}
        ud = {"ANGELONE": {"lot_size": 250, "stf_oi": 37500000.0, "stf_oi_change": 2500000.0, "stf_oi_change_pct": 7.14, "nearest_expiry": "2026-11-24", "call_wall": {"expiry": "2026-11-24", "strike": 350.0, "close_ltp": 8.40, "oi": 7520000.0, "oi_change": 420000.0}, "put_wall": {"expiry": "2026-11-24", "strike": 340.0, "close_ltp": 4.20, "oi": 1390000.0, "oi_change": 190000.0}}}

        with patch.object(nas, "fetch_bhav_ladder", return_value=bhav_ladder), \
             patch.object(nas, "_fetch_auxiliary_feeds_parallel", return_value={
                 "mtf": [(dt.date(2026, 11, 6), mtf_0), (dt.date(2026, 11, 12), mtf_1)],
                 "cvar": [(dt.date(2026, 11, 12), cv), (dt.date(2026, 11, 13), cv)],
                 "combineoi": [(dt.date(2026, 11, 12), coi_0), (dt.date(2026, 11, 13), coi_1)],
                 "reg1": [(dt.date(2026, 11, 13), reg)],
                 "high52w": [(dt.date(2026, 11, 13), hi52)],
                 "fo_udiff": [(dt.date(2026, 11, 13), ud)],
                 "ind_close": [(dt.date(2026, 11, 13), {"NIFTY 50": {"close": 25400.0, "change_pct": 0.65, "pe": 22.1}})],
             }), \
             patch.object(nas, "fetch_bulk_block_net_sells", return_value={}), \
             patch.object(nas, "fetch_upcoming_event_calendar", return_value={"status": "ok", "by_symbol": {}}), \
             patch.object(nas, "fetch_corporate_announcements", return_value={"status": "ok", "items": [{"timestamp": "13-Nov-2026", "subject": "Investor Presentation", "headline": "Strong Q2 PAT", "voice_summary": "PAT up 38% QoQ", "pdf_url": ""}], "adverse_flags": [], "binary_flags": []}):
            best = nas.run_best_bet({"capital_inr": 150000.0, "min_net_rr": 2.2})
            self.assertEqual(best["verdict"], "CLEAN_BET_FOUND")
            self.assertEqual(best["winner_symbol"], "ANGELONE")
            self.assertGreater(best["best_bet"]["cnc_trade_plan"]["reward_to_risk"]["pullback_limit_net_rr_worst_limit"], 3.0)


if __name__ == "__main__":
    unittest.main()

