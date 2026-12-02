import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from open_model_card import ui


class RouteUITests(unittest.TestCase):
    def test_panel_requires_route_preview_and_consent(self):
        self.assertIn('id="routePanel"', ui.PAGE)
        self.assertIn('id="routeConsent"', ui.PAGE)
        self.assertIn('/api/route/preview', ui.PAGE)
        self.assertIn('/api/route/start', ui.PAGE)

    def test_report_files_are_separate_from_model_cards(self):
        from open_model_card.report import write_route_report
        with tempfile.TemporaryDirectory() as tmp:
            result = {'summary': 'Route not verified.', 'results': [{'verdict': 'NOT VERIFIED', 'expected': {'model': 'test'}, 'actual': None}], 'step_down': 'NOT TESTABLE by safe means'}
            paths = write_route_report(result, Path(tmp))
            self.assertEqual(len(paths), 2)
            self.assertEqual({Path(p).suffix for p in paths}, {'.json', '.md'})
            self.assertTrue(all(Path(p).parent == Path(tmp) / 'routes' for p in paths))
            self.assertIn('NOT VERIFIED', Path(paths[1]).read_text())

    def test_nonlocal_endpoint_rejected(self):
        from open_model_card.route_ui import preview
        with self.assertRaises(ValueError):
            preview({'url': 'https://example.com/v1', 'family': 'jevrouter'})

    def test_run_needs_current_preview_and_consent(self):
        from open_model_card.route_ui import start
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                start({'preview_id': 'missing', 'consent': True}, Path(tmp))
            with self.assertRaises(ValueError):
                start({'preview_id': 'missing'}, Path(tmp))

    def test_preview_counts_every_leg_not_every_tier(self):
        """The honest probe count for a fallback run is the sum of the legs
        across every tier, because the router runs each leg as its own probe.
        Monitor mode still sends a single request."""
        from open_model_card import route_ui
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / 'policy.yaml'
            policy.write_text(
                'tiers:\n'
                '  standard:\n'
                '    chain:\n'
                '      - provider: local\n'
                '        model: qwen-test\n'
                '      - provider: gemini\n'
                '        model: flash-lite\n'
                '  expert:\n'
                '    provider: remote\n'
                '    model: big\n'
            )
            body = {'mode': 'fallback', 'family': 'jevrouter',
                    'url': 'http://127.0.0.1:4000/v1', 'model': 'auto'}
            with patch.object(route_ui, 'POLICY', policy):
                fallback = route_ui.preview(dict(body))
                monitor = route_ui.preview(dict(body, mode='monitor'))
        self.assertEqual(fallback['probes'], 3)
        self.assertEqual(monitor['probes'], 1)

    def test_route_feed_renders_plain_message_not_json(self):
        """The live step feed must show the human message the router sent,
        never a stringified event dictionary."""
        feed_lines = [ln for ln in ui.PAGE.splitlines()
                      if 'routeFeed\").textContent' in ln]
        self.assertEqual(len(feed_lines), 1)
        line = feed_lines[0]
        self.assertIn('.message', line)
        self.assertNotIn('JSON.stringify', line)

    def test_route_markdown_separates_intended_from_observed_tier(self):
        """A leg can be intended for one tier yet be observed on another, so
        the report must show both rather than one ambiguous Tier column."""
        from open_model_card.report import route_markdown
        report = {
            'summary': 'one leg probed',
            'step_down': 'NOT TESTABLE by safe means',
            'results': [{
                'intended_tier': 'standard',
                'leg_index': 2,
                'tier': 'chevron-low',
                'expected': {'provider': 'local', 'model': 'qwen-test'},
                'actual': {'provider': 'gemini', 'model': 'flash-lite'},
                'verdict': 'STEP-DOWN PASS',
                'status': 200,
                'latency_s': 0.1,
                'ttft_s': 0.05,
                'steps': [{'event': 'completed', 'message': 'the next intended leg answered',
                           'source': 'decision_log'}],
            }],
        }
        md = route_markdown(report)
        self.assertIn('intended', md.lower())
        self.assertIn('observed', md.lower())
        self.assertIn('standard', md)
        self.assertIn('chevron-low', md)

    def test_route_markdown_lists_every_probe(self):
        from open_model_card.report import route_markdown
        report = {
            'summary': 'one tier',
            'results': [{
                'intended_tier': 'standard',
                'probes': [
                    {'expected': {'provider': 'a', 'model': 'one'}, 'actual': {'provider': 'b', 'model': 'two'},
                     'verdict': 'FAIL', 'status': 200, 'completed': False},
                    {'expected': {'provider': 'b', 'model': 'two'}, 'actual': {'provider': 'b', 'model': 'two'},
                     'verdict': 'PASS', 'status': 200, 'completed': True},
                ],
            }],
        }
        md = route_markdown(report)
        self.assertIn('Leg 1 probe', md)
        self.assertIn('Leg 2 probe', md)
