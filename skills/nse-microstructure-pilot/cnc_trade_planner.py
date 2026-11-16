#!/usr/bin/env python3
"""
NSE Microstructure Pilot v2 — Deterministic Equity CNC / Intraday Trade Planner,
Effective-Dated Four-Segment Indian Statutory Charges Engine & Option Exit Solver.

Zero external dependencies (Python 3.8+ standard library; sub-millisecond execution).

CORE CAPABILITIES:
1. Effective-Dated Zerodha + NSE Statutory Charges (`compute_indian_charges`):
   Covers `CNC_DELIVERY` (incl. Rs 15.34 CDSL DP sell charge), `MIS_INTRADAY`
   (order-level Rs 20 / 0.03% cap), `NFO_FUTURES` (Post-Budget 2026 0.05% sell STT &
   min(Rs 20, 0.03%) per-order brokerage), and `NFO_OPTIONS` (Post-Budget 2026 0.15%
   sell-premium STT), plus contract-note whole-rupee STT rounding metadata.
2. Monotonic Integer-Tick Option Net-Profit Exit Solver (`solve_option_exit_for_net_profit`):
   Exact integer-tick bracketing + verification across 0.05 and 0.01 option ticks,
   positive/negative (loss-minimizing) net rupee targets, and Zerodha's 3.0% NFO GTT
   trigger-distance admissibility gate.
3. Two-Tranche CNC Execution & Protective Exit Planner (`plan_cnc_trade`):
   - Fail-closed hygiene, margin, MTF-disappearance, and binary-event gates.
   - All 6 NSE equity price-slab ticks (Rs 0.01 / 0.05 / 0.10 / 0.50 / 1.00 / 5.00).
   - Overhead Call-Wall + Call-Writer Breakeven (`strike + call_ltp`) & 52W-High gate.
   - Strict long geometry validation (`0 < stop_lim < stop_trig < entry < tgt_lim <= tgt_trig`),
     strict capital/risk-budget flooring (never inflates user capital), independent Tranche-2
     stop & conservative limit-to-limit Net-R:R gate, and suppression of order templates
     whenever any mandatory gate fails.
   - Broker-valid Zerodha GTT templates (`last_price`, 0.25% equity trigger spacing,
     buy `limit >= trigger`, alphanumeric tags) + T+0 intraday `DAY CNC SL` template.
4. NSE CAS-Aware Intraday Pulse State Machine (`evaluate_intraday_pulse`):
   Respects NSE's 3-Aug-2026 Closing Auction Session (`15:15 IST` continuous cutoff for
   F&O stocks), requires VWAP + Futures OI + Call-Wall OI confirmation for Tranche-2
   breakouts (whether T1 is open or already filled), tracks partial-fill `unprotected_qty`,
   and guarantees EOD schedule stop at `>= 15:31 IST`.
"""

from __future__ import annotations

import json
import math
import re
import sys
from typing import Any, Dict, List, Optional, Tuple


CDSL_DP_CHARGE_WITH_GST = 15.34  # Rs 13.00 + 18% GST per scrip per sell day on Zerodha CNC
GST_RATE = 0.18

# Effective 1-Apr-2026 (Finance Act 2026) + NSE/SEBI schedule
RATES_EFFECTIVE_DATE = "2026-04-01"
STT_CNC_RATE = 0.0010          # 0.10% on both buy & sell delivery
STT_MIS_SELL_RATE = 0.00025    # 0.025% on intraday sell
STT_FUT_SELL_RATE = 0.0005     # 0.05% on futures sell turnover (effective 1-Apr-2026)
STT_OPT_SELL_RATE = 0.0015     # 0.15% on option premium sell turnover (effective 1-Apr-2026)


def sanitize_kite_tag(prefix: str, suffix: str = "T1") -> str:
    """Zerodha Kite order tags allow max 20 alphanumeric characters."""
    clean_pre = re.sub(r"[^A-Za-z0-9]", "", str(prefix).upper())[:12] or "TRADE"
    clean_suf = re.sub(r"[^A-Za-z0-9]", "", str(suffix).upper())[:6]
    return f"{clean_pre}{clean_suf}"[:20]


def infer_equity_tick(reference_price: float) -> float:
    """
    Infers NSE CM equity tick size across all 6 exchange price slabs
    (keyed off prior-month closing reference price when available, else spot):
      < Rs 250          -> Rs 0.01
      Rs 250 - < 1,000  -> Rs 0.05
      Rs 1,000 - < 5,000-> Rs 0.10
      Rs 5,000 - <10,000-> Rs 0.50
      Rs 10,000- <20,000-> Rs 1.00
      >= Rs 20,000      -> Rs 5.00
    Always prefer live Kite instrument `tick_size` when available.
    """
    px = abs(float(reference_price))
    if px < 250.0:
        return 0.01
    if px < 1000.0:
        return 0.05
    if px < 5000.0:
        return 0.10
    if px < 10000.0:
        return 0.50
    if px < 20000.0:
        return 1.00
    return 5.00


def round_to_tick(price: float, tick: float = 0.05, direction: str = "nearest") -> float:
    if not math.isfinite(price) or not math.isfinite(tick) or tick <= 0:
        return round(max(0.01, float(price)), 2)
    scaled = price / tick
    if direction == "down":
        steps = math.floor(scaled + 1e-9)
    elif direction == "up":
        steps = math.ceil(scaled - 1e-9)
    else:
        steps = round(scaled)
    steps = max(1, int(steps))
    decimals = 2 if abs(round(tick * 100) - tick * 100) < 1e-6 else 4
    return round(steps * tick, decimals)


def min_zerodha_equity_gtt_gap(ltp: float, tick: float) -> float:
    """Zerodha equity GTT triggers must be >= 0.25% away from LTP (and >= Rs 0.09 below Rs 50)."""
    pct_gap = float(ltp) * 0.00255  # tiny safety pad above 0.25%
    floor_gap = 0.09 if ltp < 50.0 else tick * 2
    return max(pct_gap, floor_gap, tick)


def _leg_brokerage_pct_capped(turnover: float, orders: int, rate: float = 0.0003, cap: float = 20.0) -> float:
    if turnover <= 0 or orders <= 0:
        return 0.0
    n_ord = max(1, int(orders))
    per_ord_turn = turnover / n_ord
    return n_ord * min(cap, rate * per_ord_turn)


