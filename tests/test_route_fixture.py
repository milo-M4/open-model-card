"""End-to-end route observation against a local fake router. No live provider calls.

The fake router answers on 127.0.0.1 only, writes a request-correlated decision log
(the live router does not have one yet), and can step down on its first leg so the
chain logic is exercised without touching any real service.
"""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from open_model_card import routing

CHAIN = [{"provider": "local", "model": "leg-one"},
         {"provider": "gemini-api", "model": "leg-two"}]


class _FakeRouter(BaseHTTPRequestHandler):
    mode = "ok"
    chain = CHAIN
    decisions = None
    seen = []

    def log_message(self, *a):
        pass

    def _log(self, rid, kind, detail):
        if self.decisions is None:
            return
        with self.decisions.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"request_id": rid, kind: detail}) + "\n")

    def _sse(self, model):
        body = "".join([
            f'data: {json.dumps({"model": model, "choices": [{"delta": {"content": "OK"}}]})}\n\n',
            "data: [DONE]\n\n",
        ]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            payload = json.dumps({"data": [{"id": leg["model"]} for leg in self.chain]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        json.loads(self.rfile.read(length) or b"{}")
        rid = self.headers.get("X-Request-Id", "")
        forced = self.headers.get("X-Jev-Force-Leg", "")
        self.seen.append(forced)
        first, second = self.chain[0], self.chain[1]
        if self.mode == "stepdown" and forced == f'{first["provider"]}/{first["model"]}':
            self._log(rid, "chain_retry", {"provider": first["provider"], "model": first["model"], "status": 503})
            self._log(rid, "outcome", {"final_provider": second["provider"], "final_model": second["model"],
                                       "final_tier": "standard", "status": 200, "latency_ms": 4})
            self._sse(second["model"])
        elif self.mode == "rogue":
            self._log(rid, "outcome", {"final_provider": "unknown-api", "final_model": "rogue-model",
                                       "final_tier": "standard", "status": 200, "latency_ms": 4})
            self._sse("rogue-model")
        elif self.mode == "ambiguous":
            for leg in (first, second):
                self._log(rid, "outcome", {"final_provider": leg["provider"], "final_model": leg["model"],
                                           "final_tier": "standard", "status": 200, "latency_ms": 4})
            self._sse(second["model"])
        elif self.mode == "silent":
            # A 200 with no correlated log entry: attribution is unverifiable.
            self._sse(first["model"])
        else:
            self._log(rid, "chain_ok", {"provider": first["provider"], "model": first["model"], "leg": 1})
            self._log(rid, "outcome", {"final_provider": first["provider"], "final_model": first["model"],
                                       "final_tier": "standard", "status": 200, "latency_ms": 4})
            self._sse(first["model"])


class FakeRouterFixture(unittest.TestCase):
    mode = "ok"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        decisions = Path(self.tmp.name) / "decisions.jsonl"
        handler = type("H", (_FakeRouter,), {"mode": self.mode, "decisions": decisions, "seen": []})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.handler = handler
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.decisions = decisions
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        guard = patch.object(routing.guard, "find_block", return_value=None)
        guard.start()
        self.addCleanup(guard.stop)

    def _run(self, tiers):
        return routing.run_route_test(self.url, tiers, family="jevrouter",
                                      decision_log=str(self.decisions), timeout=5)


class StepDownTests(FakeRouterFixture):
    mode = "stepdown"

    def test_first_leg_failure_is_reported_as_step_down_pass(self):
        report = self._run({"standard": CHAIN})
        row = report["results"][0]
        self.assertEqual(row["verdict"], "STEP-DOWN PASS")
        self.assertEqual(row["actual"], {"provider": "gemini-api", "model": "leg-two"})
        self.assertEqual(row["expected"], {"provider": "local", "model": "leg-one"})
        self.assertTrue(row["attribution"]["verified"])
        kinds = [step["event"] for step in row["steps"]]
        self.assertIn("chain_retry", kinds)
        self.assertIn("outcome", kinds)
        self.assertEqual(row["status"], 200)
        self.assertIsNotNone(row["ttft_s"])
        self.assertEqual(report["summary"]["counts"], {"STEP-DOWN PASS": 1})

    def test_forced_leg_header_names_the_expected_leg(self):
        self._run({"standard": CHAIN})
        self.assertEqual(self.handler.seen, ["local/leg-one", "gemini-api/leg-two"])

    def test_step_down_report_says_it_is_not_a_live_failure_test(self):
        report = self._run({"standard": CHAIN})
        self.assertIn("NOT TESTABLE by safe means", report["step_down"])


class UnintendedLegTests(FakeRouterFixture):
    mode = "rogue"

    def test_unintended_leg_is_a_fail_not_a_pass(self):
        row = self._run({"standard": CHAIN})["results"][0]
        self.assertEqual(row["verdict"], "FAIL")
        self.assertEqual(row["actual"], {"provider": "unknown-api", "model": "rogue-model"})


class SilentLogTests(FakeRouterFixture):
    mode = "silent"

    def test_answered_but_uncorrelated_is_not_verified(self):
        row = self._run({"standard": CHAIN})["results"][0]
        self.assertEqual(row["status"], 200)
        self.assertIsNone(row["actual"])
        self.assertEqual(row["verdict"], "NOT VERIFIED")
        self.assertFalse(row["attribution"]["verified"])


class AmbiguousLogTests(FakeRouterFixture):
    mode = "ambiguous"

    def test_two_outcomes_for_one_request_are_not_verified(self):
        row = self._run({"standard": CHAIN})["results"][0]
        self.assertEqual(row["verdict"], "NOT VERIFIED")
        self.assertFalse(row["attribution"]["verified"])
        self.assertTrue(row["disagreement"])


class DirectEngineTests(FakeRouterFixture):
    mode = "ok"

    def test_direct_engine_reports_pass_without_a_router_line(self):
        report = routing.run_route_test(self.url, {"direct": [CHAIN[0]]}, family="llamacpp", timeout=5)
        row = report["results"][0]
        self.assertEqual(row["verdict"], "PASS")
        self.assertEqual(row["actual"], {"provider": "llamacpp", "model": "leg-one"})
        self.assertIn("models_endpoint", row["attribution"]["sources"])
        self.assertEqual(row["intended_tier"], "direct")


if __name__ == "__main__":
    unittest.main()
