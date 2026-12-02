import json
import tempfile
import unittest
from pathlib import Path
import sys

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import spread_ledger  # noqa: E402


class TestSpreadLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger_path = Path(self._tmp.name) / "spread_ledger.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_2leg_and_4leg_tags_fit_zerodha_20_char_alphanumeric_limit(self) -> None:
        # 1. Classic 2-leg Bear Call spread
        res2 = spread_ledger.create_spread_group(
            {
                "strategy": "BEAR_CALL",
                "expiry": "2026-12-08",
                "legs": [
                    {
                        "tradingsymbol": "NIFTY26D0826500CE",
                        "opt_type": "CE",
                        "strike": 26500,
                        "signed_qty": 130,
                    },
                    {
                        "tradingsymbol": "NIFTY26D0826200CE",
                        "opt_type": "CE",
                        "strike": 26200,
                        "signed_qty": -130,
                    },
                ],
            },
            ledger_path=self.ledger_path,
        )
        sp2 = res2["spread"]
        self.assertEqual(sp2["group_tag"], "NSP26D08C26200A1")
        self.assertEqual(len(sp2["group_tag"]), 16)
        for leg in sp2["legs"]:
            for phase_key, tag in leg["order_tags"].items():
                self.assertTrue(spread_ledger.TAG_REGEX.match(tag), tag)
                self.assertLessEqual(len(tag), 20)
                parsed = spread_ledger.parse_order_tag(tag)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed["group_tag"], sp2["group_tag"])
                self.assertEqual(parsed["phase"], phase_key.upper())
                self.assertEqual(parsed["slot_code"], leg["slot_code"])

        # 2. Second spread on same expiry + anchor strike increments sequence A1 -> A2
        res_dup = spread_ledger.create_spread_group(
            {
                "strategy": "BEAR_CALL",
                "expiry": "2026-12-08",
                "legs": [
                    {
                        "tradingsymbol": "NIFTY26D0826450CE",
                        "opt_type": "CE",
                        "strike": 26450,
                        "signed_qty": 65,
                    },
                    {
                        "tradingsymbol": "NIFTY26D0826200CE",
                        "opt_type": "CE",
                        "strike": 26200,
                        "signed_qty": -65,
                    },
                ],
            },
            ledger_path=self.ledger_path,
        )
        self.assertEqual(res_dup["spread"]["group_tag"], "NSP26D08C26200A2")

        # 3. 4-leg Iron Condor (S1, L1, S2, L2 -> 19 chars <= 20)
        res4 = spread_ledger.create_spread_group(
            {
                "strategy": "IRON_CONDOR",
                "expiry": "2026-12-08",
                "legs": [
                    {"tradingsymbol": "NIFTY26D0824900PE", "opt_type": "PE", "strike": 24900, "signed_qty": 65},
                    {"tradingsymbol": "NIFTY26D0825100PE", "opt_type": "PE", "strike": 25100, "signed_qty": -65},
                    {"tradingsymbol": "NIFTY26D0826200CE", "opt_type": "CE", "strike": 26200, "signed_qty": -65},
                    {"tradingsymbol": "NIFTY26D0826400CE", "opt_type": "CE", "strike": 26400, "signed_qty": 65},
                ],
            },
            ledger_path=self.ledger_path,
        )
        slots = [l["slot_code"] for l in res4["spread"]["legs"]]
        self.assertEqual(slots, ["L1", "S1", "S2", "L2"])
        for leg in res4["spread"]["legs"]:
            for tag in leg["order_tags"].values():
                self.assertEqual(len(tag), 19)
                self.assertTrue(spread_ledger.TAG_REGEX.match(tag))

    def test_asynchronous_order_and_gtt_binding_plus_ratchet_history(self) -> None:
        created = spread_ledger.create_spread_group(
            {
                "strategy": "BEAR_CALL",
                "expiry": "2026-12-08",
                "legs": [
                    {"tradingsymbol": "NIFTY26D0826500CE", "opt_type": "CE", "strike": 26500, "signed_qty": 130},
                    {"tradingsymbol": "NIFTY26D0826200CE", "opt_type": "CE", "strike": 26200, "signed_qty": -130},
                ],
            },
            ledger_path=self.ledger_path,
        )["spread"]
        self.assertEqual(created["status"], "STAGING")
        gt = created["group_tag"]

        # Step 1: Long hedge placed first -> PARTIAL_ENTRY
        b1 = spread_ledger.bind_order_to_leg(
            {
                "order_id": "ORD-LONG-1",
                "tag": f"{gt}EL",
                "tradingsymbol": "NIFTY26D0826500CE",
                "transaction_type": "BUY",
                "product": "NRML",
                "quantity": 130,
                "filled_quantity": 130,
                "average_price": 17.40,
            },
            ledger_path=self.ledger_path,
        )
        self.assertEqual(b1["spread_status"], "PARTIAL_ENTRY")

        # Step 2: Short leg placed minutes later -> OPEN with exact 27.10 pts credit
        b2 = spread_ledger.bind_order_to_leg(
            {
                "order_id": "ORD-SHORT-1",
                "tag": f"{gt}ES",
                "tradingsymbol": "NIFTY26D0826200CE",
                "transaction_type": "SELL",
                "product": "NRML",
                "quantity": 130,
                "filled_quantity": 130,
                "average_price": 44.50,
            },
            ledger_path=self.ledger_path,
        )
        self.assertEqual(b2["spread_status"], "OPEN")
        active_sp = spread_ledger.list_spreads(ledger_path=self.ledger_path)["spreads"][0]
        self.assertAlmostEqual(active_sp["net_entry_credit_pts"], 27.10, places=2)

        # Step 3: Wrong-side GTT on Short leg (SELL instead of BUY) MUST fail closed
        with self.assertRaises(ValueError):
            spread_ledger.bind_gtt_to_leg(
                {
                    "spread_id": created["spread_id"],
                    "leg_id": "S",
                    "trigger_id": 9001,
                    "tradingsymbol": "NIFTY26D0826200CE",
                    "transaction_type": "SELL",
                    "quantity": 130,
                },
                ledger_path=self.ledger_path,
            )

        # Step 4: Bind valid initial GTTs separately, then ratchet Short GTT -> archives into gtt_history
        spread_ledger.bind_gtt_to_leg(
            {
                "spread_id": created["spread_id"],
                "leg_id": "S",
                "trigger_id": 1001,
                "tradingsymbol": "NIFTY26D0826200CE",
                "transaction_type": "BUY",
                "quantity": 130,
                "trigger_values": [8.25, 102.25],
                "limit_prices": [9.75, 106.25],
                "oco_regime": "LOSS_MINIMIZATION_OCO",
            },
            ledger_path=self.ledger_path,
        )
        spread_ledger.bind_gtt_to_leg(
            {
                "spread_id": created["spread_id"],
                "leg_id": "L",
                "trigger_id": 1002,
                "tradingsymbol": "NIFTY26D0826500CE",
                "transaction_type": "SELL",
                "quantity": 130,
                "trigger_values": [1.50, 49.25],
                "limit_prices": [0.25, 47.25],
                "oco_regime": "LOSS_MINIMIZATION_OCO",
            },
            ledger_path=self.ledger_path,
        )

        # Duplicate trigger_id across another leg must fail closed
        with self.assertRaises(ValueError):
            spread_ledger.bind_gtt_to_leg(
                {
                    "spread_id": created["spread_id"],
                    "leg_id": "L",
                    "trigger_id": 1001,
                    "tradingsymbol": "NIFTY26D0826500CE",
                    "transaction_type": "SELL",
                    "quantity": 130,
                },
                ledger_path=self.ledger_path,
            )

        # Ratchet Short GTT to #1003 -> #1001 moves to gtt_history as superseded
        spread_ledger.bind_gtt_to_leg(
            {
                "spread_id": created["spread_id"],
                "leg_id": "S",
                "trigger_id": 1003,
                "tradingsymbol": "NIFTY26D0826200CE",
                "transaction_type": "BUY",
                "quantity": 130,
                "trigger_values": [8.25, 43.45],
                "limit_prices": [9.75, 44.95],
                "oco_regime": "NO_LOSS_PROFIT_LOCK_OCO",
            },
            ledger_path=self.ledger_path,
        )
        sp_after = spread_ledger.list_spreads(ledger_path=self.ledger_path)["spreads"][0]
        short_leg = next(l for l in sp_after["legs"] if l["slot_code"] == "S")
        self.assertEqual(short_leg["active_gtt"]["trigger_id"], 1003)
        self.assertEqual(len(short_leg["gtt_history"]), 1)
        self.assertEqual(short_leg["gtt_history"][0]["trigger_id"], 1001)
        self.assertEqual(short_leg["gtt_history"][0]["status"], "superseded")

    def test_reconcile_auto_binds_tagged_orders_detects_short_flat_and_redacts_pii(self) -> None:
        created = spread_ledger.create_spread_group(
            {
                "strategy": "BEAR_CALL",
                "expiry": "2026-12-08",
                "legs": [
                    {"tradingsymbol": "NIFTY26D0826500CE", "opt_type": "CE", "strike": 26500, "signed_qty": 130},
                    {"tradingsymbol": "NIFTY26D0826200CE", "opt_type": "CE", "strike": 26200, "signed_qty": -130},
                ],
            },
            ledger_path=self.ledger_path,
        )["spread"]
        gt = created["group_tag"]

        # Reconcile raw Kite orders carrying NSP tags + sensitive account_id -> auto-binds & strips PII
        rec1 = spread_ledger.reconcile_with_kite(
            {
                "orders": [
                    {
                        "account_id": "SECRET_ACC",
                        "order_id": "O-1",
                        "status": "COMPLETE",
                        "tradingsymbol": "NIFTY26D0826500CE",
                        "transaction_type": "BUY",
                        "product": "NRML",
                        "quantity": 130,
                        "filled_quantity": 130,
                        "average_price": 17.40,
                        "tag": f"{gt}EL",
                    },
                    {
                        "account_id": "SECRET_ACC",
                        "order_id": "O-2",
                        "status": "COMPLETE",
                        "tradingsymbol": "NIFTY26D0826200CE",
                        "transaction_type": "SELL",
                        "product": "NRML",
                        "quantity": 130,
                        "filled_quantity": 130,
                        "average_price": 44.50,
                        "tag": f"{gt}ES",
                    },
                ],
                "positions": [
                    {"tradingsymbol": "NIFTY26D0826500CE", "product": "NRML", "quantity": 130, "view": "net"},
                    {"tradingsymbol": "NIFTY26D0826200CE", "product": "NRML", "quantity": -130, "view": "net"},
                ],
                "gtts": [
                    {"id": 555, "user_id": "SECRET_ACC", "status": "active", "condition": {"tradingsymbol": "NIFTY26D0826200CE", "trigger_values": [8.25, 102.25]}},
                ],
            },
            ledger_path=self.ledger_path,
        )
        self.assertEqual(rec1["auto_bound_orders"], ["O-1", "O-2"])
        self.assertEqual(rec1["qty_mismatches"], [])
        self.assertEqual(len(rec1["unmapped_active_gtts"]), 1)
        raw_disk = self.ledger_path.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_ACC", raw_disk)

        # Now bind GTT #777 on Long leg, and simulate Short leg GTT filling at broker (short qty -> 0)
        spread_ledger.bind_gtt_to_leg(
            {
                "spread_id": created["spread_id"],
                "leg_id": "L",
                "trigger_id": 777,
                "tradingsymbol": "NIFTY26D0826500CE",
                "transaction_type": "SELL",
                "quantity": 130,
            },
            ledger_path=self.ledger_path,
        )
        rec2 = spread_ledger.reconcile_with_kite(
            {
                "positions": [
                    {"tradingsymbol": "NIFTY26D0826500CE", "product": "NRML", "quantity": 130, "view": "net"},
                    {"tradingsymbol": "NIFTY26D0826200CE", "product": "NRML", "quantity": 0, "view": "net"},
                ],
                "gtts": [
                    {"id": 777, "status": "active", "condition": {"tradingsymbol": "NIFTY26D0826500CE", "trigger_values": [1.5, 49.25]}},
                ],
            },
            ledger_path=self.ledger_path,
        )
        alert_types = [a["type"] for a in rec2["alerts"]]
        self.assertIn("SHORT_FLAT_CONFIRMED", alert_types)


if __name__ == "__main__":
    unittest.main()
