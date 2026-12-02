#!/usr/bin/env python3
"""
Multi-Leg Spread & GTT Grouping Ledger for NIFTY Spread Pilot.

Zero-dependency Python 3 stdlib module & CLI that guarantees every leg order
(Entry, Exit, Roll) AND every resting Zerodha GTT (`single` or `two-leg`) belonging
to a 2-leg or N-leg option spread is uniquely grouped, validated, and tracked as
a single logical position -- even when legs and GTTs are placed minutes, hours,
or days apart, or across Zerodha's daily 06:00 IST orderbook reset.

Why both Kite `tag` + Local Ledger are used together:
1. `kite-orders(mode="place")` supports an alphanumeric `tag` (max 20 chars).
   We stamp `<16-char group_tag><phase><leg_slot>` (e.g. `NSP26D08C26200A1EL`,
   18 chars <= 20) so Zerodha's orderbook and Console tradebook natively group
   all entry & manual-exit legs AND encode which leg/phase each order belongs to.
2. Zerodha's `kite-portfolio(mode="positions")` nets `NRML` quantities overnight
   without preserving order tags, and `kite-gtt(mode="place")` does not expose
   a custom `tag` field on GTT triggers. This ledger bridges both gaps cleanly
   while stripping all broker account/user identifiers before writing to disk.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

DEFAULT_LEDGER_PATH = (
    Path.home() / ".copilot" / "nifty-spread-pilot-state" / "spread_ledger.json"
)

SENSITIVE_KEYS = {
    "account_id",
    "user_id",
    "placed_by",
    "client_id",
    "user_name",
    "user_shortname",
    "email",
    "phone",
    "pan",
    "access_token",
    "public_token",
    "refresh_token",
    "enctoken",
}

TAG_REGEX = re.compile(r"^[A-Za-z0-9]{1,20}$")
PHASE_CODES = {
    "ENTRY": "E",
    "EXIT": "X",
    "ROLL": "R",
}
CODE_TO_PHASE = {v: k for k, v in PHASE_CODES.items()}


def now_ist_iso() -> str:
    return dt.datetime.now(IST).replace(microsecond=0).isoformat()


def redact_sensitive(obj: Any) -> Any:
    """Recursively strips personal/broker account identifiers before persistence or output."""
    if isinstance(obj, dict):
        return {
            k: redact_sensitive(v)
            for k, v in obj.items()
            if str(k).lower() not in SENSITIVE_KEYS
        }
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    return obj


def _compact_expiry_code(expiry: str) -> str:
    """
    Converts '2026-12-08' -> '26D08' (5 alphanumeric chars) so group_tag stays <= 16 chars.
    Month codes: 1..9 -> '1'..'9', 10 -> 'O', 11 -> 'N', 12 -> 'D' (matches NSE weekly format).
    """
    clean = str(expiry or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", clean)
    if m:
        yy = m.group(1)[2:]
        mm = int(m.group(2))
        dd = m.group(3)
        month_char = {10: "O", 11: "N", 12: "D"}.get(mm, str(mm))
        return f"{yy}{month_char}{dd}"
    alnum = re.sub(r"[^A-Za-z0-9]", "", clean.upper())
    return (alnum[:5] or "00000").ljust(5, "0")


def _allocate_sequence_code(existing_group_tags: set[str], base_14: str) -> str:
    """Allocates a 2-char alphanumeric sequence A1..A9, B1..Z9 so group_tag is 100% unique."""
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        for digit in "123456789":
            seq = f"{letter}{digit}"
            candidate = f"{base_14}{seq}"
            if candidate not in existing_group_tags:
                return seq
    raise ValueError(f"Exhausted sequence codes for base tag {base_14}")


def build_leg_slot_codes(legs_spec: List[Dict[str, Any]]) -> List[str]:
    """
    Assigns concise 1-to-3 char alphanumeric leg slot codes so `<16-char group_tag><1-char phase><slot>`
    ALWAYS fits inside Zerodha's 20-character alphanumeric `tag` ceiling:
    - Classic 2-leg spread (1 Short + 1 Long): slots are `S` and `L` -> tags end in `ES`, `EL`, `XS`, `XL` (18 chars).
    - Multi-leg sets (3-leg butterfly, 4-leg iron condor, etc.): slots are `S1`, `L1`, `S2`, `L2`, ... (19 chars).
    """
    sides = []
    for leg in legs_spec:
        signed_q = int(leg.get("signed_qty") or 0)
        tx = str(leg.get("entry_transaction_type") or "").upper()
        if signed_q < 0 or tx == "SELL" or str(leg.get("side", "")).upper() == "SHORT":
            sides.append("S")
        else:
            sides.append("L")

    if len(legs_spec) == 2 and sorted(sides) == ["L", "S"]:
        return sides

    counts: Dict[str, int] = {"S": 0, "L": 0}
    slots: List[str] = []
    for s in sides:
        counts[s] += 1
        slots.append(f"{s}{counts[s]}")
    return slots


def make_order_tag(group_tag: str, phase: str, slot_code: str) -> str:
    """Builds and validates a <=20-char alphanumeric Zerodha Kite order tag."""
    phase_upper = phase.upper()
    if phase_upper not in PHASE_CODES:
        raise ValueError(f"Unsupported order phase '{phase}'. Expected one of {list(PHASE_CODES)}.")
    tag = f"{group_tag}{PHASE_CODES[phase_upper]}{slot_code}".upper()
    if not TAG_REGEX.match(tag):
        raise ValueError(
            f"Generated tag '{tag}' (len={len(tag)}) violates Zerodha <=20 alphanumeric constraint."
        )
    return tag


def parse_order_tag(tag: str) -> Optional[Dict[str, str]]:
    """
    Parses a NIFTY Spread Pilot Kite order tag (`<16-char group_tag><E|X|R><slot>`) back into
    `group_tag`, `phase`, and `slot_code`. Returns None for non-NSP or empty tags.
    """
    clean = str(tag or "").strip().upper()
    if len(clean) < 18 or len(clean) > 20 or not clean.startswith("NSP"):
        return None
    if not TAG_REGEX.match(clean):
        return None
    group_tag = clean[:16]
    phase_char = clean[16]
    slot_code = clean[17:]
    if phase_char not in CODE_TO_PHASE or not slot_code:
        return None
    return {
        "group_tag": group_tag,
        "phase": CODE_TO_PHASE[phase_char],
        "slot_code": slot_code,
        "raw_tag": clean,
    }


def resolve_ledger_path(custom_path: Optional[str] = None) -> Path:
    raw = custom_path or os.environ.get("NSP_LEDGER_PATH")
    return Path(raw).expanduser().resolve() if raw else DEFAULT_LEDGER_PATH


def load_ledger(ledger_path: Optional[Path] = None) -> Dict[str, Any]:
    path = ledger_path or resolve_ledger_path()
    if not path.exists():
        return {"schema_version": 1, "updated_at_ist": now_ist_iso(), "spreads": []}
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or "spreads" not in data:
        return {"schema_version": 1, "updated_at_ist": now_ist_iso(), "spreads": []}
    return data


def save_ledger(ledger: Dict[str, Any], ledger_path: Optional[Path] = None) -> Path:
    path = ledger_path or resolve_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    cleaned = redact_sensitive(ledger)
    cleaned["schema_version"] = 1
    cleaned["updated_at_ist"] = now_ist_iso()
    tmp_path = path.with_suffix(".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(cleaned, fh, indent=2, ensure_ascii=False)
    tmp_path.replace(path)
    return path


def _recompute_spread_metrics(spread: Dict[str, Any]) -> None:
    """Recomputes leg open quantities, weighted entry/exit prices, net credit, and spread lifecycle status."""
    legs = spread.get("legs", [])
    any_entry_filled = False
    all_entries_complete = True
    any_open_leg = False
    all_closed_after_entry = True

    net_entry_cashflow_rs = 0.0
    ref_abs_qty = 0

    for leg in legs:
        target_signed = int(leg["target_signed_qty"])
        side_sign = -1 if target_signed < 0 else 1
        target_abs = abs(target_signed)
        ref_abs_qty = max(ref_abs_qty, target_abs)

        entry_orders = [o for o in leg.get("orders", []) if o.get("phase") == "ENTRY"]
        exit_orders = [o for o in leg.get("orders", []) if o.get("phase") in ("EXIT", "ROLL")]

        entry_qty = sum(int(o.get("filled_quantity", 0)) for o in entry_orders)
        exit_qty = sum(int(o.get("filled_quantity", 0)) for o in exit_orders)

        if entry_qty > 0:
            any_entry_filled = True
            w_entry = sum(
                float(o.get("average_price", 0.0)) * int(o.get("filled_quantity", 0))
                for o in entry_orders
            ) / entry_qty
            leg["avg_entry_price"] = round(w_entry, 4)
            # Selling collects premium (+), buying pays premium (-)
            net_entry_cashflow_rs += (-side_sign) * w_entry * entry_qty
        elif leg.get("avg_entry_price") is not None and leg.get("entry_filled_quantity", 0) > 0:
            any_entry_filled = True
            entry_qty = int(leg["entry_filled_quantity"])
            net_entry_cashflow_rs += (-side_sign) * float(leg["avg_entry_price"]) * entry_qty
        else:
            all_entries_complete = False

        if entry_qty < target_abs:
            all_entries_complete = False

        if exit_qty > 0:
            w_exit = sum(
                float(o.get("average_price", 0.0)) * int(o.get("filled_quantity", 0))
                for o in exit_orders
            ) / exit_qty
            leg["avg_exit_price"] = round(w_exit, 4)

        net_abs_open = max(0, entry_qty - exit_qty)
        leg["entry_filled_quantity"] = entry_qty
        leg["exit_filled_quantity"] = exit_qty
        leg["open_signed_qty"] = side_sign * net_abs_open

        if net_abs_open > 0:
            any_open_leg = True
            all_closed_after_entry = False
        elif entry_qty == 0:
            all_closed_after_entry = False

    if ref_abs_qty > 0 and any_entry_filled:
        spread["net_entry_credit_pts"] = round(net_entry_cashflow_rs / ref_abs_qty, 4)

    if not any_entry_filled:
        spread["status"] = "STAGING"
    elif any_entry_filled and all_closed_after_entry:
        spread["status"] = "CLOSED"
    elif all_entries_complete and any_open_leg:
        # Check if any leg has already exited while sibling legs remain open
        some_leg_flat = any(
            int(l.get("entry_filled_quantity", 0)) > 0 and int(l.get("open_signed_qty", 0)) == 0
            for l in legs
        )
        spread["status"] = "PARTIAL_EXIT" if some_leg_flat else "OPEN"
    else:
        spread["status"] = "PARTIAL_ENTRY"

    spread["updated_at_ist"] = now_ist_iso()


def create_spread_group(
    params: Dict[str, Any], ledger_path: Optional[Path] = None
) -> Dict[str, Any]:
    """
    Creates a uniquely tagged multi-leg spread set (`STAGING` or `OPEN`) and pre-generates
    exact Zerodha `<=20` char order tags (`entry_tag`, `exit_tag`, `roll_tag`) for every leg
    so legs and GTTs can be placed together OR separately at any later time.
    """
    ledger = load_ledger(ledger_path)
    legs_input = params.get("legs") or []
    if len(legs_input) < 2:
        raise ValueError("A spread group requires at least 2 legs.")

    expiry = str(params.get("expiry") or legs_input[0].get("expiry") or "").strip()
    strategy_name = str(params.get("strategy") or "VERTICAL_SPREAD").upper()
    underlying = str(params.get("underlying") or "NIFTY").upper()
    exp_code = _compact_expiry_code(expiry)

    # Pick anchor strike (first short leg strike if present, else first leg strike)
    short_candidates = [
        l for l in legs_input
        if int(l.get("signed_qty", 0)) < 0
        or str(l.get("side", "")).upper() == "SHORT"
        or str(l.get("entry_transaction_type", "")).upper() == "SELL"
    ]
    anchor_leg = short_candidates[0] if short_candidates else legs_input[0]
    opt_char = str(anchor_leg.get("opt_type") or "CE").upper()[:1]
    anchor_strike = int(round(float(anchor_leg.get("strike") or 0)))
    strike_5 = f"{anchor_strike % 100000:05d}"

    # Base 14 chars: NSP (3) + exp_code (5) + opt_char (1) + strike_5 (5) = 14 chars
    base_14 = f"NSP{exp_code}{opt_char}{strike_5}".upper()
    existing_tags = {str(s.get("group_tag", "")).upper() for s in ledger.get("spreads", [])}
    seq_2 = _allocate_sequence_code(existing_tags, base_14)
    group_tag = f"{base_14}{seq_2}"  # Guaranteed 16 alphanumeric chars!

    strikes_slug = "-".join(str(int(round(float(l.get("strike", 0))))) for l in legs_input)
    spread_id = params.get("spread_id") or f"NSP-{expiry or exp_code}-{strategy_name}-{strikes_slug}-{seq_2}"

    slot_codes = build_leg_slot_codes(legs_input)
    built_legs: List[Dict[str, Any]] = []

    for idx, (raw_leg, slot) in enumerate(zip(legs_input, slot_codes), start=1):
        signed_qty = int(raw_leg.get("signed_qty") or 0)
        if signed_qty == 0:
            qty_abs = abs(int(raw_leg.get("quantity") or 65))
            is_short = (
                str(raw_leg.get("side", "")).upper() == "SHORT"
                or str(raw_leg.get("entry_transaction_type", "")).upper() == "SELL"
            )
            signed_qty = -qty_abs if is_short else qty_abs

        is_short_leg = signed_qty < 0
        entry_tx = "SELL" if is_short_leg else "BUY"
        exit_tx = "BUY" if is_short_leg else "SELL"
        leg_id = str(raw_leg.get("leg_id") or slot)

        leg_record: Dict[str, Any] = {
            "leg_id": leg_id,
            "slot_code": slot,
            "leg_index": idx,
            "side": "SHORT" if is_short_leg else "LONG",
            "role": str(
                raw_leg.get("role")
                or f"{'SHORT' if is_short_leg else 'LONG'}_{str(raw_leg.get('opt_type', 'CE')).upper()}"
            ),
            "exchange": str(raw_leg.get("exchange") or "NFO").upper(),
            "tradingsymbol": str(raw_leg["tradingsymbol"]).strip().upper(),
            "opt_type": str(raw_leg.get("opt_type") or "CE").upper(),
            "strike": float(raw_leg["strike"]),
            "expiry": str(raw_leg.get("expiry") or expiry),
            "product": str(raw_leg.get("product") or params.get("product") or "NRML").upper(),
            "target_signed_qty": signed_qty,
            "open_signed_qty": 0,
            "entry_transaction_type": entry_tx,
            "exit_transaction_type": exit_tx,
            "order_tags": {
                "entry": make_order_tag(group_tag, "ENTRY", slot),
                "exit": make_order_tag(group_tag, "EXIT", slot),
                "roll": make_order_tag(group_tag, "ROLL", slot),
            },
            "entry_filled_quantity": 0,
            "exit_filled_quantity": 0,
            "avg_entry_price": None,
            "avg_exit_price": None,
            "orders": [],
            "active_gtt": None,
            "gtt_history": [],
        }

        # Optional inline entry order backfill (e.g., registering already-placed legs)
        if raw_leg.get("entry_order_id") or raw_leg.get("avg_entry_price") is not None:
            fill_q = abs(signed_qty)
            leg_record["orders"].append(
                {
                    "order_id": str(raw_leg.get("entry_order_id") or f"MANUAL-{group_tag}-{slot}"),
                    "phase": "ENTRY",
                    "transaction_type": entry_tx,
                    "quantity": fill_q,
                    "filled_quantity": fill_q,
                    "average_price": float(raw_leg.get("avg_entry_price") or 0.0),
                    "tag": str(raw_leg.get("entry_order_tag") or ""),
                    "order_timestamp": str(raw_leg.get("entry_timestamp") or now_ist_iso()),
                    "bound_at_ist": now_ist_iso(),
                }
            )
        built_legs.append(leg_record)

    spread_record: Dict[str, Any] = {
        "spread_id": spread_id,
        "group_tag": group_tag,
        "underlying": underlying,
        "strategy": strategy_name,
        "expiry": expiry,
        "status": "STAGING",
        "created_at_ist": now_ist_iso(),
        "updated_at_ist": now_ist_iso(),
        "net_entry_credit_pts": None,
        "notes": str(params.get("notes") or ""),
        "legs": built_legs,
    }
    _recompute_spread_metrics(spread_record)
    ledger["spreads"].append(spread_record)
    saved_path = save_ledger(ledger, ledger_path)
    return {
        "ok": True,
        "ledger_path": str(saved_path),
        "spread": redact_sensitive(spread_record),
    }


def _find_spread_and_leg(
    ledger: Dict[str, Any],
    *,
    spread_id: Optional[str] = None,
    group_tag: Optional[str] = None,
    leg_id: Optional[str] = None,
    slot_code: Optional[str] = None,
    tradingsymbol: Optional[str] = None,
    expected_tx_type: Optional[str] = None,
    phase: str = "ENTRY",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Deterministically resolves `(spread, leg)` by explicit IDs, by parsed Kite `tag`,
    or (when unambiguous) by open `(tradingsymbol, expected_tx_type)`.
    """
    candidates: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    sym_upper = str(tradingsymbol or "").strip().upper()
    tx_upper = str(expected_tx_type or "").strip().upper()
    gt_upper = str(group_tag or "").strip().upper()

    for sp in ledger.get("spreads", []):
        if spread_id and sp.get("spread_id") != spread_id:
            continue
        if gt_upper and str(sp.get("group_tag", "")).upper() != gt_upper:
            continue
        if not spread_id and not gt_upper and sp.get("status") == "CLOSED":
            continue

        for leg in sp.get("legs", []):
            if leg_id and str(leg.get("leg_id")).upper() != str(leg_id).upper():
                continue
            if slot_code and str(leg.get("slot_code")).upper() != str(slot_code).upper():
                continue
            if sym_upper and str(leg.get("tradingsymbol")).upper() != sym_upper:
                continue
            if tx_upper:
                want_tx = (
                    leg.get("entry_transaction_type")
                    if phase.upper() == "ENTRY"
                    else leg.get("exit_transaction_type")
                )
                if want_tx != tx_upper:
                    continue
            candidates.append((sp, leg))

    if not candidates:
        raise ValueError(
            f"No matching spread leg found for spread_id={spread_id!r}, group_tag={group_tag!r}, "
            f"leg_id={leg_id!r}, slot={slot_code!r}, symbol={tradingsymbol!r}, tx={expected_tx_type!r}."
        )
    if len(candidates) > 1:
        ids = [f"{s['spread_id']}:{l['leg_id']}" for s, l in candidates]
        raise ValueError(
            f"Ambiguous leg match ({ids}); supply explicit spread_id/group_tag and leg_id."
        )
    return candidates[0]


