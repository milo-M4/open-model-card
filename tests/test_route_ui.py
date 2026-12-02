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
