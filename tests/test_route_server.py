"""Panel-level route endpoints: validation, consent, origin, and a fake router."""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from open_model_card import route_ui
from open_model_card.ui import Handler

POLICY = """tiers:
  standard:
    chain:
      - provider: local
        model: qwen-test
      - provider: gemini
        model: flash-lite
"""


def _call(port, path, body=None, method="GET", headers=None):
    url = f"http://127.0.0.1:{port}{path}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


class RouteServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.policy = Path(self.tmp.name) / "policy.yaml"
        self.policy.write_text(POLICY)
        self.env = patch.dict(os.environ, {"OMC_ROUTER_POLICY": str(self.policy)})
        self.env.start()
        self.addCleanup(self.env.stop)
        # route_ui reads these paths at import time; point them at the fixture.
        self.addCleanup(setattr, route_ui, "POLICY", route_ui.POLICY)
        route_ui.POLICY = self.policy
        route_ui.DECISIONS = Path(self.tmp.name) / "decisions.jsonl"
        self.addCleanup(self.tmp.cleanup)
        route_ui.PREVIEWS.clear()
        route_ui.JOB.update(state="idle", steps=[], report=None, error="")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        Handler.out_dir = Path(self.tmp.name) / "reports"
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def _preview(self, **over):
        body = {"mode": "fallback", "family": "jevrouter", "url": "http://127.0.0.1:4000/v1",
                "model": "auto", "prompt": "Reply with exactly ROUTEOK."}
        body.update(over)
        return _call(self.port, "/api/route/preview", body, "POST")

    def test_status_starts_idle(self):
        code, body = _call(self.port, "/api/route/status")
        self.assertEqual(code, 200)
        self.assertEqual(body["state"], "idle")

    def test_preview_lists_intended_route_from_policy(self):
        code, body = self._preview()
        self.assertEqual(code, 200)
        self.assertEqual(body["tiers"]["standard"][0]["model"], "qwen-test")
        # The honest count sums every leg: the "standard" tier has two legs.
        self.assertEqual(body["probes"], 2)
        self.assertIn("NOT TESTABLE", body["notice"])

    def test_preview_rejects_remote_and_credential_urls(self):
        for url in ("https://api.example.com/v1", "http://127.0.0.1:4000/v1?key=x", "http://user:pw@127.0.0.1:4000/v1"):
            with self.subTest(url=url):
                code, body = self._preview(url=url)
                self.assertEqual(code, 400)
                self.assertNotIn("pw", json.dumps(body))

    def test_start_requires_preview_and_consent(self):
        code, _ = _call(self.port, "/api/route/start", {"preview_id": "nope", "consent": True}, "POST")
        self.assertEqual(code, 400)
        code, body = self._preview()
        code, _ = _call(self.port, "/api/route/start", {"preview_id": body["preview_id"], "consent": False}, "POST")
        self.assertEqual(code, 400)

    def test_start_runs_fake_router_and_writes_route_card(self):
        code, plan = self._preview()
        self.assertEqual(code, 200)
        fake = {"summary": "Leg 1 was unavailable; the next intended leg answered.",
                "results": [{"verdict": "STEP-DOWN PASS", "expected": "local/qwen-test",
                             "actual": "gemini/flash-lite", "status": 200, "latency_s": 0.01,
                             "ttft_s": 0.005, "steps": ["local/qwen-test returned HTTP 503", "gemini/flash-lite answered"]}],
                "step_down": "NOT TESTABLE by safe means (synthetic fixture only)"}
        with patch("open_model_card.routing.run_route_test", return_value=fake) as run:
            code, started = _call(self.port, "/api/route/start",
                                  {"preview_id": plan["preview_id"], "consent": True}, "POST")
            self.assertEqual(code, 200)
            self.assertTrue(started["started"])
            state = route_ui.status()
            for _ in range(200):
                state = route_ui.status()
                if state["state"] in ("done", "error"):
                    break
                threading.Event().wait(0.02)
        self.assertEqual(state["state"], "done", state)
        self.assertEqual(run.call_count, 1)
        saved = list((Path(self.tmp.name) / "reports" / "routes").glob("*.json"))
        self.assertEqual(len(saved), 1)
        card = json.loads(saved[0].read_text())
        self.assertEqual(card["results"][0]["verdict"], "STEP-DOWN PASS")
        self.assertEqual(card["intended_route"]["standard"][1]["provider"], "gemini")

    def test_route_job_does_not_leak_provider_bodies_or_keys(self):
        code, plan = self._preview()
        def boom(*a, **k):
            raise RuntimeError("HTTP 500 from provider: secret-key-abc and private prompt text")
        with patch("open_model_card.routing.run_route_test", side_effect=boom):
            _call(self.port, "/api/route/start", {"preview_id": plan["preview_id"], "consent": True}, "POST")
            state = route_ui.status()
            for _ in range(200):
                state = route_ui.status()
                if state["state"] in ("done", "error"):
                    break
                threading.Event().wait(0.02)
        blob = json.dumps(state)
        self.assertEqual(state["state"], "error")
        self.assertNotIn("secret-key-abc", blob)
        self.assertNotIn("private prompt", blob)

    def test_cross_origin_and_foreign_host_rejected(self):
        code, _ = _call(self.port, "/api/route/preview", {"family": "jevrouter", "url": "http://127.0.0.1:4000/v1"},
                        "POST", headers={"Origin": "http://evil.example"})
        self.assertEqual(code, 400)
        code, _ = _call(self.port, "/api/route/preview", {"family": "jevrouter", "url": "http://127.0.0.1:4000/v1"},
                        "POST", headers={"Host": "evil.example"})
        self.assertEqual(code, 400)

    def test_preview_stale_after_policy_change(self):
        code, plan = self._preview()
        self.policy.write_text(POLICY.replace("flash-lite", "flash-pro"))
        code, body = _call(self.port, "/api/route/start", {"preview_id": plan["preview_id"], "consent": True}, "POST")
        self.assertEqual(code, 400)
        self.assertIn("rejected", body["error"])


if __name__ == "__main__":
    unittest.main()