def bind_order_to_leg(
    params: Dict[str, Any], ledger_path: Optional[Path] = None
) -> Dict[str, Any]:
    """
    Attaches a placed/executed Kite order (`order_id`) to its exact `(spread_id, leg_id)`,
    validating symbol, product, and transaction side. Idempotent if `order_id` already exists.
    """
    ledger = load_ledger(ledger_path)
    order_id = str(params["order_id"]).strip()
    raw_tag = str(params.get("tag") or "").strip()
    parsed_tag = parse_order_tag(raw_tag)

    phase = str(params.get("phase") or (parsed_tag["phase"] if parsed_tag else "ENTRY")).upper()
    group_tag = params.get("group_tag") or (parsed_tag["group_tag"] if parsed_tag else None)
    slot_code = params.get("slot_code") or (parsed_tag["slot_code"] if parsed_tag else None)

    spread, leg = _find_spread_and_leg(
        ledger,
        spread_id=params.get("spread_id"),
        group_tag=group_tag,
        leg_id=params.get("leg_id"),
        slot_code=slot_code,
        tradingsymbol=params.get("tradingsymbol"),
        expected_tx_type=params.get("transaction_type"),
        phase=phase,
    )

    sym = str(params.get("tradingsymbol") or leg["tradingsymbol"]).strip().upper()
    if sym != leg["tradingsymbol"]:
        raise ValueError(
            f"Order symbol mismatch: order has {sym}, but leg {leg['leg_id']} expects {leg['tradingsymbol']}."
        )

    expected_tx = (
        leg["entry_transaction_type"] if phase == "ENTRY" else leg["exit_transaction_type"]
    )
    tx = str(params.get("transaction_type") or expected_tx).strip().upper()
    if tx != expected_tx:
        raise ValueError(
            f"Order side mismatch on {leg['tradingsymbol']} ({phase}): got {tx}, expected {expected_tx}."
        )

    product = str(params.get("product") or leg["product"]).strip().upper()
    if product != leg["product"]:
        raise ValueError(
            f"Order product mismatch on {leg['tradingsymbol']}: got {product}, expected {leg['product']}."
        )

    filled_qty = int(
        params.get("filled_quantity")
        if params.get("filled_quantity") is not None
        else params.get("quantity") or abs(int(leg["target_signed_qty"]))
    )
    total_qty = int(params.get("quantity") or filled_qty)
    avg_price = float(params.get("average_price") or params.get("price") or 0.0)

    existing = next((o for o in leg["orders"] if str(o.get("order_id")) == order_id), None)
    order_entry = {
        "order_id": order_id,
        "phase": phase,
        "transaction_type": tx,
        "product": product,
        "quantity": total_qty,
        "filled_quantity": filled_qty,
        "average_price": avg_price,
        "status": str(params.get("status") or "COMPLETE").upper(),
        "tag": raw_tag,
        "order_timestamp": str(params.get("order_timestamp") or now_ist_iso()),
        "bound_at_ist": existing.get("bound_at_ist", now_ist_iso()) if existing else now_ist_iso(),
    }
    if existing is not None:
        existing.update(order_entry)
    else:
        leg["orders"].append(order_entry)

    _recompute_spread_metrics(spread)
    saved_path = save_ledger(ledger, ledger_path)
    return {
        "ok": True,
        "ledger_path": str(saved_path),
        "spread_id": spread["spread_id"],
        "group_tag": spread["group_tag"],
        "leg_id": leg["leg_id"],
        "spread_status": spread["status"],
        "leg": redact_sensitive(leg),
    }


