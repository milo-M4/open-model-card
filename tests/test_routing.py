import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from test_route_client import FakeRouter, sse
from open_model_card import routing


class PolicyTests(unittest.TestCase):
    def test_subset_parses_chains_without_other_settings(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'policy.yaml'
            p.write_text('providers:\n  secret: do-not-return\ntiers:\n  simple:\n    provider: local\n    model: small\n    description: >\n      Some prose\n  expert:\n    provider: remote\n    model: big\n    chain:\n      - provider: remote\n        model: big\n      - provider: local # last\n        model: small\n')
            self.assertEqual(routing.intended_route(p), {'simple': [{'provider': 'local', 'model': 'small'}], 'expert': [{'provider': 'remote', 'model': 'big'}, {'provider': 'local', 'model': 'small'}]})

    def test_chain_only_tier_is_supported(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'policy.yaml'
            p.write_text('tiers:\n  standard:\n    chain:\n      - provider: local\n        model: qwen-test\n      - provider: gemini\n        model: flash-lite\n')
            self.assertEqual(routing.intended_route(p)['standard'],
                             [{'provider': 'local', 'model': 'qwen-test'}, {'provider': 'gemini', 'model': 'flash-lite'}])

    def test_unsupported_flow_mapping_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'policy.yaml'
            p.write_text('tiers:\n  simple: {provider: local, model: small}\n')
            with self.assertRaises(ValueError): routing.intended_route(p)

    def test_unsupported_anchor_and_nested_chain_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'policy.yaml'
            for bad in ('tiers:\n  s: &a\n    model: m\n', 'tiers:\n  s:\n    chain:\n      - provider: a\n        model: m\n          nested: x\n'):
                p.write_text(bad)
                with self.subTest(bad=bad), self.assertRaises(ValueError): routing.intended_route(p)


class ObservationTests(unittest.TestCase):
    def test_correlated_steps_fallback_mismatch_and_privacy(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / 'events.jsonl'
            def respond(h):
                rid = h.headers['X-Request-Id']
                with log.open('a') as f:
                    f.write(json.dumps({'request_id': 'unrelated', 'outcome': {'final_model': 'SECRET'}}) + '\n')
                    f.write(json.dumps({'request_id': rid, 'chain_retry': {'provider': 'a', 'model': 'one', 'status': 503, 'error': 'SECRET'}}) + '\n')
                    f.write(json.dumps({'request_id': rid, 'chain_ok': {'provider': 'b', 'model': 'two', 'leg': 2}}) + '\n')
                    f.write(json.dumps({'request_id': rid, 'outcome': {'final_provider': 'b', 'final_model': 'two', 'tier': 'simple', 'prompt': 'SECRET'}}) + '\n')
                sse(h, [{'model': 'two', 'choices': [{'delta': {'content': 'SECRET'}}]}])
            with FakeRouter(respond) as server, patch.object(routing.guard, 'find_block', return_value=None) as check:
                steps = []
                r = routing.observe(server.url, 'jev-router', api_key='SECRET', expected={'provider': 'a', 'model': 'one'}, decision_log=str(log), on_step=steps.append)
                self.assertEqual(r['verdict'], 'FAIL')
                self.assertEqual(r['actual'], {'provider': 'b', 'model': 'two'})
                self.assertEqual([s['event'] for s in r['steps']], ['chain_retry', 'chain_ok', 'outcome'])
                self.assertEqual(steps, r['events'])
                self.assertEqual(r['events'][0]['event'], 'submitted')
                self.assertTrue(all(isinstance(e.get('message'), str) and e['message'] for e in r['events']))
                self.assertNotIn('SECRET', json.dumps(r))
                check.assert_called_once_with(server.url, 'jev-router', 'SECRET')
                self.assertEqual(server.requests[0][1]['X-Jev-Force-Leg'], 'a/one')

    def test_guard_blocks_before_request(self):
        with patch.object(routing.guard, 'find_block', return_value='blocked'):
            with self.assertRaises(RuntimeError): routing.observe('http://127.0.0.1:1/v1', 'model')

    def _ok(self, h, model='one', extra=None):
        sse(h, [dict({'model': model, 'choices': [{'delta': {'content': 'SECRET'}}]}, **(extra or {}))])

    def test_live_logs_without_ids_and_headers_are_not_verified(self):
        with tempfile.TemporaryDirectory() as d, FakeRouter(lambda h: self._ok(h)) as server:
            log = Path(d) / 'events.jsonl'
            log.write_text(json.dumps({'outcome': {'final_model': 'one', 'final_provider': 'a'}}) + '\n')
            with patch.object(routing.guard, 'find_block', return_value=None):
                r = routing.observe(server.url, 'jev-router', decision_log=str(log), timeout=2)
            self.assertEqual(r['verdict'], 'NOT VERIFIED')
            self.assertIsNone(r['actual'])
            self.assertEqual(r['steps'], [])
            self.assertNotIn('SECRET', json.dumps(r))

    def test_chain_ok_and_outcome_disagree_is_not_verified(self):
        with FakeRouter(lambda h: self._ok(h)) as server:
            with patch.object(routing.guard, 'find_block', return_value=None):
                log = Path(tempfile.mkdtemp()) / 'events.jsonl'
                orig = routing._events
                def fake(path, before, rid):
                    return [{'event': 'chain_ok', 'source': 'decision_log', 'request_id': rid, 'provider': 'a', 'model': 'one'},
                            {'event': 'outcome', 'source': 'decision_log', 'request_id': rid, 'final_provider': 'b', 'final_model': 'two'}], None
                with patch.object(routing, '_events', fake):
                    r = routing.observe(server.url, 'jev-router', decision_log=str(log), timeout=2)
            self.assertEqual(r['verdict'], 'NOT VERIFIED')
            self.assertEqual(r['disagreement'], ['correlated_log sources disagree'])

    def test_rotated_log_is_not_attributed(self):
        with tempfile.TemporaryDirectory() as d, FakeRouter(lambda h: self._ok(h)) as server:
            log = Path(d) / 'events.jsonl'
            log.write_text('A' * 40 + '\n')
            rid = {}
            orig = routing._snapshot
            def snap(path):
                s = orig(path)
                if not rid:
                    rid['before'] = s
                    log.write_text('')  # truncation = rotation
                return rid['before']
            with patch.object(routing.guard, 'find_block', return_value=None), patch.object(routing, '_snapshot', snap):
                r = routing.observe(server.url, 'jev-router', decision_log=str(log), timeout=2)
            self.assertEqual(r['verdict'], 'NOT VERIFIED')
            self.assertEqual(r['attribution']['log_issue'], 'log_rotated')

    def test_streaming_http_error_has_no_raw_detail(self):
        def fail(h):
            h.send_response(500); h.end_headers(); h.wfile.write(b'SECRET TRACEBACK')
        with FakeRouter(fail) as server, patch.object(routing.guard, 'find_block', return_value=None):
            r = routing.observe(server.url, 'jev-router', timeout=2)
        self.assertEqual(r['status'], 500)
        self.assertEqual(r['verdict'], 'NOT VERIFIED')
        self.assertNotIn('SECRET', json.dumps(r))

    def test_deadline_and_response_limit(self):
        def trickle(h):
            h.send_response(200); h.send_header('Content-Type', 'text/event-stream'); h.end_headers()
            for _ in range(30):
                h.wfile.write(b'data: {}\n'); h.wfile.flush(); time.sleep(0.1)
        with FakeRouter(trickle) as server, patch.object(routing.guard, 'find_block', return_value=None):
            r = routing.observe(server.url, 'jev-router', timeout=0.5)
        self.assertLess(r['latency_s'], 1.5)
        self.assertIn(r['error'], ('deadline_exceeded', 'incomplete_stream'))

    def test_forced_leg_only_for_expected_jevrouter(self):
        with FakeRouter(lambda h: self._ok(h)) as server, patch.object(routing.guard, 'find_block', return_value=None), patch.object(routing, '_events', return_value=([], None)):
            routing.observe(server.url, 'jev-router', expected={'provider': 'a', 'model': 'one'}, timeout=2)
            routing.observe(server.url, 'llamacpp', family='llamacpp', expected={'provider': 'a', 'model': 'one'}, timeout=2)
            routing.observe(server.url, 'jev-router', timeout=2)
        self.assertEqual(server.requests[0][1].get('X-Jev-Force-Leg'), 'a/one')
        self.assertNotIn('X-Jev-Force-Leg', server.requests[1][1])
        self.assertNotIn('X-Jev-Force-Leg', server.requests[2][1])

    def test_route_test_observes_each_leg_and_stepdown_not_testable(self):
        with FakeRouter(lambda h: self._ok(h, 'simple-model')) as server, patch.object(routing.guard, 'find_block', return_value=None), patch.object(routing, '_events', return_value=([], None)):
            got = []
            report = routing.run_route_test(server.url, {'simple': [{'provider': 'local', 'model': 'simple-model'}],
                                                         'expert': [{'provider': 'remote', 'model': 'expert-model'}]},
                                            on_step=got.append, timeout=2)
        self.assertEqual([r['intended_tier'] for r in report['results']], ['simple', 'expert'])
        self.assertEqual(report['results'][0]['verdict'], 'NOT VERIFIED')
        self.assertEqual(report['results'][0]['expected'], {'provider': 'local', 'model': 'simple-model'})
        self.assertIn('NOT TESTABLE', report['step_down'])
        self.assertEqual(report['summary']['total'], 2)
        self.assertEqual(report['summary']['probes'], 2)
        self.assertEqual(len(server.requests), 2)
        self.assertTrue(all(v['verdict'] == 'NOT VERIFIED' for v in report['results']))

    def test_route_test_probes_every_leg_in_turn(self):
        with FakeRouter(lambda h: self._ok(h)) as server, patch.object(routing.guard, 'find_block', return_value=None), patch.object(routing, '_events', return_value=([], None)):
            tiers = {'standard': [{'provider': 'a', 'model': 'one'},
                                  {'provider': 'b', 'model': 'two'},
                                  {'provider': 'c', 'model': 'three'}]}
            report = routing.run_route_test(server.url, tiers, timeout=2)
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(report['summary']['probes'], 3)
        self.assertEqual(report['summary']['total'], 1)
        row = report['results'][0]
        self.assertEqual(row['intended_tier'], 'standard')
        self.assertEqual([p['expected'] for p in row['probes']],
                         [{'provider': 'a', 'model': 'one'}, {'provider': 'b', 'model': 'two'},
                          {'provider': 'c', 'model': 'three'}])
        self.assertEqual([r[1]['X-Jev-Force-Leg'] for r in server.requests],
                         ['a/one', 'b/two', 'c/three'])

    def test_run_route_test_keeps_observed_tier_distinct_from_intended(self):
        with FakeRouter(lambda h: self._ok(h)) as server, patch.object(routing.guard, 'find_block', return_value=None):
            rid = {}
            def fake(path, before, req):
                return ([{'event': 'outcome', 'source': 'decision_log', 'request_id': req,
                          'final_provider': 'a', 'final_model': 'one', 'tier': 'expert'}], None)
            with patch.object(routing, '_events', fake):
                report = routing.run_route_test(server.url, {'standard': [{'provider': 'a', 'model': 'one'}]}, timeout=2)
        row = report['results'][0]
        self.assertEqual(row['intended_tier'], 'standard')
        self.assertEqual(row['tier'], 'expert')

    def test_pass_requires_response_model_and_log_agreement(self):
        def no_model(h, rid):
            log.write_text(json.dumps({'request_id': rid, 'outcome': {'final_provider': 'a', 'final_model': 'one'}}) + '\n')
            sse(h, [{'choices': [{'delta': {'content': 'x'}}]}])
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / 'events.jsonl'
            with FakeRouter(lambda h: no_model(h, h.headers['X-Request-Id'])) as server, patch.object(routing.guard, 'find_block', return_value=None):
                r = routing.observe(server.url, 'jev-router', decision_log=str(log), timeout=2)
        self.assertEqual(r['verdict'], 'NOT VERIFIED')
        self.assertIn('response_model missing', r['disagreement'])

    def test_route_test_guards_every_probe_and_accepts_string_expected(self):
        with FakeRouter(lambda h: self._ok(h)) as server, patch.object(routing.guard, 'find_block', return_value=None) as check, patch.object(routing, '_events', return_value=([], None)):
            routing.run_route_test(server.url, {'one': [{'provider': 'a', 'model': 'one'}], 'two': [{'provider': 'a', 'model': 'one'}]}, timeout=2)
            self.assertEqual(check.call_count, 2)
            r = routing.observe(server.url, 'jev-router', expected='a/one', timeout=2)
        self.assertEqual(r['expected'], {'provider': 'a', 'model': 'one'})
        self.assertIn('X-Jev-Force-Leg', server.requests[-1][1])


class EngineTests(unittest.TestCase):
    def test_health_models_residency_read_only(self):
        from open_model_card.engines import jevrouter
        def respond(h):
            body = {'/health': {'ok': True, 'tiers': ['simple']},
                    '/v1/models': {'data': [{'id': 'jev-router'}, {'id': 'local-model'}]},
                    '/residency': {'residents': [{'model': 'local-model', 'runtime': 'omlx'}]}}.get(h.path)
            if body is None:
                self.fail('unexpected %s' % h.path)
            raw = json.dumps(body).encode()
            h.send_response(200); h.send_header('Content-Type', 'application/json'); h.end_headers(); h.wfile.write(raw)
        with FakeRouter(respond) as server:
            a = jevrouter.JevRouterAdapter()
            p = a.probe(server.url, '', 2)
            self.assertTrue(p.reachable)
            self.assertEqual([m.id for m in a.list_models(server.url, '', 2)], ['jev-router', 'local-model'])
            self.assertTrue(a.is_loaded(server.url, 'local-model', '', 2))
            u = a.unload(server.url, 'local-model', '', 2)
            self.assertFalse(u.attempted)
        self.assertEqual([p for p, _, _ in server.requests], ['/health', '/v1/models', '/residency'])

    def test_registered(self):
        from open_model_card.engines import REGISTRY
        self.assertEqual(REGISTRY['jevrouter'].family, 'jevrouter')


class VerdictTests(unittest.TestCase):
    """_chain_verdict must require a completed answer and justified step-downs."""
    LEGS = [{'provider': 'a', 'model': 'one'}, {'provider': 'b', 'model': 'two'},
            {'provider': 'c', 'model': 'three'}]

    def _result(self, **kw):
        base = {'disagreement': [], 'actual': None, 'status': 200, 'error': None,
                'completed': True, 'steps': []}
        base.update(kw)
        return base

    def test_incomplete_stream_never_passes(self):
        r = self._result(actual={'provider': 'a', 'model': 'one'}, error='incomplete_stream', completed=False)
        verdict, reason = routing._chain_verdict(r, [self.LEGS[0]], 'jevrouter')
        self.assertEqual(verdict, 'FAIL')
        self.assertIn('complete', reason)

    def test_http_failure_fails(self):
        r = self._result(actual=None, status=500, error='http_error', completed=False)
        self.assertEqual(routing._chain_verdict(r, self.LEGS, 'jevrouter')[0], 'FAIL')

    def test_timeout_fails(self):
        r = self._result(actual=None, status=None, error='deadline_exceeded', completed=False)
        self.assertEqual(routing._chain_verdict(r, self.LEGS, 'jevrouter')[0], 'FAIL')

    def test_missing_completion_evidence_is_not_pass(self):
        r = self._result(actual={'provider': 'a', 'model': 'one'})
        r.pop('completed')
        verdict, _reason = routing._chain_verdict(r, [self.LEGS[0]], 'jevrouter')
        self.assertEqual(verdict, 'FAIL')

    def test_step_down_requires_recorded_failures_for_every_intermediate_leg(self):
        r = self._result(actual={'provider': 'c', 'model': 'three'},
                         steps=[{'event': 'chain_retry', 'provider': 'a', 'model': 'one'}])
        verdict, reason = routing._chain_verdict(r, self.LEGS, 'jevrouter')
        self.assertEqual(verdict, 'FAIL')
        self.assertIn('intermediate', reason)

    def test_step_down_pass_when_all_intermediate_legs_recorded(self):
        r = self._result(actual={'provider': 'c', 'model': 'three'},
                         steps=[{'event': 'chain_retry', 'provider': 'a', 'model': 'one'},
                                {'event': 'chain_skip', 'provider': 'b', 'model': 'two'}])
        self.assertEqual(routing._chain_verdict(r, self.LEGS, 'jevrouter')[0], 'STEP-DOWN PASS')

    def test_direct_engine_pass_requires_completion(self):
        r = self._result(actual={'provider': 'llamacpp', 'model': 'one'}, completed=False)
        self.assertEqual(routing._chain_verdict(r, [self.LEGS[0]], 'llamacpp')[0], 'FAIL')


class LiveFeedTests(unittest.TestCase):
    def test_observe_feed_is_incremental_and_plain_language(self):
        def slow(h):
            h.send_response(200); h.send_header('Content-Type', 'text/event-stream'); h.end_headers()
            h.wfile.write(b'data: ' + json.dumps({'model': 'one', 'choices': [{'delta': {'content': 'x'}}]}).encode() + b'\n\n')
            h.wfile.flush()
            time.sleep(0.3)
            h.wfile.write(b'data: [DONE]\n\n'); h.wfile.flush()
        with FakeRouter(slow) as server, patch.object(routing.guard, 'find_block', return_value=None):
            stamps = []
            routing.observe(server.url, 'jev-router', on_step=lambda ev: stamps.append((time.monotonic(), ev)), timeout=3)
        times = [t for t, _ in stamps]
        self.assertGreater(times[-1] - times[0], 0.2)
        events = [e['event'] for _, e in stamps]
        self.assertEqual(events[0], 'submitted')
        self.assertIn('waiting', events)
        self.assertIn('completed', events)
        self.assertTrue(all(isinstance(e.get('message'), str) and e['message'] for _, e in stamps))

    def test_error_line_is_plain_language(self):
        def fail(h):
            h.send_response(503); h.end_headers(); h.wfile.write(b'SECRET')
        with FakeRouter(fail) as server, patch.object(routing.guard, 'find_block', return_value=None):
            events = []
            r = routing.observe(server.url, 'jev-router', on_step=events.append, timeout=2)
        self.assertEqual(r['verdict'], 'NOT VERIFIED')
        last = events[-1]
        self.assertEqual(last['event'], 'error')
        self.assertIn('did not complete', last['message'])
        self.assertNotIn('SECRET', json.dumps(r))

    def test_uncorrelated_live_router_never_invents_a_tier(self):
        with FakeRouter(lambda h: sse(h, [{'model': 'one', 'choices': [{'delta': {'content': 'x'}}]}])) as server, patch.object(routing.guard, 'find_block', return_value=None):
            events = []
            r = routing.observe(server.url, 'jev-router', on_step=events.append, timeout=2)
        self.assertTrue(all('tier' not in e for e in events))
        self.assertIn('cannot be shown', r['feed_note'])

    def test_events_parse_timed_out_and_safe_reason_without_private_text(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / 'events.jsonl'
            def respond(h):
                rid = h.headers['X-Request-Id']
                with log.open('a') as f:
                    f.write(json.dumps({'request_id': rid, 'chain_retry': {
                        'provider': 'a', 'model': 'one', 'status': 503, 'timed_out': True,
                        'reason': 'unavailable', 'error': 'SECRET traceback', 'note': 'user a@b.c'}}) + '\n')
                sse(h, [{'model': 'one', 'choices': [{'delta': {'content': 'x'}}]}])
            with FakeRouter(respond) as server, patch.object(routing.guard, 'find_block', return_value=None):
                r = routing.observe(server.url, 'jev-router', decision_log=str(log), timeout=2)
        step = r['steps'][0]
        self.assertTrue(step['timed_out'])
        self.assertEqual(step['reason'], 'unavailable')
        self.assertNotIn('error', step)
        self.assertNotIn('SECRET', json.dumps(r))
        retry = [e for e in r['events'] if e['event'] == 'chain_retry'][0]
        self.assertIn('timed out', retry['message'])
        self.assertIn('unavailable', retry['message'])

    def test_unsafe_reason_text_is_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / 'events.jsonl'
            def respond(h):
                rid = h.headers['X-Request-Id']
                with log.open('a') as f:
                    f.write(json.dumps({'request_id': rid, 'chain_skip': {
                        'provider': 'a', 'model': 'one', 'reason': 'User email SECRET@example.com'}}) + '\n')
                sse(h, [{'model': 'one', 'choices': [{'delta': {'content': 'x'}}]}])
            with FakeRouter(respond) as server, patch.object(routing.guard, 'find_block', return_value=None):
                r = routing.observe(server.url, 'jev-router', decision_log=str(log), timeout=2)
        self.assertNotIn('reason', r['steps'][0])
        self.assertNotIn('SECRET', json.dumps(r))


if __name__ == '__main__': unittest.main()
