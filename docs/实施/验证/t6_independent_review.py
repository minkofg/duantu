"""Codex独立验收入口；只写编排目录，须由T6离线边界启动器执行。"""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

ROOT = Path(r'D:\ai\deepseek\毕业设计')
CANONICAL = Path(r'D:\ai\gpt-code\毕业设计')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')


def file_sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def production_unchanged():
    baseline = json.loads((CANONICAL / 'docs/实施/证据/T5-前端最终源码哈希.json').read_text(encoding='utf-8-sig'))
    changed = [row['path'] for row in baseline['files']
               if file_sha(ROOT / row['path']).lower() != row['sha256'].lower()]
    assert not changed, changed
    return len(baseline['files'])


def run_tests():
    from django.conf import settings
    settings.DATABASES['default']['NAME'] = ':memory:'
    settings.DATABASES['default']['TEST']['NAME'] = ':memory:'
    import django
    django.setup()
    from django.test.runner import DiscoverRunner
    failures = DiscoverRunner(verbosity=1, interactive=False).run_tests(['experiments'])
    assert failures == 0, failures


def run_batch_review():
    from experiments import RehearsalBoundaryError
    from experiments import fixtures, formal, runner, tasks
    from experiments.freeze import build_manifest, verify_manifest
    from routesearch.engine import Engine
    from routesearch.random_source import init_rng

    unchanged = production_unchanged()
    output = CANONICAL / 'docs/实施/证据' / ('T6-独立演练-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    output.mkdir(parents=True, exist_ok=False)
    path_values = {
        'EVIDENCE_DIR': output, 'MANIFEST_PATH': output / '冻结清单.json',
        'RUNS_PATH': output / '逐条运行.jsonl', 'CSV_PATH': output / '逐条运行.csv',
        'SUMMARY_PATH': output / '汇总.json', 'REPORT_PATH': output / '合成演练报告.md',
    }
    with ExitStack() as stack:
        for key, value in path_values.items():
            stack.enter_context(patch.object(runner, key, value))
        manifest = build_manifest()
        first = runner.run_batch(manifest=manifest, quiet=True)
        raw_before = runner.RUNS_PATH.read_bytes()
        records = [json.loads(line) for line in raw_before.decode('utf8').splitlines() if line.strip()]
        complete = [row for row in records if row['kind'] == 'complete']
        assert len(complete) == 200, len(complete)
        assert len({row['run_key'] for row in complete}) == 200
        assert len(records) == 400, len(records)
        assert first['denominator']['recorded_logical_runs'] == 200
        assert first['this_run']['executed'] == 200
        assert not first['denominator']['unplanned_keys_present']
        groups = defaultdict(dict)
        categories = Counter()
        for row in complete:
            assert row['model_calls'] == 0
            assert all(row[key] is None for key in ('model_time_ms', 'model_tokens', 'model_cost_micros'))
            assert row['seed'] in tasks.SEEDS
            assert row['params'] == manifest['params']
            assert row['frozen_digest'] == manifest['content_digest']
            assert row['run_key'] == f"{row['task_id']}|{row['group']}|{row['seed']}"
            groups[(row['task_id'], row['seed'])][row['group']] = row
            if row['status'] == 'succeeded':
                assert row['calculation']['formally_passed']
                categories['success'] += 1
            else:
                diagnostic = row['best_diagnostic']
                assert diagnostic is not None
                categories['constraints' if diagnostic['fully_calculable'] else 'missing'] += 1
        assert categories == {'success': 140, 'constraints': 20, 'missing': 40}, categories
        for (task_id, seed), pair in groups.items():
            assert set(pair) == {tasks.GROUP_RANDOM, tasks.GROUP_FIXTURE}
            a, b = pair[tasks.GROUP_RANDOM], pair[tasks.GROUP_FIXTURE]
            assert a['pairing_digest'] == b['pairing_digest']
            spec = tasks.task_by_id(task_id)
            plain = tasks.build_input(spec)
            routes = fixtures.routes_for(task_id)
            seeded = tasks.build_input(spec, seed_routes=routes, seed_sources=fixtures.sources_for(task_id))
            population_a, _ = Engine(plain, tasks.PARAMS, seed=seed)._initial_population(init_rng(seed))
            population_b, _ = Engine(seeded, tasks.PARAMS, seed=seed)._initial_population(init_rng(seed))
            for index, (left, right) in enumerate(zip(population_a, population_b)):
                if not 2 <= index < 2 + len(routes):
                    assert left == right, (task_id, seed, index)
        second = runner.run_batch(manifest=manifest, quiet=True)
        assert second['this_run']['executed'] == 0
        assert second['this_run']['skipped_complete'] == 200
        assert runner.RUNS_PATH.read_bytes() == raw_before
        verify_manifest(json.loads(runner.MANIFEST_PATH.read_text(encoding='utf8')), current=build_manifest())
        try:
            formal.formal_entry()
        except RehearsalBoundaryError:
            pass
        else:
            raise AssertionError('Formal mode was unexpectedly allowed')
        assert production_unchanged() == unchanged
        proof = {
            'checked_utc': datetime.now(timezone.utc).isoformat(),
            'logical_runs': len(complete), 'jsonl_lines': len(records), 'categories': dict(categories),
            'paired_populations_checked': len(groups), 'resume_skipped': 200,
            'resume_jsonl_unchanged': True, 'production_baseline_files_unchanged': unchanged,
            'formal_refused': True, 'first_summary': first, 'resume_summary': second,
        }
        (output / '独立核验.json').write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding='utf8')
        print(json.dumps({'qa_output': str(output), 'logical_runs': 200, 'paired_populations': len(groups)}, ensure_ascii=False))


