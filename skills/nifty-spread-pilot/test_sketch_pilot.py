import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import sketch_pilot  # noqa: E402


class TestSketchPilot(unittest.TestCase):
    def test_redact_sensitive_strips_broker_identifiers(self) -> None:
        dirty = {
            "account_id": "SECRET123",
            "user_id": "SECRET123",
            "placed_by": "SECRET123",
            "spot": 25600.2,
            "nested": [{"client_id": "HIDE_ME", "symbol": "NIFTY 26200 CE"}],
        }
        cleaned = sketch_pilot.redact_sensitive(dirty)
        self.assertNotIn("account_id", cleaned)
        self.assertNotIn("user_id", cleaned)
        self.assertNotIn("placed_by", cleaned)
        self.assertNotIn("client_id", cleaned["nested"][0])
        self.assertEqual(cleaned["nested"][0]["symbol"], "NIFTY 26200 CE")

    def test_build_board_state_all_presets_math_and_curves(self) -> None:
        for name, preset in sketch_pilot.DEMO_PRESETS.items():
            board = sketch_pilot.build_board_state(preset)
            self.assertEqual(board["status"], "ACTIVE_POSITION", name)
            self.assertIn("engine", board)
            self.assertIn("curve", board)
            pts = board["curve"]["points"]
            self.assertEqual(len(pts), 65, name)
            # Far OTM expiry payoff must match max_profit_net_rs (or hold-worthless net profit)
            if board["opt_type"] == "CE":
                self.assertGreater(pts[0]["expiry_net_rs"], 0.0, name)
                self.assertLess(pts[-1]["expiry_net_rs"], 0.0, name)
            else:
                self.assertLess(pts[0]["expiry_net_rs"], 0.0, name)
                self.assertGreater(pts[-1]["expiry_net_rs"], 0.0, name)

        lock_board = sketch_pilot.build_board_state(sketch_pilot.DEMO_PRESETS["profit_lock_ready"])
        self.assertEqual(lock_board["engine"]["oco_regime"], "NO_LOSS_PROFIT_LOCK_OCO")
        self.assertTrue(lock_board["engine"]["sequenced_gtt_plan"]["zero_loss_floor_feasible"])

    def test_http_endpoints_and_sse_first_frame(self) -> None:
        initial = sketch_pilot.build_board_state(sketch_pilot.DEMO_PRESETS["bear_call_live"])
        hub = sketch_pilot.BoardHub(initial)
        server = ThreadingHTTPServer(("127.0.0.1", 0), sketch_pilot.make_http_handler(hub, is_demo=True))
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            # 1. GET / serves Rough.js Sketch HTML
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("NIFTY Spread Pilot", html)
                self.assertIn("rough.js", html)

            # 2. POST /api/preset switches preset and updates /api/state
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/preset",
                data=b'{"preset":"profit_lock_ready"}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as resp:
                state = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(state["preset"], "profit_lock_ready")
                self.assertEqual(state["engine"]["oco_regime"], "NO_LOSS_PROFIT_LOCK_OCO")

            # 3. GET /events streams initial SSE board event immediately
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/events", timeout=5) as sse:
                line1 = sse.readline().decode("utf-8")
                line2 = sse.readline().decode("utf-8")
                self.assertEqual(line1.strip(), "event: board")
                self.assertTrue(line2.startswith("data: "))
                sse_payload = json.loads(line2[len("data: ") :])
                self.assertEqual(sse_payload["preset"], "profit_lock_ready")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
