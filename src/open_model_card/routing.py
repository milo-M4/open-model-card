"""Read-only policy intent and request-correlated route observations (stdlib only)."""
from __future__ import annotations
import json
import os
import re
import time
import uuid
from pathlib import Path
from open_model_card import client, guard

PROMPT = 'Reply with the word OK.'
_TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_./:@+ -]{0,255}\Z')


def _token(value):
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError('unsupported route identifier')
    return value


def _leg(value):
    if isinstance(value, str):
        provider, _, model = value.partition('/')
        value = {'provider': provider, 'model': model}
    if not isinstance(value, dict) or set(value) != {'provider', 'model'}:
        raise ValueError('route requires provider and model')
    return {k: _token(value[k]) for k in ('provider', 'model')}


def intended_route(policy_path) -> dict:
    """Parse only block-style tiers/chain YAML; reject unsupported route syntax.

    Other top-level policy settings are ignored, never returned. No YAML evaluation,
    interpolation, aliases, or general-purpose YAML parser is involved.
    """
    text = Path(policy_path).read_text(encoding='utf-8')
    if len(text) > 1048576:
        raise ValueError('policy too large')
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line == 'tiers:']
    if len(starts) != 1:
        raise ValueError('one block tiers mapping required')
    out, spec, chain, tier = {}, {}, None, None
    def finish():
        if tier is not None:
            if 'provider' in spec or 'model' in spec:
                primary = _leg(spec)
                legs = chain if chain is not None else [primary]
                if not legs or legs[0] != primary:
                    raise ValueError('chain primary disagrees')
            elif chain:
                legs = chain
            else:
                raise ValueError('tier needs provider/model or chain')
            out[tier] = [_leg(leg) for leg in legs]
    ignored_block = False
    for raw in lines[starts[0]+1:]:
        if not raw.strip() or raw.lstrip().startswith('#'):
            continue
        if not raw.startswith(' '):
            break
        if '\t' in raw:
            raise ValueError('tabs unsupported')
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip().split(' #', 1)[0].rstrip()
        if ignored_block and indent > 4:
            continue
        ignored_block = False
        if indent == 2:
            finish()
            if not re.fullmatch(r'[A-Za-z0-9_-]+:', line):
                raise ValueError('unsupported tier mapping')
            tier = line[:-1]
            if tier in out:
                raise ValueError('duplicate tier')
            spec, chain = {}, None
        elif indent == 4:
            if line == 'chain:':
                if chain is not None: raise ValueError('duplicate chain')
                chain = []
            elif line.startswith(('provider:', 'model:')):
                key, val = line.split(':', 1)
                if key in spec: raise ValueError('duplicate route field')
                spec[key] = _scalar(val)
            elif line.startswith('description:'):
                ignored_block = line.split(':', 1)[1].strip() in ('>', '|', '>-', '|-')
            elif re.fullmatch(r'context_length: [0-9]+', line):
                pass
            else:
                raise ValueError('unsupported tier field')
        elif indent == 6 and line.startswith('- provider:') and chain is not None:
            chain.append({'provider': _scalar(line.split(':', 1)[1])})
        elif indent == 8 and line.startswith('model:') and chain:
            if 'model' in chain[-1]: raise ValueError('duplicate model')
            chain[-1]['model'] = _scalar(line.split(':', 1)[1])
        else:
            raise ValueError('unsupported tier structure')
    finish()
    if not out: raise ValueError('empty tiers')
    return out


def _snapshot(path):
    try:
        st = Path(path).stat()
        return (st.st_dev, st.st_ino, st.st_size)
    except OSError:
        return None