def run_recovery_contract():
    from experiments import RehearsalBoundaryError, runner
    from experiments.freeze import build_manifest
    output = CANONICAL / 'docs/实施/证据' / ('T6-恢复边界-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    output.mkdir(parents=True, exist_ok=False)
    paths = {'EVIDENCE_DIR': output, 'MANIFEST_PATH': output / 'manifest.json',
             'RUNS_PATH': output / 'runs.jsonl', 'CSV_PATH': output / 'runs.csv',
             'SUMMARY_PATH': output / 'summary.json', 'REPORT_PATH': output / 'report.md'}
    with ExitStack() as stack:
        for key, value in paths.items():
            stack.enter_context(patch.object(runner, key, value))
        manifest = build_manifest()
        runner.run_batch(limit=1, manifest=manifest, quiet=True)
        first_start = json.loads(runner.RUNS_PATH.read_text(encoding='utf8').splitlines()[0])
        first_start['frozen_digest'] = 'foreign-batch'
        with runner.RUNS_PATH.open('ab') as handle:
            handle.write(json.dumps(first_start).encode('utf8') + b'\n' + b'{"run_key":')
        before = {file.name: file.read_bytes() for file in output.iterdir() if file.is_file()}
        refused = False
        try:
            runner.run_batch(limit=1, manifest=manifest, quiet=True)
        except RehearsalBoundaryError:
            refused = True
        after = {file.name: file.read_bytes() for file in output.iterdir() if file.is_file()}
        proof = {'foreign_batch_refused': refused, 'all_evidence_bytes_unchanged': before == after,
                 'new_files': sorted(set(after) - set(before)),
                 'changed_files': [name for name in before if after.get(name) != before[name]]}
        (output / 'contract-result.json').write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding='utf8')
        print(json.dumps({'qa_output': str(output), **proof}, ensure_ascii=False))
        assert refused and before == after, proof


def compare_saved_runs():
    reference = ROOT / 'docs/实施/证据/T6-准备阶段/逐条运行.jsonl'
    independent = CANONICAL / 'docs/实施/证据/T6-独立演练-20261027T142202293825Z/逐条运行.jsonl'
    def completed(path):
        rows = (json.loads(line) for line in path.read_text(encoding='utf8').splitlines() if line.strip())
        return {row['run_key']: row for row in rows if row['kind'] == 'complete'}
    expected, actual = completed(reference), completed(independent)
    assert len(expected) == len(actual) == 200
    assert expected.keys() == actual.keys()
    fields = ('status', 'stop_reason', 'best_order', 'calculation', 'counts',
              'candidate_conversion', 'first_feasible_submission', 'best_diagnostic', 'final_verification')
    differences = [{'run_key': key, 'field': field} for key in expected for field in fields
                   if expected[key].get(field) != actual[key].get(field)]
    proof = {'compared_runs': 200, 'compared_fields': list(fields),
             'differences': differences, 'reference_jsonl_sha256': file_sha(reference),
             'independent_jsonl_sha256': file_sha(independent),
             'production_files_unchanged': production_unchanged()}
    (CANONICAL / 'docs/实施/证据/T6-逐条复现对照.json').write_text(
        json.dumps(proof, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps({'compared_runs': 200, 'differences': len(differences)}, ensure_ascii=False))
    assert not differences, differences[:5]


def check_index_targets():
    import unittest
    from experiments import index
    rows = index.collect_calc_scenarios()
    loader = unittest.TestLoader()
    targets = sorted({row['command'].split('python -m unittest ', 1)[1] for row in rows})
    counts = {target: loader.loadTestsFromName(target).countTestCases() for target in targets}
    assert not loader.errors, loader.errors
    assert all(count == 1 for count in counts.values()), counts
    result = unittest.TextTestRunner(verbosity=1).run(loader.loadTestsFromName(targets[0]))
    assert result.wasSuccessful()
    summary = index.calc_scenario_summary()
    assert summary['indexed_assertions'] == 293
    assert summary['functions_using_calculator'] == 71
    proof = {'indexed_assertions': len(rows), 'unique_resolvable_targets': len(targets),
             'loader_errors': loader.errors, 'executed_target': targets[0],
             'executed_target_passed': result.wasSuccessful(), 'counts': summary}
    (CANONICAL / 'docs/实施/证据/T6-索引独立核验.json').write_text(
        json.dumps(proof, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps({'unique_targets': len(targets), 'loader_errors': len(loader.errors)}, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('tests', 'batch', 'recovery', 'compare', 'index'))
    mode = parser.parse_args().mode
    if mode == 'tests':
        run_tests()
    elif mode == 'batch':
        run_batch_review()
    elif mode == 'recovery':
        run_recovery_contract()
    elif mode == 'compare':
        compare_saved_runs()
    else:
        check_index_targets()