def compute_indian_charges(
    segment: str,
    buy_price: float,
    sell_price: float,
    quantity: int,
    num_orders: int = 2,
    buy_orders: Optional[int] = None,
    sell_orders: Optional[int] = None,
    include_dp_charge: bool = True,
    stt_opt_sell_rate: float = STT_OPT_SELL_RATE,
    round_stt_rupee: bool = False,
) -> Dict[str, Any]:
    """
    Computes itemized Zerodha + NSE statutory charges (effective 1-Apr-2026 rates) across:
      - CNC_DELIVERY
      - MIS_INTRADAY
      - NFO_FUTURES
      - NFO_OPTIONS
    """
    seg = str(segment).strip().upper()
    qty = max(0, int(quantity))
    b_px = max(0.0, float(buy_price))
    s_px = max(0.0, float(sell_price))
    if not (math.isfinite(b_px) and math.isfinite(s_px)):
        raise ValueError("Prices must be finite non-negative numbers.")

    buy_turn = b_px * qty
    sell_turn = s_px * qty
    total_turn = buy_turn + sell_turn

    if qty == 0 or total_turn == 0.0:
        return {
            "rates_effective_date": RATES_EFFECTIVE_DATE,
            "segment": seg,
            "quantity": qty,
            "buy_turnover": 0.0,
            "sell_turnover": 0.0,
            "brokerage": 0.0,
            "stt": 0.0,
            "contract_note_stt_inr": 0,
            "exchange_txn": 0.0,
            "sebi_ipft": 0.0,
            "stamp_duty": 0.0,
            "gst": 0.0,
            "dp_charge": 0.0,
            "total_charges": 0.0,
            "per_unit_charges": 0.0,
        }

    has_buy = buy_turn > 0
    has_sell = sell_turn > 0
    if buy_orders is None and sell_orders is None:
        tot_ord = max(1, int(num_orders))
        if has_buy and has_sell:
            b_ord = max(1, tot_ord // 2)
            s_ord = max(1, tot_ord - b_ord)
        elif has_buy:
            b_ord, s_ord = tot_ord, 0
        else:
            b_ord, s_ord = 0, tot_ord
    else:
        b_ord = int(buy_orders or (1 if has_buy else 0))
        s_ord = int(sell_orders or (1 if has_sell else 0))

    dp_charge = 0.0
    if seg in ("CNC", "CNC_DELIVERY", "EQUITY_DELIVERY"):
        seg = "CNC_DELIVERY"
        brokerage = 0.0
        stt_raw = STT_CNC_RATE * total_turn
        exchange_txn = 0.0000297 * total_turn
        sebi_ipft = 0.0000020 * total_turn  # Rs 10/Cr SEBI + Rs 10/Cr NSE IPFT
        stamp_duty = 0.00015 * buy_turn
        if include_dp_charge and has_sell:
            dp_charge = CDSL_DP_CHARGE_WITH_GST
    elif seg in ("MIS", "MIS_INTRADAY", "EQUITY_INTRADAY"):
        seg = "MIS_INTRADAY"
        brokerage = _leg_brokerage_pct_capped(buy_turn, b_ord) + _leg_brokerage_pct_capped(sell_turn, s_ord)
        stt_raw = STT_MIS_SELL_RATE * sell_turn
        exchange_txn = 0.0000297 * total_turn
        sebi_ipft = 0.0000020 * total_turn
        stamp_duty = 0.00003 * buy_turn
    elif seg in ("FUT", "NFO_FUTURES", "FUTURES"):
        seg = "NFO_FUTURES"
        brokerage = _leg_brokerage_pct_capped(buy_turn, b_ord) + _leg_brokerage_pct_capped(sell_turn, s_ord)
        stt_raw = STT_FUT_SELL_RATE * sell_turn
        exchange_txn = 0.0000173 * total_turn
        sebi_ipft = 0.0000060 * total_turn  # Rs 10/Cr SEBI + Rs 50/Cr F&O IPFT
        stamp_duty = 0.00002 * buy_turn
    elif seg in ("OPT", "NFO_OPTIONS", "OPTIONS"):
        seg = "NFO_OPTIONS"
        brokerage = 20.0 * ((b_ord if has_buy else 0) + (s_ord if has_sell else 0))
        stt_raw = float(stt_opt_sell_rate) * sell_turn
        exchange_txn = 0.0003503 * total_turn
        sebi_ipft = 0.0000060 * total_turn
        stamp_duty = 0.00003 * buy_turn
    else:
        raise ValueError(f"Unsupported segment '{segment}'. Choose CNC_DELIVERY, MIS_INTRADAY, NFO_FUTURES, or NFO_OPTIONS.")

    stt = float(round(stt_raw)) if round_stt_rupee else stt_raw
    gst = GST_RATE * (brokerage + exchange_txn + sebi_ipft)
    total_charges = brokerage + stt + exchange_txn + sebi_ipft + stamp_duty + gst + dp_charge
    return {
        "rates_effective_date": RATES_EFFECTIVE_DATE,
        "segment": seg,
        "quantity": qty,
        "buy_turnover": round(buy_turn, 2),
        "sell_turnover": round(sell_turn, 2),
        "brokerage": round(brokerage, 2),
        "stt": round(stt, 2),
        "contract_note_stt_inr": int(round(stt_raw)),
        "exchange_txn": round(exchange_txn, 2),
        "sebi_ipft": round(sebi_ipft, 2),
        "stamp_duty": round(stamp_duty, 2),
        "gst": round(gst, 2),
        "dp_charge": round(dp_charge, 2),
        "total_charges": round(total_charges, 2),
        "per_unit_charges": round(total_charges / qty, 4),
    }


def _option_net_pnl(side: str, entry: float, exit_px: float, qty: int, num_orders: int, stt_opt_sell_rate: float) -> Tuple[float, float, Dict[str, Any]]:
    if side == "SHORT":
        ch = compute_indian_charges("NFO_OPTIONS", exit_px, entry, qty, num_orders=num_orders, stt_opt_sell_rate=stt_opt_sell_rate)
        gross = (entry - exit_px) * qty
    else:
        ch = compute_indian_charges("NFO_OPTIONS", entry, exit_px, qty, num_orders=num_orders, stt_opt_sell_rate=stt_opt_sell_rate)
        gross = (exit_px - entry) * qty
    return gross, gross - ch["total_charges"], ch


def solve_option_exit_for_net_profit(
    position_side: str,
    entry_price: float,
    quantity: int,
    target_net_inr: float,
    current_ltp: Optional[float] = None,
    tick_size: float = 0.05,
    num_orders: int = 2,
    stt_opt_sell_rate: float = STT_OPT_SELL_RATE,
) -> Dict[str, Any]:
    """
    Exact monotonic integer-tick solver for the option exit price required to realize
    at least `target_net_inr` (supports both positive profit goals and negative loss-cap
    goals) AFTER all round-trip Zerodha + NSE statutory charges, plus Zerodha's 3.0%
    NFO GTT trigger-spacing check.
    """
    side = str(position_side).strip().upper()
    if side not in ("SHORT", "LONG"):
        raise ValueError("position_side must be 'SHORT' or 'LONG'.")
    qty = int(quantity)
    entry = float(entry_price)
    target = float(target_net_inr)
    tick = float(tick_size)
    if qty <= 0 or not (math.isfinite(entry) and entry > 0) or not (math.isfinite(tick) and tick > 0) or not math.isfinite(target):
        raise ValueError("entry_price, quantity, and tick_size must be finite positive numbers.")

    decimals = 2 if abs(round(tick * 100) - tick * 100) < 1e-6 else 4

    if side == "SHORT":
        # Net PnL decreases monotonically as buyback tick index increases (min_tick = 1)
        min_px = round(tick, decimals)
        _, max_net, c_best = _option_net_pnl("SHORT", entry, min_px, qty, num_orders, stt_opt_sell_rate)
        if max_net + 1e-9 < target:
            return {
                "feasible": False,
                "reason": "TARGET_EXCEEDS_MAX_POSSIBLE_SHORT_OPTION_PROFIT",
                "position_side": side,
                "entry_price": entry,
                "quantity": qty,
                "tick_size": tick,
                "target_net_inr": target,
                "best_possible_exit_price": min_px,
                "max_possible_net_inr": round(max_net, 2),
                "charges_at_best_exit": c_best["total_charges"],
            }
        # Find highest tick index `hi` where net < target, then binary search largest index `k` with net >= target
        lo_k = 1
        hi_k = max(2, int(math.ceil((entry + max(0.0, -target) / qty) / tick)) + 4)
        while True:
            _, net_hi, _ = _option_net_pnl("SHORT", entry, round(hi_k * tick, decimals), qty, num_orders, stt_opt_sell_rate)
            if net_hi + 1e-9 < target:
                break
            hi_k *= 2
            if hi_k > 10_000_000:
                break
        while lo_k < hi_k - 1:
            mid_k = (lo_k + hi_k) // 2
            _, net_m, _ = _option_net_pnl("SHORT", entry, round(mid_k * tick, decimals), qty, num_orders, stt_opt_sell_rate)
            if net_m + 1e-9 >= target:
                lo_k = mid_k
            else:
                hi_k = mid_k
        cand_px = round(lo_k * tick, decimals)
        gross, net, ch = _option_net_pnl("SHORT", entry, cand_px, qty, num_orders, stt_opt_sell_rate)
    else:
        # LONG option: Net PnL increases monotonically as sell tick index increases
        lo_k = 1
        _, net_lo, _ = _option_net_pnl("LONG", entry, round(lo_k * tick, decimals), qty, num_orders, stt_opt_sell_rate)
        if net_lo + 1e-9 >= target:
            cand_k = 1
        else:
            hi_k = max(2, int(math.ceil((entry + max(0.0, target) / qty) / tick)) + 10)
            while True:
                _, net_hi, _ = _option_net_pnl("LONG", entry, round(hi_k * tick, decimals), qty, num_orders, stt_opt_sell_rate)
                if net_hi + 1e-9 >= target:
                    break
                hi_k *= 2
                if hi_k > 50_000_000:
                    return {
                        "feasible": False,
                        "reason": "TARGET_UNREACHABLE_WITHIN_PRICE_BOUNDS",
                        "position_side": side,
                        "entry_price": entry,
                        "quantity": qty,
                        "tick_size": tick,
                        "target_net_inr": target,
                    }
            while lo_k < hi_k - 1:
                mid_k = (lo_k + hi_k) // 2
                _, net_m, _ = _option_net_pnl("LONG", entry, round(mid_k * tick, decimals), qty, num_orders, stt_opt_sell_rate)
                if net_m + 1e-9 >= target:
                    hi_k = mid_k
                else:
                    lo_k = mid_k
            cand_k = hi_k
        cand_px = round(cand_k * tick, decimals)
        gross, net, ch = _option_net_pnl("LONG", entry, cand_px, qty, num_orders, stt_opt_sell_rate)

    if net + 1e-7 < target:
        return {
            "feasible": False,
            "reason": "POST_SOLVE_VERIFICATION_FAILED",
            "position_side": side,
            "entry_price": entry,
            "quantity": qty,
            "tick_size": tick,
            "target_net_inr": target,
        }

    immediately_executable = False
    gtt_admissible = None
    execution_method = "NFO_GTT_OR_LIMIT"
    if current_ltp is not None:
        ltp = float(current_ltp)
        if side == "SHORT":
            immediately_executable = ltp <= cand_px + 1e-9
        else:
            immediately_executable = ltp >= cand_px - 1e-9

        # Zerodha NFO GTT requires >= 3.0% distance from current LTP
        rel_gap = abs(cand_px - ltp) / ltp if ltp > 0 else 0.0
        gtt_admissible = (not immediately_executable) and (rel_gap >= 0.0305)
        if immediately_executable:
            execution_method = "PLACE_IMMEDIATE_LIMIT_ORDER"
        elif not gtt_admissible:
            execution_method = "USE_RESTING_DAY_LIMIT_ORDER_WITHIN_3PCT_GTT_BAND"
        else:
            execution_method = "NFO_GTT_ELIGIBLE"

    return {
        "feasible": True,
        "position_side": side,
        "entry_price": entry,
        "quantity": qty,
        "tick_size": tick,
        "target_net_inr": target,
        "current_ltp": current_ltp,
        "recommended_exit_trigger": cand_px,
        "recommended_exit_limit": cand_px,
        "gross_pnl_inr": round(gross, 2),
        "total_charges_inr": ch["total_charges"],
        "net_pnl_inr": round(net, 2),
        "immediately_executable_at_ltp": immediately_executable,
        "nfo_gtt_3pct_admissible": gtt_admissible,
        "recommended_execution_method": execution_method,
    }


def _scenario_row_cnc(label: str, entry_px: float, exit_px: float, qty: int) -> Dict[str, Any]:
    if qty <= 0:
        return {
            "scenario": label,
            "entry_price": round(entry_px, 4),
            "exit_price": round(exit_px, 4),
            "quantity": 0,
            "gross_pnl_inr": 0.0,
            "charges_inr": 0.0,
            "net_pnl_inr": 0.0,
            "net_return_pct": 0.0,
        }
    ch = compute_indian_charges("CNC_DELIVERY", entry_px, exit_px, qty, include_dp_charge=True)
    gross = (exit_px - entry_px) * qty
    net = gross - ch["total_charges"]
    return {
        "scenario": label,
        "entry_price": round(entry_px, 4),
        "exit_price": round(exit_px, 4),
        "quantity": qty,
        "gross_pnl_inr": round(gross, 2),
        "charges_inr": ch["total_charges"],
        "net_pnl_inr": round(net, 2),
        "net_return_pct": round((net / (entry_px * qty)) * 100.0, 2) if entry_px * qty > 0 else 0.0,
    }


def build_protective_exit_templates(
    symbol: str,
    live_ltp: float,
    quantity: int,
    stop_trigger: float,
    stop_limit: float,
    target_trigger: float,
    target_limit: float,
    tick: float,
    t0_unsettled_fill: bool = True,
) -> Dict[str, Any]:
    """
    Constructs broker-valid post-fill protective exit templates sized to actual
    unprotected filled shares, enforcing Zerodha's 0.25% GTT spacing & T+0 CNC SL fallback.
    """
    qty = max(0, int(quantity))
    if qty == 0:
        return {"status": "NO_UNPROTECTED_SHARES", "templates": None}

    min_gap = min_zerodha_equity_gtt_gap(live_ltp, tick)
    stop_already_breached = live_ltp <= stop_trigger
    target_already_reached = live_ltp >= target_trigger
    gtt_lower_ok = stop_trigger <= (live_ltp - min_gap) and stop_limit <= stop_trigger
    gtt_upper_ok = target_trigger >= (live_ltp + min_gap) and target_limit <= target_trigger
    gtt_valid_now = (not stop_already_breached) and (not target_already_reached) and gtt_lower_ok and gtt_upper_ok

    if stop_already_breached:
        return {
            "status": "STOP_ALREADY_BREACHED_EXIT_IMMEDIATELY",
            "gtt_admissible_now": False,
            "immediate_exit_order": {
                "exchange": "NSE",
                "tradingsymbol": symbol,
                "transaction_type": "SELL",
                "product": "CNC",
                "order_type": "LIMIT",
                "validity": "DAY",
                "quantity": qty,
                "price": round_to_tick(min(live_ltp - 2 * tick, stop_limit), tick, "down"),
                "tag": sanitize_kite_tag(symbol, "EXIT"),
            },
        }
    if target_already_reached:
        return {
            "status": "TARGET_ALREADY_REACHED_BOOK_PROFIT",
            "gtt_admissible_now": False,
            "immediate_exit_order": {
                "exchange": "NSE",
                "tradingsymbol": symbol,
                "transaction_type": "SELL",
                "product": "CNC",
                "order_type": "LIMIT",
                "validity": "DAY",
                "quantity": qty,
                "price": round_to_tick(live_ltp - tick, tick, "down"),
                "tag": sanitize_kite_tag(symbol, "TP"),
            },
        }

    out: Dict[str, Any] = {
        "status": "PROTECTIVE_TEMPLATES_READY",
        "gtt_admissible_now": gtt_valid_now,
        "t0_settlement_note": (
            "Same-day (T+0) CNC fills sit in unsettled T1 holdings; without active CDSL DDPI/POA, "
            "use `intraday_day_cnc_sl_order` until 15:15/15:30 IST and arm `two_leg_sell_oco_gtt` once settled (or immediately if DDPI is active)."
            if t0_unsettled_fill
            else "Settled demat shares: arm `two_leg_sell_oco_gtt` directly."
        ),
        "intraday_day_cnc_sl_order": {
            "exchange": "NSE",
            "tradingsymbol": symbol,
            "transaction_type": "SELL",
            "product": "CNC",
            "order_type": "SL",
            "validity": "DAY",
            "quantity": qty,
            "trigger_price": stop_trigger,
            "price": stop_limit,
            "tag": sanitize_kite_tag(symbol, "SL"),
        },
    }
    if gtt_valid_now:
        out["two_leg_sell_oco_gtt"] = {
            "exchange": "NSE",
            "tradingsymbol": symbol,
            "transaction_type": "SELL",
            "product": "CNC",
            "trigger_type": "two-leg",
            "last_price": round(live_ltp, 4),
            "lower_trigger_value": stop_trigger,
            "lower_limit_price": stop_limit,
            "lower_quantity": qty,
            "upper_trigger_value": target_trigger,
            "upper_limit_price": target_limit,
            "upper_quantity": qty,
        }
    else:
        out["gtt_ineligible_reason"] = (
            f"GTT requires >=0.25% distance from LTP ({live_ltp:.2f} +/- {min_gap:.2f}); "
            "use `intraday_day_cnc_sl_order` now and arm GTT once price moves >0.25% from trigger."
        )
    return out


def plan_cnc_trade(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Plans a disciplined Two-Tranche CNC Equity Long setup with fail-closed data/hygiene
    checks, 6-slab NSE tick rounding, strict long geometry validation, both-tranche
    conservative Net-R:R gates, and broker-valid Zerodha order/SL/GTT templates.
    """
    symbol = str(params.get("symbol", "UNKNOWN")).strip().upper()
    position_side = str(params.get("position_side", "LONG")).strip().upper()
    if position_side != "LONG":
        return {
            "symbol": symbol,
            "position_side": position_side,
            "microstructure_verdict": "SHORT_NOT_SUPPORTED_IN_CNC",
            "entry_gate": "NO_TRADE_REJECTED",
            "rr_gate_passed": False,
            "reject_reasons": [
                "Overnight naked equity shorting is not permitted in CNC delivery; bearish setups require F&O derivatives (when not in ban) or intraday MIS."
            ],
            "kite_order_templates": None,
        }

    spot = float(params["spot"])
    if not math.isfinite(spot) or spot <= 0:
        raise ValueError("spot must be a finite positive price.")

    ref_px_for_tick = float(params.get("prior_month_close") or spot)
    tick = float(params["tick_size"]) if params.get("tick_size") is not None else infer_equity_tick(ref_px_for_tick)

    # Track whether mandatory structural inputs were genuinely supplied vs defaulted
    inputs_defaulted: List[str] = []
    for req_key in ("atr14", "ema20", "flag_high", "flag_low", "high_52w"):
        if params.get(req_key) is None:
            inputs_defaulted.append(req_key)

    atr14 = float(params["atr14"]) if params.get("atr14") is not None else max(spot * 0.025, tick * 10)
    rsi14 = float(params["rsi14"]) if params.get("rsi14") is not None else 55.0
    high_52w = float(params["high_52w"]) if params.get("high_52w") is not None else spot * 1.05
    ema20 = float(params["ema20"]) if params.get("ema20") is not None else spot * 0.96
    sma50 = float(params["sma50"]) if params.get("sma50") is not None else None
    sma100 = float(params["sma100"]) if params.get("sma100") is not None else None

    flag_high = float(params["flag_high"]) if params.get("flag_high") is not None else (spot - 0.40 * atr14)
    flag_low = float(params["flag_low"]) if params.get("flag_low") is not None else (flag_high - 0.65 * atr14)

    # Microstructure & Clearing provenance inputs (fail-closed when explicitly marked unknown)
    margin_known = bool(params.get("margin_known", True))
    reg1_known = bool(params.get("reg1_known", True))
    mtf_status = str(params.get("mtf_status", "ELIGIBLE_PRESENT")).strip().upper()
    is_fno_stock = bool(params.get("is_fno_stock", params.get("call_wall_strike") is not None))

    deliv_mult_10d = float(params["deliv_mult_10d"]) if params.get("deliv_mult_10d") is not None else 1.0
    mtf_5d_delta_shares = float(params["mtf_5d_delta_shares"]) if params.get("mtf_5d_delta_shares") is not None else 0.0
    mtf_exit_days = float(params["mtf_exit_days"]) if params.get("mtf_exit_days") is not None else 0.0
    fut_oi_change_pct = float(params["fut_oi_change_pct"]) if params.get("fut_oi_change_pct") is not None else 0.0
    adhoc_margin_pct = float(params["adhoc_margin_pct"]) if params.get("adhoc_margin_pct") is not None else 0.0
    total_margin_pct = float(params["total_margin_pct"]) if params.get("total_margin_pct") is not None else 20.0
    hard_flags: List[str] = list(params.get("hard_surveillance_flags") or [])
    soft_flags: List[str] = list(params.get("soft_surveillance_flags") or [])
    in_fno_ban = bool(params.get("in_fno_ban", False))
    upcoming_binary_event = params.get("upcoming_binary_event")
    net_bulk_block_sell_cr = float(params.get("net_bulk_block_sell_cr") or 0.0)
    allow_defaulted_structure = bool(params.get("allow_defaulted_structure", False))

    # Options OI Wall inputs
    call_wall_strike = float(params["call_wall_strike"]) if params.get("call_wall_strike") is not None else None
    call_wall_oi = float(params.get("call_wall_oi") or 0.0)
    call_wall_ltp = float(params.get("call_wall_ltp") or 0.0)
    put_wall_strike = float(params["put_wall_strike"]) if params.get("put_wall_strike") is not None else None
    put_wall_oi = float(params.get("put_wall_oi") or 0.0)

    # Capital & risk budget (NEVER silently inflate user capital!)
    capital_inr = params.get("capital_inr")
    if capital_inr is None:
        port_val = float(params.get("portfolio_value_inr") or 1_500_000.0)
        alloc_pct = float(params.get("allocation_pct") or 0.01)
        capital_inr = port_val * alloc_pct
    capital_inr = float(capital_inr)
    max_risk_inr = float(params["max_risk_inr"]) if params.get("max_risk_inr") is not None else None

    min_net_rr = float(params.get("min_net_rr") if params.get("min_net_rr") is not None else 2.2)
    min_t2_net_rr = float(params.get("min_t2_net_rr") if params.get("min_t2_net_rr") is not None else 1.5)

    # Step 1: Fail-Closed Hygiene, Data Completeness & Event Gate
    reject_reasons: List[str] = []
    caution_notes: List[str] = []
    conviction_tags: List[str] = []

    if not margin_known:
        reject_reasons.append("C_VAR1 clearing margin data missing/unknown (fail-closed).")
    if not reg1_known:
        reject_reasons.append("REG1_IND surveillance status missing/unknown (fail-closed).")
    if inputs_defaulted and not allow_defaulted_structure:
        reject_reasons.append(f"Mandatory price-structure inputs missing ({', '.join(inputs_defaulted)}); supply real bars/dossier.")
    if hard_flags:
        reject_reasons.append(f"REG1_IND hard surveillance flags active: {', '.join(hard_flags)}")
    if total_margin_pct >= 99.0 or adhoc_margin_pct >= 40.0 or total_margin_pct > 45.0:
        reject_reasons.append(
            f"Punitive C_VAR1 margin regime (Total={total_margin_pct:.2f}%, AdHoc={adhoc_margin_pct:.2f}%)"
        )
    if mtf_status == "DISAPPEARED_HALT_OR_RENAME":
        reject_reasons.append("Symbol disappeared from latest mrg_trading book vs prior snapshot (possible MTF halt or symbol change).")
    if upcoming_binary_event:
        reject_reasons.append(f"Upcoming binary corporate event within 5 sessions: {upcoming_binary_event}")
    if net_bulk_block_sell_cr >= 15.0:
        reject_reasons.append(f"Heavy net institutional/promoter bulk-block selling detected (Rs {net_bulk_block_sell_cr:.1f} Cr).")

    if in_fno_ban:
        caution_notes.append("Stock is in F&O Ban ('No Fresh Positions' in derivatives); cash delivery only.")
    if soft_flags:
        caution_notes.append(f"Soft surveillance notes: {', '.join(soft_flags)}")
    if mtf_exit_days >= 4.5 and mtf_5d_delta_shares > 0:
        caution_notes.append(
            f"Elevated retail MTF overhang ({mtf_exit_days:.1f} exit days with rising MTF leverage)."
        )

    if deliv_mult_10d >= 1.5 and mtf_status == "ELIGIBLE_PRESENT" and mtf_5d_delta_shares <= 0:
        conviction_tags.append("UNLEVERAGED_CASH_DELIVERY_PROXY")
    elif deliv_mult_10d >= 1.5:
        conviction_tags.append("HIGH_DELIVERY_SURGE")
    if is_fno_stock and fut_oi_change_pct >= 2.0:
        conviction_tags.append("FUTURES_OI_EXPANSION")

    if reject_reasons:
        micro_verdict = "REJECT_HYGIENE_DATA_OR_EVENT"
    elif caution_notes:
        micro_verdict = "MTF_OR_BAN_CAUTION"
    elif "UNLEVERAGED_CASH_DELIVERY_PROXY" in conviction_tags:
        micro_verdict = "CLEAN_INSTITUTIONAL_LONG"
    else:
        micro_verdict = "STANDARD_CASH_SETUP"

    # Step 2: Entry, Stop, Call-Writer Breakeven Breakout & Target Geometry
    # Put-wall anchor ONLY applies if put_wall sits inside [flag_low, flag_high] and strictly below spot
    pullback_anchor = flag_high - min(0.06 * atr14, 15 * tick)
    if (
        put_wall_strike is not None
        and flag_low < put_wall_strike <= flag_high
        and put_wall_strike <= spot - 2 * tick
        and abs(put_wall_strike - flag_high) <= 0.5 * atr14
    ):
        pullback_anchor = min(flag_high, max(put_wall_strike, flag_high - 0.08 * atr14))

    tranche_1_limit = round_to_tick(min(pullback_anchor, flag_high, spot - tick), tick, "down")
    stop_trigger = round_to_tick(flag_low - max(0.05 * atr14, 4 * tick), tick, "down")
    stop_limit_buffer = max(0.12 * atr14, 4 * tick)
    stop_limit = round_to_tick(stop_trigger - stop_limit_buffer, tick, "down")

    # Overhead resistance ceiling incorporates 52W High, Call OI Wall Strike, AND Call-Writer Breakeven
    overhead_ceilings = [high_52w]
    call_writer_breakeven = None
    if call_wall_strike is not None and call_wall_strike >= spot * 0.96:
        overhead_ceilings.append(call_wall_strike)
        if call_wall_ltp > 0:
            call_writer_breakeven = round(call_wall_strike + call_wall_ltp, 2)
            overhead_ceilings.append(call_writer_breakeven)

    breakout_base = max(overhead_ceilings)
    breakout_trigger_pre_cas = round_to_tick(breakout_base + max(3 * tick, 0.015 * atr14), tick, "up")
    t2_stop_trigger = round_to_tick(max(stop_trigger, breakout_trigger_pre_cas - 1.35 * atr14), tick, "down")
    t2_stop_limit = round_to_tick(t2_stop_trigger - stop_limit_buffer, tick, "down")

    explicit_target = params.get("target_price")
    if explicit_target is not None:
        swing_target_trigger = round_to_tick(float(explicit_target), tick, "nearest")
    else:
        swing_mult = float(params.get("swing_atr_mult") or 3.6)
        swing_target_trigger = round_to_tick(
            max(breakout_trigger_pre_cas + 2.2 * atr14, tranche_1_limit + swing_mult * atr14),
            tick,
            "down",
        )
    swing_target_limit = round_to_tick(swing_target_trigger - max(0.08 * atr14, 4 * tick), tick, "down")

    # Strict Long Geometry Invariant Check!
    geometry_valid = (
        flag_low < flag_high
        and 0.0 < stop_limit < stop_trigger < tranche_1_limit < swing_target_limit <= swing_target_trigger
        and spot > flag_low
    )
    if not geometry_valid and spot > stop_trigger:
        reject_reasons.append(
            f"Invalid long price geometry after tick rounding (stop_lim={stop_limit}, stop_trig={stop_trigger}, "
            f"entry={tranche_1_limit}, flag=[{flag_low}, {flag_high}], spot={spot}, target_lim={swing_target_limit})."
        )
        micro_verdict = "REJECT_INVALID_GEOMETRY"

    # Step 3: Evaluate Single-Share Economics & Tranche-2 Net R:R Gate First
    unit_t1_stop_lim = _scenario_row_cnc("UNIT_T1_STOP_LIM", tranche_1_limit, stop_limit, 100)
    unit_t1_tgt_lim = _scenario_row_cnc("UNIT_T1_TGT_LIM", tranche_1_limit, swing_target_limit, 100)
    t2_viable = (
        geometry_valid
        and t2_stop_limit < t2_stop_trigger < breakout_trigger_pre_cas < swing_target_limit
    )
    t2_net_rr_unit = 0.0
    if t2_viable:
        u_t2_stop = _scenario_row_cnc("UNIT_T2_STOP_LIM", breakout_trigger_pre_cas, t2_stop_limit, 100)
        u_t2_tgt = _scenario_row_cnc("UNIT_T2_TGT_LIM", breakout_trigger_pre_cas, swing_target_limit, 100)
        if u_t2_stop["net_pnl_inr"] < 0 and u_t2_tgt["net_pnl_inr"] > 0:
            t2_net_rr_unit = round(u_t2_tgt["net_pnl_inr"] / abs(u_t2_stop["net_pnl_inr"]), 2)
    enable_tranche_2 = t2_viable and (t2_net_rr_unit >= min_t2_net_rr)
    tranche_2_status = "ENABLED" if enable_tranche_2 else f"DISABLED_LOW_RR ({t2_net_rr_unit:.2f}x < {min_t2_net_rr:.2f}x)"

    # Step 4: Strict Capital-Capped & Risk-Capped Share Sizing (Floor, Never Overshoot!)
    buy_fee_factor = 1.0 + 0.0012  # ~0.118% CNC buy-side statutory charges pad
    if enable_tranche_2:
        pair_cost = (tranche_1_limit + breakout_trigger_pre_cas) * buy_fee_factor
        pairs = int(math.floor(capital_inr / pair_cost)) if pair_cost > 0 else 0
        if pairs >= 1:
            tranche_1_shares = pairs
            tranche_2_shares = pairs
        else:
            # Capital too small for 2 tranches -> fall back to single Tranche 1 if >= 1 share fits
            tranche_2_shares = 0
            tranche_2_status = "DISABLED_SMALL_CAPITAL_SINGLE_TRANCHE"
            tranche_1_shares = int(math.floor(capital_inr / (tranche_1_limit * buy_fee_factor)))
    else:
        tranche_2_shares = 0
        tranche_1_shares = int(math.floor(capital_inr / (tranche_1_limit * buy_fee_factor))) if tranche_1_limit > 0 else 0

    if max_risk_inr is not None and max_risk_inr > 0 and geometry_valid and tranche_1_shares > 0:
        per_sh_worst_loss_t1 = max(tick, (tranche_1_limit - stop_limit) * 1.003)
        if tranche_2_shares > 0:
            per_pair_loss = per_sh_worst_loss_t1 + max(tick, (breakout_trigger_pre_cas - t2_stop_limit) * 1.003)
            max_pairs = max(0, int(math.floor(max_risk_inr / per_pair_loss)))
            tranche_1_shares = min(tranche_1_shares, max_pairs)
            tranche_2_shares = min(tranche_2_shares, max_pairs)
        else:
            max_t1 = max(0, int(math.floor(max_risk_inr / per_sh_worst_loss_t1)))
            tranche_1_shares = min(tranche_1_shares, max_t1)

    total_shares = tranche_1_shares + tranche_2_shares
    insufficient_capital = total_shares < 1

    # Step 5: Exact 4-Row Net-After-Charges Scenario Table on Actual Sized Shares
    if geometry_valid and tranche_1_shares >= 1:
        row_stop_trig = _scenario_row_cnc("LOWER_STOP_AT_TRIGGER", tranche_1_limit, stop_trigger, tranche_1_shares)
        row_stop_lim = _scenario_row_cnc("LOWER_STOP_WORST_LIMIT", tranche_1_limit, stop_limit, tranche_1_shares)
        row_tgt_trig = _scenario_row_cnc("UPPER_TARGET_AT_TRIGGER", tranche_1_limit, swing_target_trigger, tranche_1_shares)
        row_tgt_lim = _scenario_row_cnc("UPPER_TARGET_AT_LIMIT", tranche_1_limit, swing_target_limit, tranche_1_shares)

        valid_loss_trig = row_stop_trig["net_pnl_inr"] < 0
        valid_loss_lim = row_stop_lim["net_pnl_inr"] < 0
        net_rr_trigger = (
            round(max(0.0, row_tgt_trig["net_pnl_inr"]) / abs(row_stop_trig["net_pnl_inr"]), 2)
            if valid_loss_trig
            else 0.0
        )
        net_rr_worst = (
            round(max(0.0, row_tgt_lim["net_pnl_inr"]) / abs(row_stop_lim["net_pnl_inr"]), 2)
            if valid_loss_lim
            else 0.0
        )

        # Tranche 2 actual Net R:R
        if tranche_2_shares >= 1:
            t2_s_lim = _scenario_row_cnc("T2_STOP_WORST_LIMIT", breakout_trigger_pre_cas, t2_stop_limit, tranche_2_shares)
            t2_t_lim = _scenario_row_cnc("T2_TARGET_AT_LIMIT", breakout_trigger_pre_cas, swing_target_limit, tranche_2_shares)
            net_rr_t2_worst = (
                round(max(0.0, t2_t_lim["net_pnl_inr"]) / abs(t2_s_lim["net_pnl_inr"]), 2)
                if t2_s_lim["net_pnl_inr"] < 0
                else 0.0
            )
        else:
            net_rr_t2_worst = 0.0

        # Comparison against naive market-chasing at spot
        if spot > stop_limit and spot < swing_target_limit:
            naive_stop = _scenario_row_cnc("CHASE_SPOT_STOP_LIM", spot, stop_limit, tranche_1_shares)
            naive_tgt = _scenario_row_cnc("CHASE_SPOT_TARGET_LIM", spot, swing_target_limit, tranche_1_shares)
            naive_net_rr = (
                round(max(0.0, naive_tgt["net_pnl_inr"]) / abs(naive_stop["net_pnl_inr"]), 2)
                if naive_stop["net_pnl_inr"] < 0
                else 0.0
            )
        else:
            naive_net_rr = 0.0
        scenarios_t1 = [row_stop_trig, row_stop_lim, row_tgt_trig, row_tgt_lim]
        roundtrip_charges_t1 = compute_indian_charges(
            "CNC_DELIVERY", tranche_1_limit, swing_target_limit, tranche_1_shares, include_dp_charge=True
        )
    else:
        net_rr_trigger = 0.0
        net_rr_worst = 0.0
        net_rr_t2_worst = 0.0
        naive_net_rr = 0.0
        scenarios_t1 = []
        roundtrip_charges_t1 = {"per_unit_charges": 0.0, "total_charges": 0.0}

    # Conservative limit-to-limit R:R governs mandatory eligibility!
    rr_passes = geometry_valid and (not insufficient_capital) and (net_rr_worst >= min_net_rr)
    if geometry_valid and (not insufficient_capital) and not rr_passes:
        caution_notes.append(
            f"Conservative limit-to-limit Net R:R ({net_rr_worst:.2f}x) is below minimum threshold ({min_net_rr:.2f}x)."
        )

    # Step 6: Pinning / Chasing / Eligibility Gate
    near_call_wall = (
        call_wall_strike is not None
        and call_wall_oi > 0
        and abs(spot - call_wall_strike) <= 0.65 * atr14
    )
    near_52w_high = spot < high_52w and (high_52w - spot) <= 1.15 * atr14
    overbought_rsi = rsi14 >= 70.0
    closing_window_label = "15:00-15:14_PRE_CAS" if is_fno_stock else "15:10-15:27_CONTINUOUS"

    if reject_reasons:
        entry_gate = "NO_TRADE_REJECTED"
    elif spot <= stop_trigger or not geometry_valid:
        entry_gate = "INVALIDATED_BELOW_STOP"
    elif insufficient_capital:
        entry_gate = "INSUFFICIENT_CAPITAL"
    elif not rr_passes:
        entry_gate = "REJECTED_LOW_NET_RR"
    elif spot >= breakout_trigger_pre_cas:
        entry_gate = f"ABOVE_BREAKOUT_WAIT_FOR_{closing_window_label}_CONFIRMATION"
    elif spot <= tranche_1_limit * 1.003:
        entry_gate = "ACTIONABLE_AT_PULLBACK_ZONE"
    elif near_call_wall or (near_52w_high and overbought_rsi):
        entry_gate = "DO_NOT_CHASE_REST_PULLBACK_LIMIT"
    else:
        entry_gate = "MID_RANGE_REST_PULLBACK_LIMIT"

    # Step 7: Emit Order Templates ONLY when every mandatory gate passes!
    eligible_for_orders = (
        not reject_reasons
        and geometry_valid
        and not insufficient_capital
        and rr_passes
        and entry_gate not in ("NO_TRADE_REJECTED", "INVALIDATED_BELOW_STOP", "INSUFFICIENT_CAPITAL", "REJECTED_LOW_NET_RR")
    )

    kite_templates: Optional[Dict[str, Any]] = None
    if eligible_for_orders:
        t1_buy_charges = compute_indian_charges("CNC_DELIVERY", tranche_1_limit, 0.0, tranche_1_shares, num_orders=1)
        t2_buy_charges = (
            compute_indian_charges("CNC_DELIVERY", breakout_trigger_pre_cas, 0.0, tranche_2_shares, num_orders=1)
            if tranche_2_shares > 0
            else {"total_charges": 0.0}
        )
        min_gap_spot = min_zerodha_equity_gtt_gap(spot, tick)
        # Persistent BUY GTT fallback: trigger <= spot - 0.25% gap AND limit_price >= trigger_value!
        buy_gtt_trigger = round_to_tick(min(tranche_1_limit, spot - min_gap_spot), tick, "down")
        buy_gtt_limit = round_to_tick(max(tranche_1_limit, buy_gtt_trigger), tick, "up")
        buy_gtt_admissible = buy_gtt_trigger <= (spot - min_gap_spot + 1e-9) and buy_gtt_limit >= buy_gtt_trigger

        protective_preview = build_protective_exit_templates(
            symbol=symbol,
            live_ltp=tranche_1_limit,
            quantity=tranche_1_shares,
            stop_trigger=stop_trigger,
            stop_limit=stop_limit,
            target_trigger=swing_target_trigger,
            target_limit=swing_target_limit,
            tick=tick,
            t0_unsettled_fill=True,
        )

        kite_templates = {
            "tranche_1_day_limit_order": {
                "exchange": "NSE",
                "tradingsymbol": symbol,
                "transaction_type": "BUY",
                "product": "CNC",
                "order_type": "LIMIT",
                "validity": "DAY",
                "quantity": tranche_1_shares,
                "price": tranche_1_limit,
                "tag": sanitize_kite_tag(symbol, "T1"),
            },
            "post_fill_protection_for_tranche_1": protective_preview,
            "post_close_unfilled_buy_gtt_fallback": (
                {
                    "exchange": "NSE",
                    "tradingsymbol": symbol,
                    "transaction_type": "BUY",
                    "product": "CNC",
                    "trigger_type": "single",
                    "last_price": round(spot, 4),
                    "trigger_value": buy_gtt_trigger,
                    "limit_price": buy_gtt_limit,
                    "quantity": tranche_1_shares,
                }
                if buy_gtt_admissible
                else {
                    "gtt_admissible_at_current_spot": False,
                    "note": "Pullback limit is within 0.25% of current spot; place regular DAY LIMIT order instead of GTT.",
                }
            ),
            "estimated_entry_charges_inr": round(t1_buy_charges["total_charges"] + t2_buy_charges["total_charges"], 2),
        }
        if tranche_2_shares > 0:
            kite_templates["tranche_2_conditional_breakout_order"] = {
                "window_ist": closing_window_label,
                "requires": "LTP >= breakout_trigger AND LTP >= VWAP AND Futures_OI_chg >= -0.5% AND Call_Wall_OI_chg <= +5%",
                "order": {
                    "exchange": "NSE",
                    "tradingsymbol": symbol,
                    "transaction_type": "BUY",
                    "product": "CNC",
                    "order_type": "LIMIT",
                    "validity": "DAY",
                    "quantity": tranche_2_shares,
                    "price": round_to_tick(breakout_trigger_pre_cas + 2 * tick, tick, "up"),
                    "tag": sanitize_kite_tag(symbol, "T2"),
                },
            }

    t1_outlay = round(tranche_1_limit * tranche_1_shares, 2)
    t2_outlay = round(breakout_trigger_pre_cas * tranche_2_shares, 2)

    return {
        "symbol": symbol,
        "is_fno_stock": is_fno_stock,
        "tick_size": tick,
        "inputs_defaulted": inputs_defaulted,
        "microstructure_verdict": micro_verdict,
        "entry_gate": entry_gate,
        "rr_gate_passed": rr_passes,
        "tranche_2_status": tranche_2_status,
        "conviction_tags": conviction_tags,
        "caution_notes": caution_notes,
        "reject_reasons": reject_reasons,
        "market_context": {
            "spot": spot,
            "ema20": round(ema20, 2),
            "sma50": round(sma50, 2) if sma50 is not None else None,
            "sma100": round(sma100, 2) if sma100 is not None else None,
            "rsi14": round(rsi14, 2),
            "atr14": round(atr14, 2),
            "high_52w": round(high_52w, 2),
            "flag_box": [round(flag_low, 2), round(flag_high, 2)],
            "call_wall_strike": call_wall_strike,
            "call_wall_oi": call_wall_oi,
            "call_writer_breakeven": call_writer_breakeven,
            "put_wall_strike": put_wall_strike,
            "put_wall_oi": put_wall_oi,
            "closing_breakout_session_window_ist": closing_window_label,
        },
        "sizing": {
            "capital_budget_inr": round(capital_inr, 2),
            "total_shares": total_shares,
            "tranche_1_shares": tranche_1_shares,
            "tranche_2_shares": tranche_2_shares,
            "tranche_1_outlay_inr": t1_outlay,
            "tranche_2_outlay_inr": t2_outlay,
            "full_two_tranche_principal_inr": round(t1_outlay + t2_outlay, 2),
            "cnc_roundtrip_charges_per_share_inr": roundtrip_charges_t1["per_unit_charges"],
        },
        "levels": {
            "tranche_1_pullback_limit_buy": tranche_1_limit,
            "tranche_2_pre_cas_breakout_buy": breakout_trigger_pre_cas,
            "structural_invalidation_stop_trigger": stop_trigger,
            "structural_invalidation_stop_limit": stop_limit,
            "tranche_2_stop_trigger": t2_stop_trigger,
            "tranche_2_stop_limit": t2_stop_limit,
            "swing_target_trigger": swing_target_trigger,
            "swing_target_limit": swing_target_limit,
        },
        "reward_to_risk": {
            "pullback_limit_net_rr_at_trigger": net_rr_trigger,
            "pullback_limit_net_rr_worst_limit": net_rr_worst,
            "tranche_2_breakout_net_rr_worst_limit": net_rr_t2_worst if tranche_2_shares > 0 else t2_net_rr_unit,
            "chasing_spot_net_rr_comparison": naive_net_rr,
            "min_required_net_rr": min_net_rr,
        },
        "kite_order_templates": kite_templates,
        "scenarios_tranche_1": scenarios_t1,
    }


def evaluate_intraday_pulse(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Evaluates live intraday tape + resting/filled order state for scheduled checks.
    Respects NSE's 3-Aug-2026 Closing Auction Session (`15:15 IST` continuous cutoff
    for F&O stocks), partial-fill `protected_qty` reconciliation, OI confirmation on
    breakouts, and unconditional EOD schedule stop at `>= 15:31 IST`.
    """
    symbol = str(params.get("symbol", "UNKNOWN")).strip().upper()
    is_fno = bool(params.get("is_fno_stock", True))
    spot_ltp = float(params["spot_ltp"])
    tick = float(params["tick_size"]) if params.get("tick_size") is not None else infer_equity_tick(spot_ltp)

    spot_vwap = float(params["spot_vwap"]) if params.get("spot_vwap") is not None else None
    day_high = float(params["day_high"]) if params.get("day_high") is not None else spot_ltp
    day_low = float(params["day_low"]) if params.get("day_low") is not None else spot_ltp
    buy_qty = float(params.get("buy_qty") or 0.0)
    sell_qty = float(params.get("sell_qty") or 0.0)

    tranche_1_limit = float(params["tranche_1_limit"])
    stop_trigger = float(params["stop_trigger"])
    stop_limit = float(params.get("stop_limit") or round_to_tick(stop_trigger - max(4 * tick, spot_ltp * 0.004), tick, "down"))
    breakout_trigger = float(params.get("breakout_trigger_pre_cas") or params["breakout_trigger_1515"])
    swing_target = float(params.get("swing_target") or (breakout_trigger * 1.06))
    swing_target_limit = float(params.get("swing_target_limit") or round_to_tick(swing_target - max(4 * tick, spot_ltp * 0.002), tick, "down"))
    flag_high = float(params.get("flag_high") or tranche_1_limit)

    order_status = str(params.get("order_status", "OPEN")).strip().upper()
    filled_qty = max(0, int(params.get("filled_qty") or 0))
    pending_qty = max(0, int(params.get("pending_qty") or 0))
    tranche_2_planned_qty = max(0, int(params.get("tranche_2_shares") or 0))
    tranche_2_filled_qty = max(0, int(params.get("tranche_2_filled_qty") or 0))
    total_open_qty = filled_qty + tranche_2_filled_qty

    if "protected_qty" in params and params["protected_qty"] is not None:
        protected_qty = max(0, int(params["protected_qty"]))
    else:
        protected_qty = total_open_qty if bool(params.get("has_protective_oco_gtt", False)) else 0
    unprotected_qty = max(0, total_open_qty - protected_qty)

    fut_oi = float(params["fut_oi"]) if params.get("fut_oi") is not None else None
    prev_fut_oi = float(params["prev_fut_oi"]) if params.get("prev_fut_oi") is not None else fut_oi
    call_wall_oi = float(params["call_wall_oi"]) if params.get("call_wall_oi") is not None else None
    prev_call_wall_oi = float(params["prev_call_wall_oi"]) if params.get("prev_call_wall_oi") is not None else call_wall_oi

    ist_hhmm = str(params.get("ist_hhmm", "10:12")).strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", ist_hhmm)
    if not m:
        raise ValueError(f"Invalid ist_hhmm '{ist_hhmm}'; expected HH:MM (24h IST).")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Out-of-range ist_hhmm '{ist_hhmm}'.")
    minutes_ist = hh * 60 + mm

    offer_bid_ratio = round(sell_qty / buy_qty, 2) if buy_qty > 0 else None
    above_vwap = (spot_ltp >= spot_vwap) if spot_vwap is not None else None
    fut_oi_delta_pct = (
        round(((fut_oi - prev_fut_oi) / prev_fut_oi) * 100.0, 2)
        if (fut_oi is not None and prev_fut_oi is not None and prev_fut_oi > 0)
        else None
    )
    call_oi_delta_pct = (
        round(((call_wall_oi - prev_call_wall_oi) / prev_call_wall_oi) * 100.0, 2)
        if (call_wall_oi is not None and prev_call_wall_oi is not None and prev_call_wall_oi > 0)
        else None
    )

    market_closed = minutes_ist >= (15 * 60 + 31)
    # Effective 3-Aug-2026: F&O continuous session ends at 15:15 IST (CAS 15:15-15:30)!
    if is_fno:
        in_breakout_window = (15 * 60 + 0) <= minutes_ist <= (15 * 60 + 14)
    else:
        in_breakout_window = (15 * 60 + 10) <= minutes_ist <= (15 * 60 + 27)

    oi_confirms_breakout = (
        (fut_oi_delta_pct is None or fut_oi_delta_pct >= -0.5)
        and (call_oi_delta_pct is None or call_oi_delta_pct <= 5.0)
    )
    vwap_confirms_breakout = (spot_vwap is None) or (spot_ltp >= spot_vwap and spot_vwap >= flag_high)
    has_active_or_tranche2_capacity = (
        (order_status == "OPEN" and pending_qty > 0)
        or (total_open_qty > 0 and tranche_2_planned_qty > tranche_2_filled_qty)
    )

    protection_templates = None
    if unprotected_qty > 0:
        protection_templates = build_protective_exit_templates(
            symbol=symbol,
            live_ltp=spot_ltp,
            quantity=unprotected_qty,
            stop_trigger=stop_trigger,
            stop_limit=stop_limit,
            target_trigger=swing_target,
            target_limit=swing_target_limit,
            tick=tick,
            t0_unsettled_fill=True,
        )

    # Priority 1: Structural Breakdown
    if spot_ltp < stop_trigger:
        action = "ABORT_STRUCTURAL_BREAKDOWN"
        notify_immediately = True
        stop_schedule = market_closed
        summary = (
            f"{symbol} breached structural stop ({spot_ltp:.2f} < {stop_trigger:.2f}). "
            "Alert user immediately to cancel unfilled buy orders or execute protective stop."
        )
    # Priority 2: Any Unprotected Filled Shares (Full or Partial Fill!)
    elif unprotected_qty > 0:
        action = "ARM_POST_FILL_PROTECTION"
        notify_immediately = True
        stop_schedule = market_closed
        summary = (
            f"{symbol} has {unprotected_qty} unprotected filled shares (total filled={total_open_qty}, protected={protected_qty}). "
            f"Prompt user to arm intraday CNC SL ({stop_trigger:.2f}/{stop_limit:.2f}) and/or Two-Leg SELL OCO GTT (Target {swing_target:.2f})."
        )
    # Priority 3: Market Closed (>= 15:31 IST)
    elif market_closed:
        action = "MARKET_CLOSED_STOP_SCHEDULE_OR_ARM_BUY_GTT"
        notify_immediately = False
        stop_schedule = True
        summary = (
            f"NSE closed ({ist_hhmm} IST) with {symbol} @ {spot_ltp:.2f} (Order {order_status}, filled={total_open_qty}). "
            "Stop intraday schedule and optionally place persistent Single-Leg BUY GTT if still stalking pullback."
        )
    # Priority 4: Inactive Cancelled/Rejected Order with Zero Open Shares
    elif order_status in ("CANCELLED", "REJECTED") and total_open_qty == 0:
        action = "ORDER_INACTIVE_STOP_SCHEDULE"
        notify_immediately = True
        stop_schedule = True
        summary = f"Order is {order_status} with 0 open shares; stop intraday monitoring schedule."
    # Priority 5: Pre-CAS (15:00-15:14 F&O) or Continuous (15:10-15:27 Cash) Breakout Confirmation
    elif in_breakout_window and spot_ltp >= breakout_trigger and has_active_or_tranche2_capacity:
        if oi_confirms_breakout and vwap_confirms_breakout:
            action = "EXECUTE_CLOSING_BREAKOUT_TRANCHE"
            notify_immediately = True
            stop_schedule = False
            leg_note = (
                f"add Tranche 2 ({tranche_2_planned_qty - tranche_2_filled_qty} qty)"
                if filled_qty > 0
                else f"cancel resting {tranche_1_limit:.2f} limit and buy breakout tranche"
            )
            summary = (
                f"Pre-CAS/Closing Breakout confirmed ({ist_hhmm} IST): {symbol} @ {spot_ltp:.2f} >= {breakout_trigger:.2f} "
                f"with VWAP/OI confirmation. Prompt user to {leg_note}."
            )
        else:
            action = "HOLD_BREAKOUT_UNCONFIRMED_BY_OI_OR_VWAP"
            notify_immediately = False
            stop_schedule = False
            summary = (
                f"{symbol} price {spot_ltp:.2f} >= {breakout_trigger:.2f}, but OI/VWAP gate unconfirmed "
                f"(fut_oi_chg={fut_oi_delta_pct}%, call_oi_chg={call_oi_delta_pct}%, above_vwap={above_vwap}); holding."
            )
    # Default: Hold Resting Pullback Limit
    else:
        action = "HOLD_RESTING_LIMIT"
        notify_immediately = False
        stop_schedule = False
        dist_to_bid = round(spot_ltp - tranche_1_limit, 2)
        vwap_str = f"{'above' if above_vwap else 'below'} VWAP {spot_vwap:.2f}" if spot_vwap is not None else "VWAP n/a"
        summary = (
            f"Hold resting limit @ {tranche_1_limit:.2f} ({dist_to_bid:+.2f} away). "
            f"Spot {spot_ltp:.2f} ({vwap_str}), Offer/Bid {offer_bid_ratio if offer_bid_ratio is not None else 'n/a'}x."
        )

    return {
        "symbol": symbol,
        "is_fno_stock": is_fno,
        "ist_hhmm": ist_hhmm,
        "action": action,
        "notify_user_immediately": notify_immediately,
        "stop_schedule": stop_schedule,
        "unprotected_filled_qty": unprotected_qty,
        "protection_order_templates": protection_templates,
        "tape_diagnostics": {
            "spot_ltp": spot_ltp,
            "spot_vwap": spot_vwap,
            "above_vwap": above_vwap,
            "day_range": [day_low, day_high],
            "distance_to_limit_inr": round(spot_ltp - tranche_1_limit, 2),
            "distance_to_breakout_inr": round(breakout_trigger - spot_ltp, 2),
            "offer_to_bid_depth_ratio": offer_bid_ratio,
            "fut_oi": fut_oi,
            "fut_oi_delta_pct": fut_oi_delta_pct,
            "call_wall_oi": call_wall_oi,
            "call_wall_oi_delta_pct": call_oi_delta_pct,
            "pending_qty": pending_qty,
            "filled_qty": filled_qty,
            "tranche_2_filled_qty": tranche_2_filled_qty,
            "protected_qty": protected_qty,
        },
        "summary": summary,
    }


def dispatch_cli(payload: Dict[str, Any]) -> Dict[str, Any]:
    mode = str(payload.get("mode", "plan_cnc")).strip().lower()
    params = payload.get("params", payload)
    if mode in ("charges", "compute_charges"):
        return compute_indian_charges(
            segment=params["segment"],
            buy_price=params["buy_price"],
            sell_price=params["sell_price"],
            quantity=params["quantity"],
            num_orders=params.get("num_orders", 2),
            buy_orders=params.get("buy_orders"),
            sell_orders=params.get("sell_orders"),
            include_dp_charge=params.get("include_dp_charge", True),
            stt_opt_sell_rate=params.get("stt_opt_sell_rate", STT_OPT_SELL_RATE),
            round_stt_rupee=bool(params.get("round_stt_rupee", False)),
        )
    if mode in ("option_exit", "solve_option_exit"):
        return solve_option_exit_for_net_profit(
            position_side=params["position_side"],
            entry_price=params["entry_price"],
            quantity=params["quantity"],
            target_net_inr=params["target_net_inr"],
            current_ltp=params.get("current_ltp"),
            tick_size=params.get("tick_size", 0.05),
            num_orders=params.get("num_orders", 2),
            stt_opt_sell_rate=params.get("stt_opt_sell_rate", STT_OPT_SELL_RATE),
        )
    if mode in ("plan_cnc", "plan"):
        return plan_cnc_trade(params)
    if mode in ("pulse", "intraday_pulse"):
        return evaluate_intraday_pulse(params)
    raise ValueError(f"Unknown mode '{mode}'. Expected 'charges', 'option_exit', 'plan_cnc', or 'pulse'.")


def main() -> None:
    raw = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()
    if not raw or not raw.strip():
        print("Usage: '{\"mode\":\"plan_cnc\",\"params\":{...}}' | python cnc_trade_planner.py", file=sys.stderr)
        sys.exit(1)
    payload = json.loads(raw)
    result = dispatch_cli(payload)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