def _events(path, before, request_id):
    """Offsets limit reads; only a request_id establishes attribution."""
    if not path: return [], None
    try:
        with Path(path).open('rb') as f:
            st = os.fstat(f.fileno())
            rotated = before is not None and ((st.st_dev, st.st_ino) != before[:2] or st.st_size < before[2])
            if before and not rotated: f.seek(before[2])
            raw = f.read(1048577)
            if len(raw) > 1048576: return [], 'log_limit'
        steps = []
        for line in raw.splitlines():
            try: event = json.loads(line)
            except (ValueError, UnicodeError): continue
            if not isinstance(event, dict) or event.get('request_id') != request_id: continue
            for kind in ('chain_retry', 'chain_skip', 'chain_stop', 'chain_ok', 'fallback', 'outcome'):
                detail = event.get(kind)
                if not isinstance(detail, dict): continue
                step = {'event': kind, 'source': 'decision_log', 'request_id': request_id}
                for key in ('provider', 'model', 'final_provider', 'final_model', 'tier', 'final_tier'):
                    try:
                        if key in detail: step[key] = _token(detail[key])
                    except ValueError: pass
                for key in ('status', 'leg'):
                    if type(detail.get(key)) is int: step[key] = detail[key]
                steps.append(step)
        return steps, 'log_rotated' if rotated else None
    except OSError:
        return [], 'log_unavailable'


def observe(base_url, model, prompt=PROMPT, api_key='', family='jevrouter',
            decision_log='', expected=None, on_step=None, timeout=30) -> dict:
    """Probe once, guarding before every completion; never mutate router policy."""
    if guard.find_block(base_url, model, api_key):
        raise RuntimeError('Route probe blocked by residency guard')
    expected = _leg(expected) if expected is not None else None
    request_id = str(uuid.uuid4())
    before = _snapshot(decision_log) if decision_log else None
    wire = client.route_stream(base_url, model, prompt, api_key, timeout, request_id,
                               ':'.join(expected.values()) if expected and family == 'jevrouter' else '')
    steps, log_issue = _events(decision_log, before, request_id)
    for step in steps:
        if on_step: on_step(dict(step))
    result = {'verdict': 'NOT VERIFIED', 'expected': expected, 'actual': None,
              'tier': None, 'status': wire['status'], 'latency_s': wire['latency_s'],
              'ttft_s': wire['ttft_s'], 'steps': steps, 'disagreement': [],
              'attribution': {'request_id': request_id, 'verified': False, 'sources': {}},
              'engine': family, 'error': wire['error']}
    sources = result['attribution']['sources']
    if log_issue: result['attribution']['log_issue'] = log_issue
    # Never include raw headers, content, errors, or unmatched events.
    models = []
    for value in wire['models']:
        try: models.append(_token(value))
        except ValueError: pass
    if models: sources['response_model'] = models
    header_model = wire['headers'].get('X-Model')
    header_provider = wire['headers'].get('X-Provider')
    for key, val in (('header_model', header_model), ('header_provider', header_provider)):
        try:
            if val: sources[key] = _token(val)
        except ValueError: pass
    finals = []
    for step in steps:
        if step['event'] in ('outcome', 'chain_ok'):
            p = step.get('final_provider', step.get('provider'))
            m = step.get('final_model', step.get('model'))
            if p and m:
                pair = {'provider': p, 'model': m}
                if pair not in finals: finals.append(pair)
            if step.get('tier'): result['tier'] = step['tier']
    if family == 'jevrouter':
        sources['correlated_log'] = finals
        if len(finals) == 1:
            result['actual'] = finals[0]
            result['attribution']['verified'] = True
        elif len(finals) > 1:
            result['disagreement'].append('correlated_log sources disagree')
        if not models:
            result['disagreement'].append('response_model missing')
    else:
        try:
            ids = client.list_models(base_url, api_key, min(timeout, 5))
            sources['models_endpoint'] = [_token(x) for x in ids]
            if len(models) == 1 and models[0] in ids:
                result['actual'] = {'provider': family, 'model': models[0]}
                result['attribution']['verified'] = True
            elif models:
                result['disagreement'].append('response_model and models_endpoint disagree')
        except (client.EndpointError, ValueError, OSError):
            result['attribution']['models_issue'] = 'unavailable'
    actual = result['actual']
    if len(models) > 1: result['disagreement'].append('response_model sources disagree')
    if actual:
        if models and any(m != actual['model'] for m in models):
            result['disagreement'].append('response_model and correlated_log disagree')
        if sources.get('header_model') and sources['header_model'] != actual['model']:
            result['disagreement'].append('header_model and actual disagree')
        if sources.get('header_provider') and sources['header_provider'] != actual['provider']:
            result['disagreement'].append('header_provider and actual disagree')
    if result['disagreement']:
        result['attribution']['verified'] = False
    elif actual and not wire['error'] and wire['status'] == 200:
        result['verdict'] = 'PASS' if expected is None or expected == actual else 'FAIL'
    return result


