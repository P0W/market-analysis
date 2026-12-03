#!/usr/bin/env python3
"""
NIFTY Spread Pilot — Hand-Drawn Sketch UI & Periodic Copilot-SDK Runner (`sketch_pilot.py`).

Zero-infrastructure live dashboard for `/nifty-spread-pilot`:
  - Uses Python's built-in `ThreadingHTTPServer` + Server-Sent Events (`GET /events`)
  - Computes exact Discounted Black-76 Greeks, itemized Zerodha + NSE statutory charges,
    non-linear F* OCO GTT levels, and 65-point Today vs Expiry Net Payoff curves via `spread_engine.py`
  - Supports TWO modes out of the box:
      1. `--demo` (default, 100% Python stdlib, zero credentials):
         Streams realistic Black-76 option ticks every 2.5s across 4 interactive spread regimes
         so anyone cloning the public repo can try the full UI immediately.
      2. `--live` (`pip install github-copilot-sdk`):
         Periodically runs the `/nifty-spread-pilot` skill over `CopilotClient` + Kite MCP
         with an unbypassable READ-ONLY tool hook (`on_pre_tool_use` denies place/modify/cancel/delete)
         and redacts any broker account identifiers before streaming to the browser.

Usage:
  python skills/nifty-spread-pilot/sketch_pilot.py --demo --port 8765
  python skills/nifty-spread-pilot/sketch_pilot.py --live --interval 300 --port 8765
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import datetime as dt
import json
import logging
import math
import os
import queue
import random
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

SKILL_DIR = Path(__file__).resolve().parent
SKILLS_ROOT = SKILL_DIR.parent
UI_HTML_PATH = SKILL_DIR / "ui" / "index.html"

if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from spread_engine import (  # noqa: E402
    RISK_FREE_RATE_DEFAULT,
    bs76_price,
    compute_zerodha_nse_charges,
    evaluate_live_credit_spread,
    implied_forward_from_pair,
    implied_vol_with_status,
)

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

SENSITIVE_KEYS = frozenset(
    {
        "account_id",
        "user_id",
        "placed_by",
        "client_id",
        "email",
        "user_name",
        "user_shortname",
        "access_token",
        "public_token",
        "api_key",
    }
)

MUTATING_MODES = frozenset({"place", "modify", "cancel", "delete", "logout", "create"})


def now_ist_iso() -> str:
    return dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def redact_sensitive(obj: Any) -> Any:
    """Recursively strips personal/broker identifiers so screenshots & streams are public-safe."""
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in SENSITIVE_KEYS:
                continue
            cleaned[k] = redact_sensitive(v)
        return cleaned
    if isinstance(obj, list):
        return [redact_sensitive(x) for x in obj]
    return obj


def solve_forward_for_leg_price(
    target_price: float,
    strike: float,
    t_years: float,
    iv_dec: float,
    opt_type: str,
    f_ref: float,
    r: float = RISK_FREE_RATE_DEFAULT,
) -> Optional[float]:
    """Solves via bisection for underlying Forward F where Black-76 single-leg price == target_price."""
    if target_price <= 0 or t_years <= 0 or iv_dec <= 0 or strike <= 0:
        return None
    low = max(1000.0, f_ref * 0.72)
    high = f_ref * 1.28
    p_low = bs76_price(low, strike, t_years, iv_dec, opt_type, r)
    p_high = bs76_price(high, strike, t_years, iv_dec, opt_type, r)

    if opt_type == "CE":
        if not (p_low <= target_price <= p_high):
            return None
        for _ in range(44):
            mid = 0.5 * (low + high)
            if bs76_price(mid, strike, t_years, iv_dec, opt_type, r) < target_price:
                low = mid
            else:
                high = mid
        return round(0.5 * (low + high), 2)
    else:
        if not (p_high <= target_price <= p_low):
            return None
        for _ in range(44):
            mid = 0.5 * (low + high)
            if bs76_price(mid, strike, t_years, iv_dec, opt_type, r) > target_price:
                low = mid
            else:
                high = mid
        return round(0.5 * (low + high), 2)


def build_payoff_curve(
    *,
    forward: float,
    t_days: float,
    opt_type: str,
    strategy_structure: str,
    short_strike: float,
    short_entry: float,
    iv_short_dec: float,
    long_strike: float,
    long_entry: float,
    iv_long_dec: float,
    quantity: int,
    r: float = RISK_FREE_RATE_DEFAULT,
    points: int = 65,
) -> Dict[str, Any]:
    """
    Computes exact 65-point Today (Discounted Black-76) and Expiry (Intrinsic) Net P&L curves
    in rupees after itemized Zerodha + NSE statutory charges.
    """
    is_credit = strategy_structure in ("BEAR_CALL_CREDIT", "BULL_PUT_CREDIT")
    t_years = max(t_days / 365.0, 1.0 / (365.0 * 24.0 * 60.0))

    lo_k = min(short_strike, long_strike, forward)
    hi_k = max(short_strike, long_strike, forward)
    span = max(450.0, (hi_k - lo_k) * 0.55)
    x_min = math.floor((lo_k - span) / 50.0) * 50.0
    x_max = math.ceil((hi_k + span) / 50.0) * 50.0
    step = (x_max - x_min) / max(1, points - 1)

    hold_worthless_charges = compute_zerodha_nse_charges(
        sell_turnover_rs=short_entry * quantity,
        buy_turnover_rs=long_entry * quantity,
        num_orders=2,
    )["total_charges_rs"]

    entry_net_pts = (short_entry - long_entry) if is_credit else (long_entry - short_entry)
    grid: List[Dict[str, float]] = []

    for i in range(points):
        f_val = round(x_min + i * step, 2)
        s_today = bs76_price(f_val, short_strike, t_years, max(0.04, iv_short_dec), opt_type, r)
        l_today = bs76_price(f_val, long_strike, t_years, max(0.04, iv_long_dec), opt_type, r)

        if opt_type == "CE":
            s_exp = max(0.0, f_val - short_strike)
            l_exp = max(0.0, f_val - long_strike)
        else:
            s_exp = max(0.0, short_strike - f_val)
            l_exp = max(0.0, long_strike - f_val)

        today_charges = compute_zerodha_nse_charges(
            sell_turnover_rs=(short_entry + l_today) * quantity,
            buy_turnover_rs=(long_entry + s_today) * quantity,
            num_orders=4,
        )["total_charges_rs"]

        if s_exp == 0.0 and l_exp == 0.0:
            exp_charges = hold_worthless_charges
        else:
            exp_charges = compute_zerodha_nse_charges(
                sell_turnover_rs=(short_entry + l_exp) * quantity,
                buy_turnover_rs=(long_entry + s_exp) * quantity,
                num_orders=4,
            )["total_charges_rs"]

        if is_credit:
            today_gross = (entry_net_pts - (s_today - l_today)) * quantity
            exp_gross = (entry_net_pts - (s_exp - l_exp)) * quantity
        else:
            today_gross = ((l_today - s_today) - entry_net_pts) * quantity
            exp_gross = ((l_exp - s_exp) - entry_net_pts) * quantity

        grid.append(
            {
                "f": f_val,
                "today_net_rs": round(today_gross - today_charges, 2),
                "expiry_net_rs": round(exp_gross - exp_charges, 2),
                "spread_today_pts": round(abs(s_today - l_today), 2),
            }
        )

    return {
        "x_min": x_min,
        "x_max": x_max,
        "hold_worthless_charges_rs": hold_worthless_charges,
        "points": grid,
    }


def build_board_state(raw_snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """
    Deterministically enriches a position/market snapshot using `spread_engine.py`
    so every Greek, charge rupee, F* GTT trigger, and curve coordinate is exact.
    """
    snap = redact_sensitive(copy.deepcopy(raw_snapshot))
    status = str(snap.get("status", "ACTIVE_POSITION")).upper()
    spot = float(snap.get("spot") or snap.get("nifty_spot") or 0.0)
    vix = float(snap.get("vix") or snap.get("india_vix") or 0.0)
    t_days = float(snap.get("t_days") or 6.0)
    expiry_label = str(snap.get("expiry") or "NEAREST WEEKLY")

    forward = float(snap.get("forward") or 0.0)
    atm_pair = snap.get("atm_pair")
    if atm_pair and atm_pair.get("strike") and atm_pair.get("call_mid") and atm_pair.get("put_mid"):
        parity = implied_forward_from_pair(
            float(atm_pair["strike"]),
            float(atm_pair["call_mid"]),
            float(atm_pair["put_mid"]),
            t_days,
        )
        forward = float(parity["forward"])
    elif forward <= 0.0:
        forward = round(spot * math.exp(RISK_FREE_RATE_DEFAULT * max(t_days, 0.1) / 365.0), 2) if spot > 0 else 25625.0

    if status in ("AUTH_REQUIRED", "FLAT_NO_POSITION") or not snap.get("short_leg") or not snap.get("long_leg"):
        return {
            "timestamp_ist": now_ist_iso(),
            "mode": snap.get("mode", "demo"),
            "preset": snap.get("preset", ""),
            "status": status,
            "auth_url": snap.get("auth_url"),
            "spot": round(spot, 2),
            "forward": round(forward, 2),
            "vix": round(vix, 2),
            "t_days": round(t_days, 2),
            "expiry": expiry_label,
            "ai_note": snap.get("ai_note", "No active NIFTY spread open."),
            "next_sync_epoch": snap.get("next_sync_epoch"),
            "recommended_scan": snap.get("recommended_scan"),
        }

    short_leg = snap["short_leg"]
    long_leg = snap["long_leg"]
    opt_type = str(snap.get("opt_type", "CE")).upper()
    strategy_structure = snap.get("strategy_structure")
    qty = int(snap.get("quantity") or abs(int(short_leg.get("quantity") or short_leg.get("qty") or 65)))
    target_net_rs = float(snap.get("target_net_rupees") or 2600.0)
    max_loss_cap_rs = float(snap.get("max_loss_net_rupees") or 3500.0)

    eval_res = evaluate_live_credit_spread(
        forward=forward,
        t_days=t_days,
        opt_type=opt_type,
        short_strike=float(short_leg["strike"]),
        short_entry=float(short_leg["entry"]),
        short_ltp=float(short_leg["ltp"]),
        long_strike=float(long_leg["strike"]),
        long_entry=float(long_leg["entry"]),
        long_ltp=float(long_leg["ltp"]),
        lot_size=qty,
        target_net_rupees=target_net_rs,
        max_loss_net_rupees=max_loss_cap_rs,
        spot_price=spot if spot > 0 else forward,
        short_bid=short_leg.get("bid"),
        short_ask=short_leg.get("ask"),
        long_bid=long_leg.get("bid"),
        long_ask=long_leg.get("ask"),
    )

    t_years = max(t_days / 365.0, 1e-5)
    iv_s, _, _ = implied_vol_with_status(forward, float(short_leg["strike"]), t_years, float(short_leg["ltp"]), opt_type)
    iv_l, _, _ = implied_vol_with_status(forward, float(long_leg["strike"]), t_years, float(long_leg["ltp"]), opt_type)
    if iv_s <= 0:
        iv_s = (vix / 100.0) if vix > 0 else 0.16
    if iv_l <= 0:
        iv_l = iv_s

    strat_info = eval_res["strategy"]
    strat_label = f"{strat_info['strategy_code']}_{strat_info['spread_style']}"
    curve = build_payoff_curve(
        forward=forward,
        t_days=t_days,
        opt_type=opt_type,
        strategy_structure=strat_label,
        short_strike=float(short_leg["strike"]),
        short_entry=float(short_leg["entry"]),
        iv_short_dec=iv_s,
        long_strike=float(long_leg["strike"]),
        long_entry=float(long_leg["entry"]),
        iv_long_dec=iv_l,
        quantity=qty,
    )

    # Map active broker GTT triggers onto implied underlying Forward F* for chart plotting
    broker_gtts = snap.get("broker_gtts") or []
    mapped_broker_gtts: List[Dict[str, Any]] = []
    for g in broker_gtts:
        strike_g = float(g.get("strike") or short_leg["strike"])
        iv_g = iv_s if abs(strike_g - float(short_leg["strike"])) < 1.0 else iv_l
        low_trig = float(g.get("lower_trigger") or 0.0)
        high_trig = float(g.get("upper_trigger") or 0.0)
        mapped_broker_gtts.append(
            {
                "id": str(g.get("id", "GTT")),
                "symbol": str(g.get("symbol", "")),
                "leg_role": "SHORT" if abs(strike_g - float(short_leg["strike"])) < 1.0 else "LONG",
                "side": str(g.get("transaction_type", "BUY")),
                "status": str(g.get("status", "active")),
                "lower_trigger": low_trig,
                "lower_limit": float(g.get("lower_limit") or 0.0),
                "lower_f_star": solve_forward_for_leg_price(low_trig, strike_g, t_years, iv_g, opt_type, forward),
                "upper_trigger": high_trig,
                "upper_limit": float(g.get("upper_limit") or 0.0),
                "upper_f_star": solve_forward_for_leg_price(high_trig, strike_g, t_years, iv_g, opt_type, forward),
            }
        )

    atm_iv = (vix / 100.0) if vix > 0 else iv_s
    sigma_1_pts = round(forward * atm_iv * math.sqrt(t_years), 1)
    cushion_pts = round(abs(float(short_leg["strike"]) - forward), 1)
    cushion_sigma = round(cushion_pts / sigma_1_pts, 2) if sigma_1_pts > 0 else 0.0

    return {
        "timestamp_ist": now_ist_iso(),
        "mode": snap.get("mode", "demo"),
        "preset": snap.get("preset", "bear_call_live"),
        "status": "ACTIVE_POSITION",
        "expiry": expiry_label,
        "spot": round(spot if spot > 0 else forward - 24.0, 2),
        "forward": round(forward, 2),
        "vix": round(vix if vix > 0 else iv_s * 100.0, 2),
        "t_days": round(t_days, 2),
        "opt_type": opt_type,
        "cushion_pts": cushion_pts,
        "sigma_1_pts": sigma_1_pts,
        "cushion_sigma": cushion_sigma,
        "short_leg_meta": {
            "symbol": short_leg.get("symbol", f"NIFTY {int(float(short_leg['strike']))} {opt_type}"),
            "strike": float(short_leg["strike"]),
            "entry": float(short_leg["entry"]),
            "ltp": float(short_leg["ltp"]),
            "bid": short_leg.get("bid"),
            "ask": short_leg.get("ask"),
            "oi_lakhs": round(float(short_leg.get("oi", 0)) / 100000.0, 2) if short_leg.get("oi") else None,
        },
        "long_leg_meta": {
            "symbol": long_leg.get("symbol", f"NIFTY {int(float(long_leg['strike']))} {opt_type}"),
            "strike": float(long_leg["strike"]),
            "entry": float(long_leg["entry"]),
            "ltp": float(long_leg["ltp"]),
            "bid": long_leg.get("bid"),
            "ask": long_leg.get("ask"),
            "oi_lakhs": round(float(long_leg.get("oi", 0)) / 100000.0, 2) if long_leg.get("oi") else None,
        },
        "engine": eval_res,
        "broker_gtts": mapped_broker_gtts,
        "curve": curve,
        "ai_note": snap.get("ai_note") or (" ; ".join(eval_res.get("reasons", [])) or "Monitoring position."),
        "next_sync_epoch": snap.get("next_sync_epoch"),
    }


# ---------------------------------------------------------------------------
# Built-In Synthetic Demo Presets (Zero-Credential Public GitHub Experience)
# ---------------------------------------------------------------------------

DEMO_PRESETS: Dict[str, Dict[str, Any]] = {
    "bear_call_live": {
        "preset": "bear_call_live",
        "mode": "demo",
        "expiry": "08-DEC (Weekly)",
        "spot": 25600.20,
        "forward": 25624.60,
        "vix": 16.02,
        "t_days": 6.20,
        "opt_type": "CE",
        "quantity": 130,
        "target_net_rupees": 2600.0,
        "max_loss_net_rupees": 3500.0,
        "iv_short_base": 0.1585,
        "iv_long_base": 0.1575,
        "short_leg": {
            "symbol": "NIFTY 26200 CE",
            "strike": 26200.0,
            "entry": 44.50,
            "ltp": 42.50,
            "bid": 42.20,
            "ask": 42.30,
            "oi": 6448585,
        },
        "long_leg": {
            "symbol": "NIFTY 26500 CE",
            "strike": 26500.0,
            "entry": 17.40,
            "ltp": 16.85,
            "bid": 16.85,
            "ask": 16.90,
            "oi": 7304960,
        },
        "broker_gtts": [
            {
                "id": "GTT-SHORT",
                "symbol": "NIFTY 26200 CE",
                "strike": 26200.0,
                "transaction_type": "BUY",
                "status": "active",
                "lower_trigger": 8.25,
                "lower_limit": 9.75,
                "upper_trigger": 102.25,
                "upper_limit": 106.25,
            },
            {
                "id": "GTT-LONG",
                "symbol": "NIFTY 26500 CE",
                "strike": 26500.0,
                "transaction_type": "SELL",
                "status": "active",
                "lower_trigger": 1.50,
                "lower_limit": 0.25,
                "upper_trigger": 49.25,
                "upper_limit": 47.25,
            },
        ],
        "ai_note": (
            "Copilot-SDK Demo Pulse: 26200 CE Call OI wall steady at 64.5L (+575 pts cushion, 1.07 sigma). "
            "Net green after itemized NSE+Zerodha fees; waiting for ~22 pts spread to ratchet Upper GTT to zero-loss lock."
        ),
    },
    "profit_lock_ready": {
        "preset": "profit_lock_ready",
        "mode": "demo",
        "expiry": "08-DEC (Weekly)",
        "spot": 25410.00,
        "forward": 25428.00,
        "vix": 14.80,
        "t_days": 4.50,
        "opt_type": "CE",
        "quantity": 130,
        "target_net_rupees": 2600.0,
        "max_loss_net_rupees": 3500.0,
        "iv_short_base": 0.149,
        "iv_long_base": 0.148,
        "short_leg": {
            "symbol": "NIFTY 26200 CE",
            "strike": 26200.0,
            "entry": 44.50,
            "ltp": 18.20,
            "bid": 18.10,
            "ask": 18.25,
            "oi": 7820000,
        },
        "long_leg": {
            "symbol": "NIFTY 26500 CE",
            "strike": 26500.0,
            "entry": 17.40,
            "ltp": 5.10,
            "bid": 5.05,
            "ask": 5.15,
            "oi": 8150000,
        },
        "broker_gtts": [
            {
                "id": "GTT-SHORT",
                "symbol": "NIFTY 26200 CE",
                "strike": 26200.0,
                "transaction_type": "BUY",
                "status": "active",
                "lower_trigger": 7.50,
                "lower_limit": 9.00,
                "upper_trigger": 31.50,
                "upper_limit": 34.00,
            },
            {
                "id": "GTT-LONG",
                "symbol": "NIFTY 26500 CE",
                "strike": 26500.0,
                "transaction_type": "SELL",
                "status": "active",
                "lower_trigger": 0.90,
                "lower_limit": 0.25,
                "upper_trigger": 11.20,
                "upper_limit": 9.70,
            },
        ],
        "ai_note": (
            "Copilot-SDK Demo Pulse: NO_LOSS_PROFIT_LOCK_OCO UNLOCKED! Spread contracted to 13.10 pts (+Rs 1,710 Net). "
            "Upper stop ratcheted so even worst-case limit fill locks >= Rs 0 net profit after all statutory charges."
        ),
    },
    "bull_put_1sd": {
        "preset": "bull_put_1sd",
        "mode": "demo",
        "expiry": "08-DEC (Weekly)",
        "spot": 25885.00,
        "forward": 25910.00,
        "vix": 15.10,
        "t_days": 5.80,
        "opt_type": "PE",
        "quantity": 130,
        "target_net_rupees": 2300.0,
        "max_loss_net_rupees": 3200.0,
        "iv_short_base": 0.162,
        "iv_long_base": 0.166,
        "short_leg": {
            "symbol": "NIFTY 25200 PE",
            "strike": 25200.0,
            "entry": 56.40,
            "ltp": 39.80,
            "bid": 39.65,
            "ask": 39.90,
            "oi": 8450000,
        },
        "long_leg": {
            "symbol": "NIFTY 24950 PE",
            "strike": 24950.0,
            "entry": 27.75,
            "ltp": 19.60,
            "bid": 19.50,
            "ask": 19.70,
            "oi": 6920000,
        },
        "broker_gtts": [
            {
                "id": "GTT-SHORT",
                "symbol": "NIFTY 25200 PE",
                "strike": 25200.0,
                "transaction_type": "BUY",
                "status": "active",
                "lower_trigger": 14.50,
                "lower_limit": 16.00,
                "upper_trigger": 52.00,
                "upper_limit": 54.50,
            }
        ],
        "ai_note": (
            "Copilot-SDK Demo Pulse: Bull Put 25200/24950 PE sitting behind 84.5L Put OI support wall (+710 pts cushion). "
            "Positive Put-skew edge working in favor of theta decay."
        ),
    },
    "underwater_loss_min": {
        "preset": "underwater_loss_min",
        "mode": "demo",
        "expiry": "08-DEC (Weekly)",
        "spot": 25940.00,
        "forward": 25965.00,
        "vix": 17.40,
        "t_days": 5.50,
        "opt_type": "CE",
        "quantity": 130,
        "target_net_rupees": 2600.0,
        "max_loss_net_rupees": 3500.0,
        "iv_short_base": 0.172,
        "iv_long_base": 0.169,
        "short_leg": {
            "symbol": "NIFTY 26200 CE",
            "strike": 26200.0,
            "entry": 44.50,
            "ltp": 89.40,
            "bid": 89.20,
            "ask": 89.65,
            "oi": 5120000,
        },
        "long_leg": {
            "symbol": "NIFTY 26500 CE",
            "strike": 26500.0,
            "entry": 17.40,
            "ltp": 40.20,
            "bid": 40.05,
            "ask": 40.30,
            "oi": 6890000,
        },
        "broker_gtts": [
            {
                "id": "GTT-SHORT",
                "symbol": "NIFTY 26200 CE",
                "strike": 26200.0,
                "transaction_type": "BUY",
                "status": "active",
                "lower_trigger": 46.50,
                "lower_limit": 48.00,
                "upper_trigger": 102.25,
                "upper_limit": 106.25,
            },
            {
                "id": "GTT-LONG",
                "symbol": "NIFTY 26500 CE",
                "strike": 26500.0,
                "transaction_type": "SELL",
                "status": "active",
                "lower_trigger": 19.50,
                "lower_limit": 18.00,
                "upper_trigger": 49.25,
                "upper_limit": 47.25,
            },
        ],
        "ai_note": (
            "Copilot-SDK Demo Pulse: LOSS_MINIMIZATION_OCO active. Rally tested 25,965 (+235 pts to short strike). "
            "Lower GTT aims for Rs 0 Cost-Breakeven Scratch on pullback; Upper GTT caps loss ahead of 0.48-Delta Gamma wall."
        ),
    },
}


# ---------------------------------------------------------------------------
# Thread-Safe SSE Broadcaster & Shared Board State
# ---------------------------------------------------------------------------


class BoardHub:
    def __init__(self, initial_state: Dict[str, Any]) -> None:
        self._lock = threading.Lock()
        self._state = initial_state
        self._subscribers: List[queue.Queue[str]] = []
        self._refresh_event = threading.Event()
        self._active_preset = "bear_call_live"

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def publish(self, raw_or_built: Dict[str, Any], already_built: bool = False) -> Dict[str, Any]:
        board = raw_or_built if already_built else build_board_state(raw_or_built)
        payload = json.dumps(board, separators=(",", ":"))
        with self._lock:
            self._state = board
            dead: List[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                if q in self._subscribers:
                    self._subscribers.remove(q)
        return board

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=32)
        with self._lock:
            q.put_nowait(json.dumps(self._state, separators=(",", ":")))
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def set_preset(self, preset_name: str) -> bool:
        if preset_name not in DEMO_PRESETS:
            return False
        with self._lock:
            self._active_preset = preset_name
        self.publish(DEMO_PRESETS[preset_name])
        return True

    def get_preset(self) -> str:
        with self._lock:
            return self._active_preset

    def trigger_refresh(self) -> None:
        self._refresh_event.set()

    def wait_for_refresh(self, timeout: float) -> bool:
        fired = self._refresh_event.wait(timeout=timeout)
        if fired:
            self._refresh_event.clear()
        return fired


# ---------------------------------------------------------------------------
# Demo Tick Loop (Zero-Dependency Smooth Black-76 Live Simulation)
# ---------------------------------------------------------------------------


def run_demo_loop(hub: BoardHub, tick_seconds: float, stop_event: threading.Event) -> None:
    rng = random.Random(42)
    drift_offset = 0.0
    vix_offset = 0.0
    preset_seen = hub.get_preset()

    while not stop_event.is_set():
        hub.wait_for_refresh(timeout=tick_seconds)
        if stop_event.is_set():
            break

        cur_preset = hub.get_preset()
        if cur_preset != preset_seen:
            drift_offset = 0.0
            vix_offset = 0.0
            preset_seen = cur_preset

        base = copy.deepcopy(DEMO_PRESETS[cur_preset])
        # Mean-reverting Ornstein-Uhlenbeck micro-walk around preset anchor
        drift_offset = 0.84 * drift_offset + rng.gauss(0.0, 14.5)
        vix_offset = 0.85 * vix_offset + rng.gauss(0.0, 0.09)

        f_now = round(base["forward"] + drift_offset, 2)
        spot_now = round(base["spot"] + drift_offset * 0.98, 2)
        vix_now = round(max(10.5, base["vix"] + vix_offset), 2)
        t_days = max(0.5, base["t_days"] - 0.0004)
        t_years = t_days / 365.0
        opt_type = base["opt_type"]

        iv_bump = vix_offset / 100.0
        iv_s = max(0.08, base["iv_short_base"] + iv_bump)
        iv_l = max(0.08, base["iv_long_base"] + iv_bump * 0.9)

        s_theo = bs76_price(f_now, base["short_leg"]["strike"], t_years, iv_s, opt_type)
        l_theo = bs76_price(f_now, base["long_leg"]["strike"], t_years, iv_l, opt_type)
        s_mid = round(round(s_theo / 0.05) * 0.05, 2)
        l_mid = round(round(l_theo / 0.05) * 0.05, 2)

        base["spot"] = spot_now
        base["forward"] = f_now
        base["vix"] = vix_now
        base["t_days"] = t_days
        base["short_leg"]["ltp"] = s_mid
        base["short_leg"]["bid"] = round(max(0.05, s_mid - 0.05), 2)
        base["short_leg"]["ask"] = round(s_mid + 0.10, 2)
        base["long_leg"]["ltp"] = l_mid
        base["long_leg"]["bid"] = round(max(0.05, l_mid - 0.05), 2)
        base["long_leg"]["ask"] = round(l_mid + 0.05, 2)
        base["next_sync_epoch"] = int(time.time() + tick_seconds)

        hub.publish(base)


# ---------------------------------------------------------------------------
# Periodic `github-copilot-sdk` Skill Runner (`--live` Mode, Strictly Read-Only)
# ---------------------------------------------------------------------------

PUBLISH_TOOL_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["ACTIVE_POSITION", "FLAT_NO_POSITION", "AUTH_REQUIRED"],
            "description": "Current NIFTY spread account status.",
        },
        "auth_url": {
            "type": "string",
            "description": "Clickable Kite authorization URL when status == AUTH_REQUIRED.",
        },
        "expiry": {"type": "string", "description": "Option expiry label, e.g. 2026-12-08."},
        "spot": {"type": "number", "description": "Live NSE:NIFTY 50 spot price."},
        "vix": {"type": "number", "description": "Live NSE:INDIA VIX level."},
        "t_days": {"type": "number", "description": "Days to expiry (fractional DTE)."},
        "atm_pair": {
            "type": "object",
            "properties": {
                "strike": {"type": "number"},
                "call_mid": {"type": "number"},
                "put_mid": {"type": "number"},
            },
        },
        "opt_type": {"type": "string", "enum": ["CE", "PE"]},
        "quantity": {"type": "integer", "description": "Total open option quantity in units (e.g. 130)."},
        "target_net_rupees": {"type": "number"},
        "max_loss_net_rupees": {"type": "number"},
        "short_leg": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "strike": {"type": "number"},
                "entry": {"type": "number"},
                "ltp": {"type": "number"},
                "bid": {"type": "number"},
                "ask": {"type": "number"},
                "oi": {"type": "number"},
            },
            "required": ["strike", "entry", "ltp"],
        },
        "long_leg": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "strike": {"type": "number"},
                "entry": {"type": "number"},
                "ltp": {"type": "number"},
                "bid": {"type": "number"},
                "ask": {"type": "number"},
                "oi": {"type": "number"},
            },
            "required": ["strike", "entry", "ltp"],
        },
        "broker_gtts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "symbol": {"type": "string"},
                    "strike": {"type": "number"},
                    "transaction_type": {"type": "string"},
                    "status": {"type": "string"},
                    "lower_trigger": {"type": "number"},
                    "lower_limit": {"type": "number"},
                    "upper_trigger": {"type": "number"},
                    "upper_limit": {"type": "number"},
                },
            },
        },
        "ai_note": {
            "type": "string",
            "description": "Concise 1-2 sentence tactical summary from /nifty-spread-pilot.",
        },
    },
    "required": ["status", "ai_note"],
}


NSE_LIVE_POLL_START = dt.time(9, 0)
NSE_LIVE_POLL_END = dt.time(15, 35)


def silence_copilot_sdk_loggers() -> None:
    """Suppresses noisy internal `copilot._jsonrpc` / `copilot.client` stderr tracebacks on handled RPC errors."""
    for logger_name in ("copilot", "copilot._jsonrpc", "copilot.client"):
        lg = logging.getLogger(logger_name)
        lg.setLevel(logging.CRITICAL)
        lg.propagate = False


def compute_nse_market_window(now_ist: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """
    Computes whether NSE F&O live polling is active (Mon-Fri 09:00-15:35 IST)
    and exact seconds until the next 09:00 IST session open.
    """
    cur = now_ist.astimezone(IST) if now_ist is not None else dt.datetime.now(IST)
    t_cur = cur.time()
    is_weekday = cur.weekday() < 5
    if is_weekday and NSE_LIVE_POLL_START <= t_cur <= NSE_LIVE_POLL_END:
        return {
            "is_open": True,
            "seconds_until_open": 0,
            "next_open_ist": cur.strftime("%Y-%m-%d %H:%M IST"),
        }

    # Find the next weekday 09:00:00 IST
    candidate_date = cur.date()
    if not is_weekday or t_cur > NSE_LIVE_POLL_END:
        candidate_date = candidate_date + dt.timedelta(days=1)
    while candidate_date.weekday() >= 5:
        candidate_date = candidate_date + dt.timedelta(days=1)

    next_open_dt = dt.datetime.combine(candidate_date, NSE_LIVE_POLL_START, tzinfo=IST)
    secs = max(1, int(math.ceil((next_open_dt - cur).total_seconds())))
    return {
        "is_open": False,
        "seconds_until_open": secs,
        "next_open_ist": next_open_dt.strftime("%a %d-%b %H:%M IST"),
    }


def classify_copilot_sdk_error(exc: BaseException) -> Dict[str, Any]:
    """
    Classifies Copilot-SDK exceptions so expired GitHub/Microsoft Entra SSO tokens
    or broken JSON-RPC sessions cleanly tear down and recreate `CopilotClient` on the next sync.
    """
    msg = " ".join(str(exc).splitlines()).strip()
    low = msg.lower()
    is_auth = any(
        needle in low
        for needle in (
            "credential authority",
            "microsoft entra",
            "sign in to",
            "not authenticated",
            "unauthenticated",
            "unauthorized",
            "bad credentials",
            "auth required",
        )
    )
    if is_auth:
        return {
            "is_entra_or_github_auth": True,
            "reset_client": True,
            "user_message": (
                f"GitHub / Microsoft Entra SSO expired ({now_ist_iso()}). "
                "Re-authenticate in Copilot CLI (or `gh auth refresh -h github.com`), then click Sync Now."
            ),
        }

    is_timeout = isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timed out" in low
    return {
        "is_entra_or_github_auth": False,
        "reset_client": not is_timeout,
        "user_message": f"Copilot-SDK sync warning ({now_ist_iso()}): {msg[:220]}",
    }


async def _copilot_sdk_loop_async(
    hub: BoardHub,
    interval_seconds: int,
    model: Optional[str],
    stop_event: threading.Event,
    always_poll: bool = False,
) -> None:
    silence_copilot_sdk_loggers()
    try:
        from copilot import CopilotClient, PermissionHandler, SessionHooks, Tool
    except ImportError as exc:
        hub.publish(
            {
                "status": "FLAT_NO_POSITION",
                "mode": "live-error",
                "ai_note": f"github-copilot-sdk not installed ({exc}). Run: pip install github-copilot-sdk, or launch with --demo.",
            }
        )
        return

    def read_only_guard(hook_input: Dict[str, Any], _ctx: Any) -> Dict[str, Any]:
        tool_name = str(hook_input.get("toolName") or "")
        args = hook_input.get("toolArgs") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        mode_val = str(args.get("mode", "")).lower() if isinstance(args, dict) else ""
        if mode_val in MUTATING_MODES:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": f"Sketch Pilot is strictly read-only; mode='{mode_val}' is blocked.",
            }
        if tool_name.lower() in {"edit", "create", "write_file", "delete_file"}:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": "Filesystem writes are disabled in Sketch Pilot live monitor.",
            }
        return {"permissionDecision": "allow"}

    def handle_publish_snapshot(invocation_or_args: Any, _invocation: Any = None) -> str:
        raw_args = getattr(invocation_or_args, "arguments", invocation_or_args)
        if isinstance(raw_args, dict) and "arguments" in raw_args and "session_id" in raw_args:
            raw_args = raw_args["arguments"]
        data = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
        data["mode"] = "copilot-sdk-live"
        win_now = compute_nse_market_window()
        next_wait = interval_seconds if (always_poll or win_now["is_open"]) else win_now["seconds_until_open"]
        data["next_sync_epoch"] = int(time.time() + next_wait)
        if not always_poll and not win_now["is_open"]:
            base_note = str(data.get("ai_note") or "").strip()
            pause_suffix = f"[Market closed -> auto-sync paused until {win_now['next_open_ist']}; click Sync Now anytime]"
            if pause_suffix not in base_note:
                data["ai_note"] = f"{base_note} {pause_suffix}".strip()
        board = hub.publish(data)
        return json.dumps(
            {
                "ok": True,
                "verdict": board.get("engine", {}).get("verdict", board.get("status")),
                "oco_regime": board.get("engine", {}).get("oco_regime"),
            }
        )

    publish_tool = Tool(
        name="publish_pilot_snapshot",
        description=(
            "Publishes the latest read-only NIFTY Spread Pilot snapshot to the live Rough.js Sketch UI. "
            "Automatically computes exact Black-76 Greeks, statutory charges, F* OCO triggers, and payoff curves."
        ),
        handler=handle_publish_snapshot,
        parameters=PUBLISH_TOOL_SCHEMA,
        skip_permission=True,
    )

    # Load only the Kite MCP server from ~/.copilot/mcp-config.json instead of enable_config_discovery=True
    # (standalone Copilot SDK does not bundle extensionSdkPath for global/repo .mjs extensions).
    mcp_servers: Dict[str, Any] = {}
    mcp_cfg_path = Path.home() / ".copilot" / "mcp-config.json"
    if mcp_cfg_path.exists():
        try:
            raw_mcp = json.loads(mcp_cfg_path.read_text(encoding="utf-8")).get("mcpServers", {})
            for srv_name, srv_cfg in raw_mcp.items():
                if "kite" in srv_name.lower():
                    mcp_servers[srv_name] = srv_cfg
        except Exception:
            pass

    # Avoid protocol mismatch if launched inside a newer Copilot CLI shell unless explicitly overridden
    if not os.environ.get("SKETCH_PILOT_CLI_PATH"):
        os.environ.pop("COPILOT_CLI_PATH", None)

    client: Any = None
    session: Any = None

    async def _stop_client() -> None:
        nonlocal client, session
        old_client = client
        client = None
        session = None
        if old_client is not None:
            try:
                await old_client.stop()
            except Exception:
                pass

    async def _ensure_session() -> Any:
        nonlocal client, session
        if client is not None and session is not None:
            return session
        await _stop_client()
        client = CopilotClient(working_directory=str(SKILL_DIR), use_logged_in_user=True)
        await client.start()
        session = await client.create_session(
            model=model,
            enable_skills=True,
            skill_directories=[str(SKILLS_ROOT)],
            mcp_servers=mcp_servers or None,
            mcp_oauth_token_storage="persistent",
            on_permission_request=PermissionHandler.approve_all,
            hooks=SessionHooks(on_pre_tool_use=read_only_guard),
            tools=[publish_tool],
        )
        return session

    loop = asyncio.get_running_loop()
    first_sync = True
    manual_sync_requested = False
    paused_banner_published = False

    try:
        while not stop_event.is_set():
            win = compute_nse_market_window()
            if not always_poll and not win["is_open"] and not first_sync and not manual_sync_requested:
                # Tear down idle CopilotClient overnight so tokens never sit stale in memory
                if client is not None:
                    await _stop_client()
                if not paused_banner_published:
                    cur = hub.get_state()
                    cur["next_sync_epoch"] = int(time.time() + win["seconds_until_open"])
                    base_note = str(cur.get("ai_note") or "").split(" [Market closed ->")[0].strip()
                    cur["ai_note"] = (
                        f"{base_note} [Market closed -> auto-sync paused until {win['next_open_ist']}; click Sync Now anytime]".strip()
                    )
                    hub.publish(cur, already_built=True)
                    paused_banner_published = True

                # Sleep in <=30s wall-clock slices so Windows laptop sleep/hibernate never overshoots 09:00 IST
                slice_secs = min(30.0, float(win["seconds_until_open"]))
                fired = await loop.run_in_executor(None, hub.wait_for_refresh, slice_secs)
                if fired and not stop_event.is_set():
                    manual_sync_requested = True
                continue

            first_sync = False
            manual_sync_requested = False
            paused_banner_published = False

            ledger_hint = ""
            try:
                import spread_ledger  # noqa: WPS433

                open_sets = spread_ledger.list_spreads(include_closed=False).get("spreads", [])
                if open_sets:
                    ledger_hint = (
                        "\nActive Spread Ledger Grouping (use these exact entry prices, group_tag, and GTT IDs "
                        "when matching live NRML positions):\n"
                        + json.dumps(open_sets, ensure_ascii=False)
                    )
            except Exception:
                ledger_hint = ""

            prompt = (
                "Use the /nifty-spread-pilot skill in STRICT READ-ONLY mode:\n"
                "1. Check Kite MCP session status (`kite-session` mode='status') and fetch live positions (`kite-portfolio` mode='positions'), "
                "active GTTs (`kite-gtt` mode='list'), and live quotes (`kite-market` mode='quote') for NSE:NIFTY 50, NSE:INDIA VIX, "
                "nearest ATM CE/PE pair, and any open NIFTY option spread legs.\n"
                "2. NEVER place, modify, or cancel any order or GTT. NEVER include any broker account_id or user_id.\n"
                "3. Call `publish_pilot_snapshot` once with the exact live numbers (or status='AUTH_REQUIRED' with auth_url if logged out, "
                "or status='FLAT_NO_POSITION' if no NIFTY option spread is open) and a concise 1-2 sentence tactical `ai_note`."
                + ledger_hint
            )
            try:
                active_session = await _ensure_session()
                await active_session.send_and_wait(prompt, timeout=120.0)
            except Exception as exc:
                err_info = classify_copilot_sdk_error(exc)
                if err_info["reset_client"]:
                    await _stop_client()
                cur = hub.get_state()
                if err_info["is_entra_or_github_auth"] and cur.get("status") != "ACTIVE_POSITION":
                    cur["status"] = "AUTH_REQUIRED"
                cur["ai_note"] = err_info["user_message"]
                win_after_err = compute_nse_market_window()
                wait_after_err = interval_seconds if (always_poll or win_after_err["is_open"]) else win_after_err["seconds_until_open"]
                cur["next_sync_epoch"] = int(time.time() + wait_after_err)
                hub.publish(cur, already_built=True)

            if stop_event.is_set():
                break

            # If outside market hours (and --always-poll is off), loop back immediately to enter clean off-hours pause
            if not always_poll and not compute_nse_market_window()["is_open"]:
                continue

            # Wait up to interval_seconds in <=30s wall-clock slices OR wake immediately on UI "Sync Now"
            deadline = time.time() + float(interval_seconds)
            while not stop_event.is_set():
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                fired = await loop.run_in_executor(None, hub.wait_for_refresh, min(30.0, remaining))
                if fired:
                    if not stop_event.is_set():
                        manual_sync_requested = True
                    break
    finally:
        await _stop_client()


def run_live_copilot_thread(
    hub: BoardHub,
    interval_seconds: int,
    model: Optional[str],
    stop_event: threading.Event,
    always_poll: bool = False,
) -> None:
    asyncio.run(_copilot_sdk_loop_async(hub, interval_seconds, model, stop_event, always_poll=always_poll))


# ---------------------------------------------------------------------------
# Zero-Infra HTTP + SSE Server (`GET /`, `GET /events`, `GET /api/state`, `POST /api/*`)
# ---------------------------------------------------------------------------


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """Suppresses benign browser keep-alive / tab-close socket aborts on Windows (WinError 10053/10054)."""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def make_http_handler(hub: BoardHub, is_demo: bool):
    class SketchPilotHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return  # Keep terminal quiet and clean

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                html_bytes = UI_HTML_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if parsed.path == "/api/state":
                self._send_json(HTTPStatus.OK, hub.get_state())
                return

            if parsed.path == "/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()

                sub_q = hub.subscribe()
                try:
                    while True:
                        try:
                            msg = sub_q.get(timeout=15.0)
                            chunk = f"event: board\ndata: {msg}\n\n".encode("utf-8")
                        except queue.Empty:
                            chunk = b": heartbeat\n\n"
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    hub.unsubscribe(sub_q)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body_raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            try:
                body = json.loads(body_raw) if body_raw else {}
            except json.JSONDecodeError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                return

            if parsed.path == "/api/refresh":
                hub.trigger_refresh()
                self._send_json(HTTPStatus.OK, {"ok": True, "triggered": True})
                return

            if parsed.path == "/api/preset":
                if not is_demo:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Presets are only enabled in --demo mode"})
                    return
                preset_name = str(body.get("preset", ""))
                if not hub.set_preset(preset_name):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown preset '{preset_name}'"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "preset": preset_name})
                return

            if parsed.path == "/api/snapshot":
                # Allows external scripts or CLI hooks to push a read-only snapshot directly
                board = hub.publish(body)
                self._send_json(HTTPStatus.OK, {"ok": True, "verdict": board.get("engine", {}).get("verdict")})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return SketchPilotHandler


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="NIFTY Spread Pilot — Hand-Drawn Sketch Dashboard")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--demo", action="store_true", help="Run built-in Black-76 synthetic tick simulator (default)")
    mode_group.add_argument("--live", action="store_true", help="Run periodic /nifty-spread-pilot via github-copilot-sdk + Kite MCP")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    parser.add_argument("--interval", type=int, default=300, help="Copilot-SDK poll interval in seconds for --live (default: 300)")
    parser.add_argument("--tick", type=float, default=2.5, help="Demo tick interval in seconds for --demo (default: 2.5)")
    parser.add_argument("--model", default=None, help="Optional Copilot model override for --live")
    parser.add_argument(
        "--always-poll",
        action="store_true",
        help="Keep polling every --interval seconds even outside NSE market hours (09:00-15:35 IST Mon-Fri)",
    )
    parser.add_argument("--open-browser", action="store_true", help="Open dashboard in default browser on startup")
    args = parser.parse_args(argv)

    is_demo = not args.live
    if is_demo:
        initial = build_board_state(DEMO_PRESETS["bear_call_live"])
    else:
        initial = build_board_state(
            {
                "status": "FLAT_NO_POSITION",
                "mode": "copilot-sdk-live",
                "ai_note": "Starting CopilotClient + Kite MCP read-only session... fetching live NIFTY spread state.",
                "next_sync_epoch": int(time.time() + args.interval),
            }
        )

    hub = BoardHub(initial)
    stop_event = threading.Event()

    worker = threading.Thread(
        target=run_demo_loop if is_demo else run_live_copilot_thread,
        args=(hub, args.tick, stop_event)
        if is_demo
        else (hub, args.interval, args.model, stop_event, args.always_poll),
        daemon=True,
    )
    worker.start()

    server = QuietThreadingHTTPServer((args.host, args.port), make_http_handler(hub, is_demo=is_demo))
    url = f"http://{args.host}:{args.port}"
    mode_banner = (
        f"DEMO SIMULATOR ({args.tick}s Black-76 ticks)"
        if is_demo
        else f"COPILOT-SDK LIVE ({args.interval}s read-only sync | model={args.model or 'auto'})"
    )
    print(f"NIFTY Spread Pilot Sketch UI -> {url}  [{mode_banner}]", flush=True)

    if args.open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        hub.trigger_refresh()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