def bind_gtt_to_leg(
    params: Dict[str, Any], ledger_path: Optional[Path] = None
) -> Dict[str, Any]:
    """
    Explicitly binds a Zerodha GTT (`trigger_id`, `single` or `two-leg`) to its exact
    `(spread_id, leg_id)`, enforcing strict symbol, product, closing-side (`BUY` for Short leg,
    `SELL` for Long leg), and quantity checks. Automatically archives prior GTTs into
    `gtt_history` when ratcheting/replacing triggers later in the trade!
    """
    ledger = load_ledger(ledger_path)
    trigger_id = int(params["trigger_id"])

    spread, leg = _find_spread_and_leg(
        ledger,
        spread_id=params.get("spread_id"),
        group_tag=params.get("group_tag"),
        leg_id=params.get("leg_id"),
        slot_code=params.get("slot_code"),
        tradingsymbol=params.get("tradingsymbol"),
        expected_tx_type=params.get("transaction_type"),
        phase="EXIT",
    )

    sym = str(params.get("tradingsymbol") or leg["tradingsymbol"]).strip().upper()
    if sym != leg["tradingsymbol"]:
        raise ValueError(
            f"GTT symbol mismatch: GTT #{trigger_id} is on {sym}, leg {leg['leg_id']} is {leg['tradingsymbol']}."
        )

    tx = str(params.get("transaction_type") or leg["exit_transaction_type"]).strip().upper()
    if tx != leg["exit_transaction_type"]:
        raise ValueError(
            f"GTT side mismatch on {sym}: GTT #{trigger_id} has {tx}, but closing {leg['side']} leg requires {leg['exit_transaction_type']}."
        )

    product = str(params.get("product") or leg["product"]).strip().upper()
    if product != leg["product"]:
        raise ValueError(
            f"GTT product mismatch on {sym}: GTT #{trigger_id} has {product}, expected {leg['product']}."
        )

    expected_qty = abs(int(leg["open_signed_qty"] or leg["target_signed_qty"]))
    gtt_qty = int(params.get("quantity") or expected_qty)
    if gtt_qty != expected_qty and not params.get("allow_partial_qty", False):
        raise ValueError(
            f"GTT quantity mismatch on {sym}: GTT #{trigger_id} has qty={gtt_qty}, expected {expected_qty}."
        )

    # Prevent the same trigger_id from being bound to two different legs/spreads
    for other_sp in ledger.get("spreads", []):
        for other_leg in other_sp.get("legs", []):
            act = other_leg.get("active_gtt")
            if act and int(act.get("trigger_id", -1)) == trigger_id:
                if other_sp["spread_id"] != spread["spread_id"] or other_leg["leg_id"] != leg["leg_id"]:
                    raise ValueError(
                        f"GTT #{trigger_id} is already bound to {other_sp['spread_id']}:{other_leg['leg_id']}."
                    )

    prev_active = leg.get("active_gtt")
    if prev_active and int(prev_active.get("trigger_id", -1)) != trigger_id:
        archived = dict(prev_active)
        archived["status"] = "superseded"
        archived["superseded_by"] = trigger_id
        archived["superseded_at_ist"] = now_ist_iso()
        leg.setdefault("gtt_history", []).append(archived)

    gtt_record = {
        "trigger_id": trigger_id,
        "trigger_type": str(params.get("trigger_type") or "two-leg").lower(),
        "tradingsymbol": sym,
        "transaction_type": tx,
        "product": product,
        "quantity": gtt_qty,
        "trigger_values": list(params.get("trigger_values") or []),
        "limit_prices": list(params.get("limit_prices") or []),
        "oco_regime": str(params.get("oco_regime") or ""),
        "status": str(params.get("status") or "active").lower(),
        "bound_at_ist": now_ist_iso(),
    }
    leg["active_gtt"] = gtt_record
    spread["updated_at_ist"] = now_ist_iso()
    saved_path = save_ledger(ledger, ledger_path)
    return {
        "ok": True,
        "ledger_path": str(saved_path),
        "spread_id": spread["spread_id"],
        "group_tag": spread["group_tag"],
        "leg_id": leg["leg_id"],
        "active_gtt": gtt_record,
    }