STEP_DOWN_NOT_TESTABLE = ('Step-down and failover after a live first-leg failure: NOT TESTABLE by safe means. '
                          'A synthetic fixture can validate observation parsing of a request-correlated log, but that is not a live hook test.')


def _chain_verdict(result, legs, family):
    """Spec verdicts: PASS, STEP-DOWN PASS, FAIL. Ambiguity is NOT VERIFIED.

    A 200 is not proof of the leg. When no source corroborates which leg answered,
    or two sources disagree, the verdict is NOT VERIFIED, never PASS or FAIL.
    """
    expected = legs[0] if family == 'jevrouter' else None
    actual = result['actual']
    if result['disagreement']:
        return 'NOT VERIFIED', 'sources disagree; the serving leg is ambiguous'
    if actual is None:
        if result['status'] == 200 and not result['error']:
            return 'NOT VERIFIED', 'the reply arrived but no source proves which leg served it'
        return 'FAIL', 'the chain ended with no answer'
    if expected is None:
        if actual.get('model') == legs[0]['model']:
            return 'PASS', 'the engine reported the configured model'
        return 'FAIL', 'the engine reported a different model than the one configured'
    if actual == expected:
        return 'PASS', 'the expected leg answered'
    failed = any((step.get('provider'), step.get('model')) == (expected['provider'], expected['model'])
                 for step in result['steps'] if step['event'] in ('chain_retry', 'chain_skip'))
    if actual in legs[1:] and failed:
        return 'STEP-DOWN PASS', 'the first leg failed and the next intended leg answered'
    if actual not in legs:
        return 'FAIL', 'answered by a leg outside the intended chain'
    return 'FAIL', 'actual differs from intended with no recorded reason'


def run_route_test(base_url, tiers, api_key='', family='jevrouter', decision_log='',
                   on_step=None, timeout=30, router_model='jev-router') -> dict:
    """Observe one probe per tier using the tier's intended primary leg."""
    if not isinstance(tiers, dict) or not tiers:
        raise ValueError('tiers must be a non-empty mapping')
    results = []
    for tier, legs in tiers.items():
        _token(tier)
        if not isinstance(legs, list) or not legs:
            raise ValueError('each tier needs a leg list')
        _leg(legs[0])
        result = observe(base_url, router_model if family == 'jevrouter' else _leg(legs[0])['model'],
                         api_key=api_key, family=family, decision_log=decision_log,
                         expected=_leg(legs[0]) if family == 'jevrouter' else None,
                         on_step=on_step, timeout=timeout)
        result['tier'] = tier
        result['verdict'], result['verdict_reason'] = _chain_verdict(result, [_leg(x) for x in legs], family)
        if result['verdict'] == 'NOT VERIFIED' and result['attribution']['sources']:
            result['attribution']['note'] = ('No request correlation in the router log, so the reply model '
                                             'field alone does not prove the leg.')
        results.append(result)
    counts = {}
    for result in results:
        counts[result['verdict']] = counts.get(result['verdict'], 0) + 1
    return {'summary': {'total': len(results), 'counts': counts}, 'results': results,
            'step_down': STEP_DOWN_NOT_TESTABLE}


def _scalar(value):
    value = value.strip()
    if value.startswith(('"', "'")):
        if len(value) < 2 or value[-1] != value[0]: raise ValueError('unsupported scalar')
        value = value[1:-1]
    return _token(value)
