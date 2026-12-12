"""主发布工作流必须实际跑完所有 Vitest 分片，不能只看作业名称。"""

import shlex
from pathlib import Path

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/build-push-acr.yml'
JOBS = yaml.safe_load(WORKFLOW.read_text(encoding='utf-8'))['jobs']


def test_vitest_runs_unfiltered_on_every_shard() -> None:
    assert 'frontend-vitest' in JOBS
    job = JOBS['frontend-vitest']
    strategy = job['strategy']
    assert strategy['fail-fast'] is False
    assert strategy['matrix'] == {'shard': [1, 2, 3, 4]}
    assert job['defaults']['run']['working-directory'] == 'frontend'
    assert job['env']['SHARD'] == '${{ matrix.shard }}'
    for item in [job, *job['steps']]:
        assert 'if' not in item and not item.get('continue-on-error')

    # 独立步骤直接返回安装 / 测试退出码。拒绝路径过滤、管道截断或 || true。
    install, run, check = [step['run'] for step in job['steps'] if 'run' in step]
    assert shlex.split(install) == ['corepack', 'pnpm', 'install', '--frozen-lockfile']
    assert shlex.split(run) == [
        'corepack', 'pnpm', 'exec', 'vitest', 'run', '--shard=$SHARD/4',
        '--passWithNoTests=false', '--allowOnly=false', '--reporter=default',
        '--reporter=json', '--outputFile.json=$RUNNER_TEMP/vitest.json',
    ]
    assert 'jq -e' in check and '.numPassedTests > 0' in check
    assert '.numPassedTests == .numTotalTests' in check


def test_release_barrier_requires_both_test_matrices() -> None:
    barrier = JOBS['coverage-ratchet']
    assert {'gates', 'backend-pytest', 'frontend-vitest'} <= set(barrier['needs'])
    # 保留 Actions 默认的 success() 语义，禁止失败后照常放行。
    assert 'if' not in barrier and not barrier.get('continue-on-error')


def test_frontend_gate_checks_types_ui_and_production_build() -> None:
    """前端硬门禁必须真的跑类型、UI 规则与生产构建，且不许被任意条件跳过。"""
    assert 'frontend-gate' in JOBS
    job = JOBS['frontend-gate']
    assert job['defaults']['run']['working-directory'] == 'frontend'
    for item in [job, *job['steps']]:
        assert 'if' not in item and not item.get('continue-on-error')

    scripts = [' '.join(step['run'].split()) for step in job['steps'] if 'run' in step]
    assert any(s == 'corepack pnpm install --frozen-lockfile' for s in scripts), scripts
    assert any('corepack pnpm exec tsc -b' in s for s in scripts), scripts
    assert any('corepack pnpm exec tsc -p tsconfig.tests.json' in s for s in scripts), scripts
    assert any('check_ui_rules.mjs' in s for s in scripts), scripts
    assert any('test_ui_design_rules.mjs' in s for s in scripts), scripts
    assert any(s == 'corepack pnpm build' for s in scripts), scripts

    barrier = JOBS['coverage-ratchet']
    assert 'frontend-gate' in barrier['needs']
