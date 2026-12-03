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

    def test_market_window_preopen_intraday_and_weekend_rollover(self) -> None:
        ist = sketch_pilot.IST
        # Pre-open Thursday 06:50 IST -> opens same day 09:00 IST (130m = 7800s)
        pre = sketch_pilot.compute_nse_market_window(sketch_pilot.dt.datetime(2026, 12, 3, 6, 50, 0, tzinfo=ist))
        self.assertFalse(pre["is_open"])
        self.assertEqual(pre["seconds_until_open"], 130 * 60)
        self.assertIn("09:00 IST", pre["next_open_ist"])

        # Intraday Thursday 11:15 IST -> open
        live = sketch_pilot.compute_nse_market_window(sketch_pilot.dt.datetime(2026, 12, 3, 11, 15, 0, tzinfo=ist))
        self.assertTrue(live["is_open"])
        self.assertEqual(live["seconds_until_open"], 0)

        # Friday post-close 15:40 IST -> rolls over Sat/Sun to Monday 09:00 IST
        fri_after = sketch_pilot.compute_nse_market_window(sketch_pilot.dt.datetime(2026, 12, 4, 15, 40, 0, tzinfo=ist))
        self.assertFalse(fri_after["is_open"])
        self.assertTrue(fri_after["next_open_ist"].startswith("Mon 07-Dec 09:00 IST"))

    def test_classify_entra_error_and_sdk_auto_recreate_on_refresh(self) -> None:
        entra_exc = RuntimeError(
            "JSON-RPC Error -32603: Execution failed: GitHub credential authority error: "
            "Sign in to Microsoft Entra again to link this account."
        )
        info = sketch_pilot.classify_copilot_sdk_error(entra_exc)
        self.assertTrue(info["is_entra_or_github_auth"])
        self.assertTrue(info["reset_client"])
        self.assertIn("Microsoft Entra SSO expired", info["user_message"])

        timeout_info = sketch_pilot.classify_copilot_sdk_error(TimeoutError("Request timed out"))
        self.assertFalse(timeout_info["is_entra_or_github_auth"])
        self.assertFalse(timeout_info["reset_client"])

        sketch_pilot.silence_copilot_sdk_loggers()
        self.assertEqual(sketch_pilot.logging.getLogger("copilot._jsonrpc").level, sketch_pilot.logging.CRITICAL)

        # Verify _copilot_sdk_loop_async tears down stale client on Entra error and creates a fresh client on refresh
        import asyncio
        import types
        from unittest import mock

        created_clients = []
        stop_event = threading.Event()
        initial = sketch_pilot.build_board_state({"status": "FLAT_NO_POSITION", "mode": "copilot-sdk-live"})
        hub = sketch_pilot.BoardHub(initial)

        class FakeSession:
            def __init__(self, client_idx: int, publish_tool: object) -> None:
                self.client_idx = client_idx
                self.publish_tool = publish_tool

            async def send_and_wait(self, _prompt: str, timeout: float = 120.0) -> None:
                if self.client_idx == 1:
                    hub.trigger_refresh()
                    raise entra_exc
                # Second client succeeds and stops loop
                self.publish_tool.handler(
                    {"status": "FLAT_NO_POSITION", "nifty_spot": 25600.0, "india_vix": 16.1, "ai_note": "Reconnected OK"}
                )
                stop_event.set()

        class FakeClient:
            def __init__(self, **_kwargs: object) -> None:
                self.idx = len(created_clients) + 1
                self.stopped = False
                created_clients.append(self)

            async def start(self) -> None:
                return None

            async def stop(self) -> None:
                self.stopped = True

            async def create_session(self, **kwargs: object) -> FakeSession:
                return FakeSession(self.idx, kwargs["tools"][0])

        class FakeTool:
            def __init__(self, **kwargs: object) -> None:
                self.handler = kwargs["handler"]

        fake_mod = types.ModuleType("copilot")
        fake_mod.CopilotClient = FakeClient  # type: ignore[attr-defined]
        fake_mod.PermissionHandler = types.SimpleNamespace(approve_all=lambda *_a, **_k: True)  # type: ignore[attr-defined]
        fake_mod.SessionHooks = lambda **_k: None  # type: ignore[attr-defined]
        fake_mod.Tool = FakeTool  # type: ignore[attr-defined]

        with mock.patch.dict(sys.modules, {"copilot": fake_mod}):
            asyncio.run(sketch_pilot._copilot_sdk_loop_async(hub, 300, "claude-haiku-4.5", stop_event, always_poll=True))

        self.assertEqual(len(created_clients), 2)
        self.assertTrue(created_clients[0].stopped)
        self.assertTrue(created_clients[1].stopped)
        final_state = hub.get_state()
        self.assertEqual(final_state["spot"], 25600.0)
        self.assertEqual(final_state["vix"], 16.1)


if __name__ == "__main__":
    unittest.main()
