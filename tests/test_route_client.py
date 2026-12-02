"""Loopback-only route transport integration tests."""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from open_model_card import client, routing


class FakeRouter:
    def __init__(self, callback):
        self.requests = []
        outer = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self): self.handle_request()
            def do_POST(self): self.handle_request()
            def handle_request(self):
                data = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                outer.requests.append((self.path, dict(self.headers), json.loads(data) if data else None))
                try:
                    callback(self)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
    def __enter__(self):
        self.thread.start()
        self.url = 'http://127.0.0.1:%d/v1' % self.server.server_port
        return self
    def __exit__(self, *args):
        self.server.shutdown(); self.server.server_close(); self.thread.join()


def sse(h, events, headers=None):
    h.send_response(200)
    h.send_header('Content-Type', 'text/event-stream')
    for k, v in (headers or {}).items(): h.send_header(k, v)
    h.end_headers()
    for event in events:
        h.wfile.write(('data: ' + json.dumps(event) + '\n\n').encode())
        h.wfile.flush()
    h.wfile.write(b'data: [DONE]\n\n')


class RouteClientTests(unittest.TestCase):
    def test_stream_discards_content_and_times_first_content(self):
        with FakeRouter(lambda h: sse(h, [
            {'model': 'served', 'choices': [{'delta': {'role': 'assistant'}}]},
            {'model': 'served', 'choices': [{'delta': {'content': 'SECRET REPLY'}}]},
        ])) as server:
            result = client.route_stream(server.url, 'router', 'SECRET PROMPT', '', 2, 'req-1')
            self.assertEqual(result['model'], 'served')
            self.assertIsNotNone(result['ttft_s'])
            self.assertNotIn('SECRET', json.dumps(result))
            self.assertEqual(server.requests[0][1]['X-Request-Id'], 'req-1')
            self.assertTrue(server.requests[0][2]['stream'])


    def test_stream_error_event_and_oversize_are_bounded(self):
        with FakeRouter(lambda h: sse(h, [{'error': {'message': 'SECRET'}}])) as server:
            r = client.route_stream(server.url, 'router', 'p', '', 2, 'req')
        self.assertEqual(r['error'], 'stream_error')
        def oversize(h):
            h.send_response(200); h.send_header('Content-Type', 'text/event-stream'); h.end_headers()
            h.wfile.write(b'data: ' + b'x' * 70000 + b'\n\n')
        with FakeRouter(oversize) as server:
            r = client.route_stream(server.url, 'router', 'p', '', 2, 'req')
        self.assertEqual(r['error'], 'response_limit')
        self.assertNotIn('SECRET', json.dumps(r))

    def test_rejects_unbounded_timeout(self):
        for bad in (0, -1, 301):
            with self.assertRaises(ValueError): client.route_stream('http://127.0.0.1:1/v1', 'm', 'p', '', bad, 'r')

    def test_observe_engine_corroborates_models_endpoint(self):
        def respond(h):
            if h.path.endswith('/models'):
                body = json.dumps({'data': [{'id': 'served'}]}).encode()
                h.send_response(200); h.send_header('Content-Type', 'application/json'); h.end_headers(); h.wfile.write(body)
            else:
                sse(h, [{'model': 'served', 'choices': [{'delta': {'content': 'x'}}]}])
        with FakeRouter(respond) as server, patch.object(routing.guard, 'find_block', return_value=None):
            r = routing.observe(server.url, 'served', family='llamacpp', timeout=2)
        self.assertEqual(r['actual'], {'provider': 'llamacpp', 'model': 'served'})
        self.assertEqual(r['attribution']['sources']['models_endpoint'], ['served'])

    def test_malformed_event_is_stream_error(self):
        def bad(h):
            h.send_response(200); h.send_header('Content-Type', 'text/event-stream'); h.end_headers()
            h.wfile.write(b'data: {not json\n\n')
        with FakeRouter(bad) as server:
            r = client.route_stream(server.url, 'router', 'p', '', 2, 'req')
        self.assertEqual(r['error'], 'stream_error')


if __name__ == '__main__': unittest.main()
