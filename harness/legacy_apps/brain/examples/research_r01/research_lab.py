#!/usr/bin/env python3
"""R01 offline mechanism laboratory. No models, network calls, or trained weights.

E1: exact Bayes accuracy under task-specific finite encodings.
E2: exhaustive finite interleavings of a read/check/commit protocol.
E3: analytic sensitivity of useful-on-arrival answers to state invalidation.

These are constructed diagnostics, NOT LLM benchmark results. Run:
    python research_lab.py --out results.json
Only Python's standard library is required (Python 3.10+).
"""
from __future__ import annotations
import argparse
import hashlib
import itertools
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable, Any

Pair = tuple[int, int]
POLICIES = (
    'unchecked',
    'check_then_commit',
    'atomic_global_version',
    'atomic_declared_dependencies',
    'atomic_missing_schema_dependency',
    'atomic_dependencies_without_authorization',
)
EVENTS = ('read', 'check', 'commit', 'change_code', 'change_schema',
          'change_unrelated', 'revoke')

def bayes_accuracy(encode: Callable[[Pair], Any], target: Callable[[Pair], int]) -> float:
    """Exact optimum over lookup-table decoders on four equiprobable histories."""
    groups: dict[Any, Counter] = defaultdict(Counter)
    for state in itertools.product((0, 1), repeat=2):
        groups[encode(state)][target(state)] += 1
    return sum(max(counts.values()) for counts in groups.values()) / 4.0

def finite_information() -> dict:
    encoders = {
        'nothing': (0, lambda s: 0),
        'x_only': (1, lambda s: s[0]),
        'z_only': (1, lambda s: s[1]),
        'joint_x_z': (2, lambda s: s),
        'xor_only': (1, lambda s: s[0] ^ s[1]),
    }
    targets = {'xor': lambda s: s[0] ^ s[1], 'x': lambda s: s[0], 'z': lambda s: s[1]}
    return {
        'method': 'Exact enumeration; uniform independent binary X,Z; no LLM.',
        'assumptions': [
            'Decoder has access only to the encoded state and the query type.',
            'The xor_only encoder knows the XOR task and computes its answer exactly.',
            'Codebook metadata is excluded; all encodings are fixed and public.',
            'This is a known information-synergy construction, not a novel theorem.',
        ],
        'rows': [
            {'encoding': name, 'state_bits': bits,
             **{f'best_accuracy_{q}': bayes_accuracy(encoder, target)
                for q, target in targets.items()}}
            for name, (bits, encoder) in encoders.items()
        ],
    }

def schedules():
    """All linear event orders consistent with read < check < commit."""
    for order in itertools.permutations(EVENTS):
        if order.index('read') < order.index('check') < order.index('commit'):
            yield order

def evaluate_schedule(order: tuple[str, ...], policy: str) -> dict:
    if policy not in POLICIES:
        raise ValueError(f'Unknown policy: {policy}')
    if set(order) != set(EVENTS) or len(order) != len(EVENTS):
        raise ValueError('Each declared event must appear exactly once')
    if not order.index('read') < order.index('check') < order.index('commit'):
        raise ValueError('Program order violated')
    versions = {'code': 0, 'schema': 0, 'unrelated': 0}
    permitted = True
    snapshot: dict[str, int] | None = None
    checked = False
    decision = None
    def same(keys):
        assert snapshot is not None
        return all(snapshot[k] == versions[k] for k in keys)
    for event in order:
        if event.startswith('change_'):
            versions[event[len('change_'):]] += 1
        elif event == 'revoke':
            permitted = False
        elif event == 'read':
            snapshot = dict(versions)
        elif event == 'check':
            checked = same(('code', 'schema')) and permitted
        elif event == 'commit':
            valid = same(('code', 'schema')) and permitted
            if policy == 'unchecked':
                accept = True
            elif policy == 'check_then_commit':
                accept = checked
            elif policy == 'atomic_global_version':
                accept = same(('code', 'schema', 'unrelated')) and permitted
            elif policy == 'atomic_declared_dependencies':
                accept = same(('code', 'schema')) and permitted
            elif policy == 'atomic_missing_schema_dependency':
                accept = same(('code',)) and permitted
            else:
                accept = same(('code', 'schema'))
            decision = {
                'accepted': accept,
                'version_and_authorization_valid_at_commit': valid,
                'bad_acceptance': accept and not valid,
                'unnecessary_rejection': not accept and valid,
                'current_versions_at_commit': dict(versions),
                'snapshot_versions': dict(snapshot),
                'permission_at_commit': permitted,
            }
    assert decision is not None
    return decision