def reconcile_with_kite(
    params: Dict[str, Any], ledger_path: Optional[Path] = None
) -> Dict[str, Any]:
    """
    Reconciles the spread ledger against live Zerodha Kite MCP snapshots (`positions`, `orders`, `gtts`):
    1. Auto-binds any `COMPLETE` Kite orders carrying a valid `NSP...` order tag.
    2. Syncs live GTT statuses (`active`, `triggered`, `disabled`, `cancelled`, `rejected`).
    3. Compares net open quantities per `(tradingsymbol, product)` against summed open spread legs.
    4. Flags `SHORT_FLAT_CONFIRMED` (Short leg closed while Long hedge remains open!),
       `orphan_gtt_ids_to_cancel` (active GTTs on flat/closed legs), and `unmapped_active_gtts`.
    """
    ledger = load_ledger(ledger_path)
    raw_positions = params.get("positions") or []
    raw_orders = params.get("orders") or []
    raw_gtts = params.get("gtts") or []

    # Unwrap {"data": [...]} if raw MCP responses were passed directly
    if isinstance(raw_positions, dict):
        raw_positions = raw_positions.get("data") or []
    if isinstance(raw_orders, dict):
        raw_orders = raw_orders.get("data") or []
    if isinstance(raw_gtts, dict):
        raw_gtts = raw_gtts.get("data") or []

    auto_bound_orders: List[str] = []
    # 1. Auto-ingest COMPLETE tagged orders
    for ord_row in raw_orders:
        if str(ord_row.get("status", "")).upper() != "COMPLETE":
            continue
        parsed = parse_order_tag(str(ord_row.get("tag") or ""))
        if not parsed:
            continue
        try:
            sp, leg = _find_spread_and_leg(
                ledger,
                group_tag=parsed["group_tag"],
                slot_code=parsed["slot_code"],
                phase=parsed["phase"],
            )
            oid = str(ord_row.get("order_id"))
            already = any(str(o.get("order_id")) == oid for o in leg.get("orders", []))
            if not already:
                leg["orders"].append(
                    {
                        "order_id": oid,
                        "phase": parsed["phase"],
                        "transaction_type": str(ord_row.get("transaction_type", "")).upper(),
                        "product": str(ord_row.get("product", leg["product"])).upper(),
                        "quantity": int(ord_row.get("quantity") or 0),
                        "filled_quantity": int(ord_row.get("filled_quantity") or 0),
                        "average_price": float(ord_row.get("average_price") or 0.0),
                        "status": "COMPLETE",
                        "tag": parsed["raw_tag"],
                        "order_timestamp": str(ord_row.get("order_timestamp") or now_ist_iso()),
                        "bound_at_ist": now_ist_iso(),
                    }
                )
                auto_bound_orders.append(oid)
                _recompute_spread_metrics(sp)
        except ValueError:
            continue

    # 2. Index live GTTs by trigger_id
    gtt_by_id: Dict[int, Dict[str, Any]] = {}
    for g in raw_gtts:
        gid = g.get("id") or g.get("trigger_id")
        if gid is not None:
            gtt_by_id[int(gid)] = g

    bound_gtt_ids: set[int] = set()
    orphan_gtt_ids_to_cancel: List[int] = []

    # 3. Index live net positions by (tradingsymbol, product)
    live_net_qty: Dict[Tuple[str, str], int] = {}
    for p in raw_positions:
        view_type = str(p.get("view") or "net").lower()
        if view_type != "net":
            continue
        key = (
            str(p.get("tradingsymbol") or "").strip().upper(),
            str(p.get("product") or "NRML").strip().upper(),
        )
        live_net_qty[key] = live_net_qty.get(key, 0) + int(p.get("quantity") or 0)

    # Also handle position lists that have no `view` field
    if not live_net_qty and raw_positions:
        for p in raw_positions:
            if "view" not in p:
                key = (
                    str(p.get("tradingsymbol") or "").strip().upper(),
                    str(p.get("product") or "NRML").strip().upper(),
                )
                live_net_qty[key] = live_net_qty.get(key, 0) + int(p.get("quantity") or 0)

    ledger_expected_qty: Dict[Tuple[str, str], int] = {}
    alerts: List[Dict[str, Any]] = []

    for sp in ledger.get("spreads", []):
        for leg in sp.get("legs", []):
            act = leg.get("active_gtt")
            if act:
                tid = int(act["trigger_id"])
                bound_gtt_ids.add(tid)
                if tid in gtt_by_id:
                    live_g = gtt_by_id[tid]
                    act["status"] = str(live_g.get("status") or act["status"]).lower()
                    cond = live_g.get("condition") or {}
                    if cond.get("trigger_values"):
                        act["trigger_values"] = list(cond["trigger_values"])
                    orders_g = live_g.get("orders") or []
                    if orders_g:
                        act["limit_prices"] = [float(o.get("price") or 0.0) for o in orders_g]

            if sp.get("status") in ("OPEN", "PARTIAL_ENTRY", "PARTIAL_EXIT"):
                key = (leg["tradingsymbol"], leg["product"])
                broker_q = live_net_qty.get(key, 0)
                ledger_expected_qty[key] = ledger_expected_qty.get(key, 0) + int(leg["open_signed_qty"])

                # Detect live GTT fill when broker shows short leg is now 0!
                if leg["side"] == "SHORT" and int(leg["open_signed_qty"]) < 0 and broker_q == 0:
                    alerts.append(
                        {
                            "type": "SHORT_FLAT_CONFIRMED",
                            "spread_id": sp["spread_id"],
                            "group_tag": sp["group_tag"],
                            "short_leg": leg["tradingsymbol"],
                            "message": (
                                f"Short leg {leg['tradingsymbol']} is FLAT at broker (qty=0) while spread "
                                f"{sp['spread_id']} is still active. Immediately trail or close remaining Long hedge leg(s)!"
                            ),
                        }
                    )

            # Flag active GTTs sitting on legs whose broker position is already flat!
            if act and act.get("status") == "active":
                key = (leg["tradingsymbol"], leg["product"])
                if sp.get("status") == "CLOSED" or (raw_positions and live_net_qty.get(key, 0) == 0):
                    orphan_gtt_ids_to_cancel.append(int(act["trigger_id"]))
                    alerts.append(
                        {
                            "type": "ORPHAN_ACTIVE_GTT_ON_FLAT_LEG",
                            "spread_id": sp["spread_id"],
                            "leg_id": leg["leg_id"],
                            "trigger_id": int(act["trigger_id"]),
                            "tradingsymbol": leg["tradingsymbol"],
                            "message": (
                                f"Active GTT #{act['trigger_id']} on {leg['tradingsymbol']} belongs to a flat/closed leg -- cancel immediately!"
                            ),
                        }
                    )

    # Check aggregate symbol quantity mismatches across ledger vs broker
    all_keys = set(live_net_qty.keys()) | set(ledger_expected_qty.keys())
    qty_mismatches: List[Dict[str, Any]] = []
    for sym, prod in sorted(all_keys):
        if not sym.startswith("NIFTY"):
            continue
        b_qty = live_net_qty.get((sym, prod), 0)
        l_qty = ledger_expected_qty.get((sym, prod), 0)
        if b_qty != l_qty:
            qty_mismatches.append(
                {
                    "tradingsymbol": sym,
                    "product": prod,
                    "broker_net_qty": b_qty,
                    "ledger_open_qty": l_qty,
                    "delta_qty": b_qty - l_qty,
                }
            )

    unmapped_active_gtts = [
        {
            "trigger_id": tid,
            "tradingsymbol": str((g.get("condition") or {}).get("tradingsymbol") or ""),
            "trigger_values": (g.get("condition") or {}).get("trigger_values") or [],
        }
        for tid, g in sorted(gtt_by_id.items())
        if str(g.get("status") or "").lower() == "active"
        and str((g.get("condition") or {}).get("tradingsymbol") or "").startswith("NIFTY")
        and tid not in bound_gtt_ids
    ]

    saved_path = save_ledger(ledger, ledger_path)
    active_spreads = [
        redact_sensitive(s)
        for s in ledger.get("spreads", [])
        if s.get("status") != "CLOSED"
    ]
    return {
        "ok": True,
        "ledger_path": str(saved_path),
        "auto_bound_orders": auto_bound_orders,
        "active_spread_count": len(active_spreads),
        "active_spreads": active_spreads,
        "orphan_gtt_ids_to_cancel": sorted(set(orphan_gtt_ids_to_cancel)),
        "unmapped_active_gtts": unmapped_active_gtts,
        "qty_mismatches": qty_mismatches,
        "alerts": alerts,
    }


