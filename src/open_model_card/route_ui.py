"""Operator-only route jobs. No probe runs on page load or preview."""
from __future__ import annotations

import copy
import hashlib
import os
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from open_model_card.report import route_markdown, write_route_report

LOCK = threading.RLock()
JOB = {'state': 'idle', 'steps': [], 'report': None, 'error': ''}
PREVIEWS = {}
POLICY = Path(os.environ.get('OMC_ROUTER_POLICY', str(Path.home() / 'jev-router/policy.yaml')))
DECISIONS = Path(os.environ.get('OMC_ROUTER_DECISIONS', str(Path.home() / 'jev-router/logs/decisions.jsonl')))


def _settings(data):
    url = str(data.get('url', '')).rstrip('/')
    parsed = urlsplit(url)
    if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
            or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path != '/v1'):
        raise ValueError('Use a local HTTP endpoint ending in /v1, without credentials in the URL.')
    family = data.get('family', 'jevrouter')
    if family not in ('jevrouter', 'llamacpp', 'omlx', 'ollama', 'lmstudio'):
        raise ValueError('Choose a supported engine.')
    mode = data.get('mode', 'monitor')
    if mode not in ('monitor', 'fallback'):
        raise ValueError('Choose monitor or fallback.')
    model = str(data.get('model', 'auto')).strip()[:200]
    prompt = str(data.get('prompt') or 'Reply with exactly ROUTEOK.')
    if not model or len(prompt) > 500:
        raise ValueError('Select a model and use a non-private prompt of at most 500 characters.')
    return dict(url=url, family=family, mode=mode, model=model, prompt=prompt)


def preview(data):
    settings = _settings(data)
    from open_model_card.routing import intended_route
    if settings['family'] == 'jevrouter':
        tiers = intended_route(POLICY)
        digest = hashlib.sha256(POLICY.read_bytes()).hexdigest()
    else:
        tiers = {'direct': [{'provider': settings['family'], 'model': settings['model']}]}
        digest = None
    # A fallback run observes one probe per intended leg, so the honest count
    # sums the legs across every tier rather than counting tiers.
    count = sum(len(legs) for legs in tiers.values()) if settings['mode'] == 'fallback' else 1
    if not 1 <= count <= 24:
        raise ValueError('Route must contain 1 to 24 probes. No request was sent.')
    token = uuid.uuid4().hex
    with LOCK:
        for key, value in list(PREVIEWS.items()):
            if value['expires'] < time.monotonic():
                del PREVIEWS[key]
        if len(PREVIEWS) >= 20:
            PREVIEWS.pop(next(iter(PREVIEWS)))
        PREVIEWS[token] = dict(settings=settings, tiers=tiers, digest=digest, expires=time.monotonic() + 300)
    return {'preview_id': token, 'tiers': tiers, 'probes': count,
            'notice': 'No completion sent. Each probe can incur provider charges. Live step-down: NOT TESTABLE by safe means. Shared uncorrelated logs cannot verify a route.'}


def start(data, out_dir):
    if data.get('consent') is not True:
        raise ValueError('Confirm that other work is paused and that these probes may incur charges.')
    with LOCK:
        saved = PREVIEWS.get(data.get('preview_id'))
        if not saved or saved['expires'] < time.monotonic():
            raise ValueError('Show the intended route again before running.')
        if JOB['state'] == 'running':
            raise ValueError('A route job is already running.')
        if saved['digest'] and hashlib.sha256(POLICY.read_bytes()).hexdigest() != saved['digest']:
            raise ValueError('The policy changed. Show the intended route again.')
        PREVIEWS.pop(data['preview_id'])
        JOB.update(state='running', steps=[], report=None, error='', paths=[])
        threading.Thread(target=_worker, args=(saved, str(data.get('api_key', '')), Path(out_dir)), daemon=True).start()
    return {'started': True}


def _worker(saved, api_key, out_dir):
    from open_model_card.routing import STEP_DOWN_NOT_TESTABLE, observe, run_route_test
    def step(item):
        # Keep the raw event dictionary; the UI renders its plain `message`.
        with LOCK:
            if len(JOB['steps']) < 500:
                JOB['steps'].append(item)
    settings = saved['settings']
    family = str(settings['family'])
    url = str(settings['url'])
    try:
        if settings['mode'] == 'fallback':
            report = run_route_test(url, saved['tiers'], api_key=api_key, family=family,
                                    decision_log=str(DECISIONS), on_step=step, timeout=30)
        else:
            result = observe(url, str(settings['model']), prompt=str(settings['prompt']),
                             api_key=api_key, family=family, decision_log=str(DECISIONS),
                             on_step=step, timeout=30)
            tier = result.get('tier')
            report = {'summary': ('Observed request: ' + str(result.get('verdict', 'NOT VERIFIED'))
                                  + (f' on the "{tier}" tier.' if tier else '.')),
                      'results': [result], 'step_down': STEP_DOWN_NOT_TESTABLE}
        report['intended_route'] = saved['tiers']
        report['policy_sha256'] = saved['digest']
        paths = write_route_report(report, out_dir)
        with LOCK:
            JOB.update(state='done', report=report, markdown=route_markdown(report), paths=[str(p) for p in paths])
    except Exception:
        # Never reflect provider bodies, credential strings or private log data.
        with LOCK:
            JOB.update(state='error', error='Route run stopped. No verified result. Check endpoint availability and model residency; no services were changed.')


def status():
    with LOCK:
        return copy.deepcopy(JOB)