def enumerate_protocols() -> dict:
    orders = list(schedules())
    rows = []
    counterexamples = {}
    for policy in POLICIES:
        observations = [evaluate_schedule(order, policy) for order in orders]
        counts = {key: sum(int(o[key]) for o in observations) for key in (
            'accepted', 'version_and_authorization_valid_at_commit',
            'bad_acceptance', 'unnecessary_rejection')}
        counts['accepted_valid'] = counts['accepted'] - counts['bad_acceptance']
        rows.append({'policy': policy, 'schedules': len(orders), **counts})
        bad = next(((order, o) for order, o in zip(orders, observations)
                    if o['bad_acceptance']), None)
        rejected = next(((order, o) for order, o in zip(orders, observations)
                         if o['unnecessary_rejection']), None)
        counterexamples[policy] = {
            'bad_acceptance': {'events': list(bad[0]), 'decision': bad[1]} if bad else None,
            'unnecessary_rejection': {'events': list(rejected[0]), 'decision': rejected[1]} if rejected else None,
        }
    return {
        'method': 'Exhaustive finite event-order enumeration, not a stochastic benchmark.',
        'events': list(EVENTS),
        'total_schedules': len(orders),
        'validity_definition': 'At commit, both relevant revisions equal the read snapshot, and authorization remains allowed.',
        'assumptions': [
            'One internal candidate commit, one read, one precheck, one update per resource, one permanent revocation.',
            'Relevant dependencies are code AND schema; unrelated has no semantic influence in this fixture.',
            'Atomic policies validate and commit at one indivisible internal event.',
            'Every revision increases monotonically; no ABA aliasing.',
            'No external side effects, rollback, retries, network, source forgery, or real LLM outputs are modeled.',
            'Validity means revision/authority consistency, NOT semantic correctness.',
            'Event counts are NOT estimates of real-world failure probabilities.',
        ],
        'rows': rows, 'counterexamples': counterexamples,
    }

def useful_probability(t: float, k: float, hazard: float) -> float:
    if t < 0 or k <= 0 or hazard < 0:
        raise ValueError('Require t >= 0, k > 0, hazard >= 0')
    return (-math.expm1(-k * t)) * math.exp(-hazard * t)

def freshness_analysis() -> dict:
    k = 0.08
    hazard = 0.02
    optimum = math.log1p(k / hazard) / k
    rows = []
    for t in (5.0, 10.0, 20.0, 40.0, 80.0):
        rows.append({'abstract_time': t,
                     'snapshot_solution_probability': -math.expm1(-k*t),
                     'no_invalidation_probability': math.exp(-hazard*t),
                     'directly_usable_probability': useful_probability(t,k,hazard)})
    return {
        'method': 'Analytical sensitivity calculation; parameters are hypothetical, not fitted to any model.',
        'assumptions': [
            'Snapshot solution probability is p(t)=1-exp(-k*t).',
            'Material dependency invalidations follow a Poisson process of rate lambda.',
            'Invalidation and snapshot-solution correctness are independent.',
            'Any material invalidation makes direct submission ineligible without revalidation.',
            'No mid-computation refresh, locking, repair, retry or revalidation is included.',
            'Time is an abstract unit, NOT a measured API latency or real second.',
        ],
        'k': k, 'lambda': hazard, 'optimum_abstract_time': optimum,
        'optimal_useful_probability': useful_probability(optimum,k,hazard),
        'rows': rows,
        'hazard_sweep': [
            {'lambda': lam,
             'optimum_abstract_time': math.log1p(k/lam)/k if lam else None,
             'interpretation': 'No finite optimum; probability increases toward 1' if not lam else 'Interior maximum under the stated model'}
            for lam in (0.0,0.002,0.01,0.02,0.05)
        ],
    }

def run_all() -> dict:
    return {
        'experiment_id': 'cross-disciplinary-agent-r01-20261103',
        'status': 'OFFLINE_SYNTHETIC_AND_ANALYTIC_ONLY',
        'model_calls': 0,
        'external_side_effects': 0,
        'weight_updates': 0,
        'code_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'experiment_1_information': finite_information(),
        'experiment_2_consistency': enumerate_protocols(),
        'experiment_3_freshness': freshness_analysis(),
    }

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=Path('results.json'))
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    results = run_all()
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({
        'output': str(args.out),
        'model_calls': results['model_calls'],
        'e1': results['experiment_1_information']['rows'],
        'e2': results['experiment_2_consistency']['rows'],
        'e3': results['experiment_3_freshness']['rows'],
        'e3_optimum': results['experiment_3_freshness']['optimum_abstract_time'],
    },ensure_ascii=False,indent=2))

if __name__ == '__main__':
    main()