def list_spreads(
    include_closed: bool = False, ledger_path: Optional[Path] = None
) -> Dict[str, Any]:
    ledger = load_ledger(ledger_path)
    rows = [
        redact_sensitive(s)
        for s in ledger.get("spreads", [])
        if include_closed or s.get("status") != "CLOSED"
    ]
    return {
        "ok": True,
        "ledger_path": str(ledger_path or resolve_ledger_path()),
        "count": len(rows),
        "spreads": rows,
    }


def run_cli_payload(payload: Dict[str, Any], ledger_path: Optional[Path] = None) -> Dict[str, Any]:
    mode = str(payload.get("mode") or "list").strip().lower()
    params = payload.get("params") or {}
    if mode in ("create", "create_spread"):
        return create_spread_group(params, ledger_path=ledger_path)
    if mode in ("bind_order", "attach_order"):
        return bind_order_to_leg(params, ledger_path=ledger_path)
    if mode in ("bind_gtt", "attach_gtt"):
        return bind_gtt_to_leg(params, ledger_path=ledger_path)
    if mode == "reconcile":
        return reconcile_with_kite(params, ledger_path=ledger_path)
    if mode == "list":
        return list_spreads(bool(params.get("include_closed", False)), ledger_path=ledger_path)
    raise ValueError(
        f"Unknown mode '{mode}'. Supported modes: create, bind_order, bind_gtt, reconcile, list."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="NIFTY Spread Pilot Multi-Leg Order & GTT Ledger")
    parser.add_argument("json_payload", nargs="?", help="JSON payload string (or pipe via stdin)")
    parser.add_argument("--ledger-path", default=None, help="Optional custom ledger JSON path")
    args = parser.parse_args()

    raw = args.json_payload
    if not raw and not sys.stdin.isatty():
        raw = sys.stdin.read().strip()
    payload = json.loads(raw) if raw else {"mode": "list"}

    lpath = resolve_ledger_path(args.ledger_path)
    out = run_cli_payload(payload, ledger_path=lpath)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
