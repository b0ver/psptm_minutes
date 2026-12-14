"""Synthetic release metadata. No registry, real credentials or deployments."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys

import pytest

from scripts.ops import release_images as gate


REVISION = 'a' * 40
REPO = 'fixture/minutes'
NAMES = gate.packages(REPO, REVISION)
REFS = {role: f'{name}@sha256:{i:064x}' for i, (role, name) in enumerate(NAMES.items(), 1)}
IDS = {role: f'sha256:{i:064x}' for i, role in enumerate(NAMES, 10)}
BODY = gate.manifest(NAMES, REVISION, REFS)


def image(role):
    return {'id': IDS[role], 'refs': ['ghcr.io/alternate/app@sha256:' + 'b' * 64, REFS[role]],
            'revision': REVISION, 'os': 'linux', 'arch': 'amd64'}


@pytest.fixture
def metadata(monkeypatch):
    entries = {}
    for role, name in NAMES.items():
        entries[name + ':' + REVISION] = image(role)
        entries[REFS[role]] = image(role)
    monkeypatch.setattr(gate, 'inspect_image', entries.__getitem__)
    return entries


def environment():
    return dict(GITHUB_REPOSITORY=REPO.upper(), GITHUB_SHA=REVISION, RELEASE_SHA=REVISION,
                RELEASE_MANIFEST_SHA256=hashlib.sha256(BODY.encode()).hexdigest(),
                **{'RELEASE_' + k.upper(): v for k, v in REFS.items()},
                **{'BUILT_' + k.upper() + '_ID': v for k, v in IDS.items()})


def test_selects_digest_by_package_and_round_trips(metadata, monkeypatch, capsys):
    for k, v in environment().items():
        monkeypatch.setenv(k, v)
    gate.main('outputs')
    outputs = dict(line.split('=', 1) for line in capsys.readouterr().out.splitlines())
    assert outputs == dict(REFS, manifest_sha256=environment()['RELEASE_MANIFEST_SHA256'])
    for k, v in outputs.items():
        monkeypatch.setenv('RELEASE_' + k.upper(), v)
    gate.main('manifest')
    assert capsys.readouterr().out == BODY
    assert json.loads(BODY) == dict(images=REFS, revision=REVISION, platform='linux/amd64')
    gate.main('pulled')


@pytest.mark.parametrize('bad', [
    'missing', 'ambiguous', 'tag_moved', 'digest_moved', 'other_commit', 'arm64',
    'not_linux', 'no_refs', 'foreign_package', 'wrong_id', 'same_id',
])
def test_no_partial_output_on_image_mismatch(metadata, monkeypatch, capsys, bad):
    values = environment()
    tagged = metadata[NAMES['telemost'] + ':' + REVISION]
    pinned = metadata[REFS['telemost']]
    if bad == 'missing':
        tagged['refs'] = []
    elif bad == 'ambiguous':
        tagged['refs'].append(NAMES['telemost'] + '@sha256:' + '5' * 64)
    elif bad == 'tag_moved':
        tagged['id'] = IDS['runtime']
    elif bad == 'digest_moved':
        pinned['id'] = 'sha256:' + '6' * 64
    elif bad == 'other_commit':
        pinned['revision'] = '1' * 40
    elif bad == 'arm64':
        pinned['arch'] = 'arm64'
    elif bad == 'not_linux':
        pinned['os'] = 'other'
    elif bad == 'no_refs':
        tagged['refs'] = None
    elif bad == 'foreign_package':
        pinned['refs'] = [REFS['gpu']]
    elif bad == 'wrong_id':
        tagged['id'] = 'invalid'
    elif bad == 'same_id':
        values['BUILT_TELEMOST_ID'] = tagged['id'] = pinned['id'] = IDS['gpu']
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(gate.Refused):
        gate.main('outputs')
    assert not capsys.readouterr().out


@pytest.mark.parametrize('change', [
    {'RELEASE_GPU': REFS['runtime'], 'RELEASE_RUNTIME': REFS['gpu']},
    {'RELEASE_TELEMOST': NAMES['telemost'] + ':latest'},
    {'RELEASE_RUNTIME': REFS['runtime'].replace('fixture/', 'foreign/')},
    {'RELEASE_GPU': REFS['gpu'] + '\nextra=unsafe'},
    {'RELEASE_SHA': '1' * 40}, {'RELEASE_MANIFEST_SHA256': '3' * 64},
    {'RELEASE_GPU': NAMES['gpu'] + '@sha256:' + '7' * 64},
    {'RELEASE_GPU': NAMES['gpu'] + '@' + REFS['runtime'].split('@')[1]},
    {'RELEASE_GPU': ''}, {'GITHUB_REPOSITORY': '../wrong'},
])
def test_bad_delivery_stops_before_writing_release(tmp_path, change):
    (tmp_path / 'shared/secrets').mkdir(parents=True)
    (tmp_path / 'shared/.env').touch()
    env = dict(os.environ, **environment())
    env.update(change)
    script = Path(__file__).resolve().parents[1] / 'scripts/ops/deploy.sh'
    result = subprocess.run(['bash', str(script), str(tmp_path), 'psptm-minutes-staging'],
                            env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode != 0 and result.stderr.startswith('release_')
    assert 'unsafe' not in result.stderr and not result.stdout
    assert not (tmp_path / 'releases').exists() and not (tmp_path / 'deploy.lock').exists()


@pytest.mark.parametrize('service', list(gate.SERVICES))
def test_every_compose_binding_is_enforced(service):
    services = {key: {'image': REFS[role]} for key, role in gate.SERVICES.items()}
    services['db'] = {'image': 'postgres'}
    gate.verify_compose({'services': services}, REFS)
    services[service]['image'] = 'wrong'
    with pytest.raises(gate.Refused, match='release_compose_mismatch'):
        gate.verify_compose({'services': services}, REFS)
    del services[service]
    with pytest.raises(gate.Refused, match='release_services_mismatch'):
        gate.verify_compose({'services': services}, REFS)


def test_bad_config_does_not_leak_rendered_values():
    result = subprocess.run([sys.executable, gate.__file__, 'compose'],
                            input='{"services":{"private-marker":', env=dict(os.environ, **environment()),
                            text=True, capture_output=True, timeout=5)
    assert result.returncode and not result.stdout
    assert result.stderr.strip() == 'release_inspection_unavailable'


def run_deploy(tmp_path, bad, initial=False):
    """Run the real shell with a fake Docker CLI and a synthetic installation."""
    root = tmp_path / 'managed'
    (root / 'shared/secrets').mkdir(parents=True)
    (root / 'shared/.env').touch()
    prior = root / 'releases' / ('f' * 40)
    if not initial:
        prior.mkdir(parents=True)
        (prior / 'compose.release.yaml').touch()
        (root / 'current').symlink_to(prior)
    code = tmp_path / 'source'
    ops = code / 'scripts/ops'
    ops.mkdir(parents=True)
    for name in ('deploy.sh', 'release_images.py', 'empty_project.py'):
        (ops / name).write_bytes((Path(gate.__file__).parent / name).read_bytes())
    for name in ('compose.yaml', 'compose.gpu.yaml', 'compose.telemost.yaml'):
        (code / name).touch()

    services = {
        'db': {'image': 'postgres'},
        **{key: {'image': REFS[role]} for key, role in gate.SERVICES.items()},
    }
    metadata = {REFS[role]: image(role) for role in gate.ROLES}
    if bad == 'compose':
        services['worker']['image'] = REFS['runtime']
    elif bad == 'revision':
        metadata[REFS['gpu']]['revision'] = '8' * 40
    config = tmp_path / 'compose.json'
    config.write_text(json.dumps({'services': services}))
    history = tmp_path / 'calls'
    (tmp_path / 'images.json').write_text(json.dumps(metadata))
    # The temporary filesystem may be noexec. Use a tracked test executable.
    (tmp_path / 'docker').symlink_to(Path(__file__).parent / 'fixtures/release/docker')
    # No inherited shell functions or fallback to a system Docker binary.
    for name in ('bash', 'dirname', 'mkdir', 'cp', 'ln', 'cat', 'flock', 'readlink'):
        (tmp_path / name).symlink_to(shutil.which(name))
    (tmp_path / 'python3').symlink_to(sys.executable)
    env = dict(environment(), PATH=str(tmp_path), PYTHONDONTWRITEBYTECODE='1',
               FAKE_RELEASE_ROOT=str(tmp_path), FAKE_RELEASE_CASE=bad)
    result = subprocess.run(['bash', str(ops / 'deploy.sh'), str(root), 'psptm-minutes-staging'],
                            env=env, text=True, capture_output=True, timeout=15)
    return result, root, history, prior


@pytest.mark.parametrize('bad,reason', [
    ('compose', 'release_compose_mismatch'),
    ('revision', 'release_image_identity_mismatch'),
    ('unavailable', 'release_inspection_unavailable'),
])
def test_deploy_refuses_before_stopping_any_service(tmp_path, bad, reason):
    result, root, history, prior = run_deploy(tmp_path, bad)
    assert result.returncode != 0 and result.stderr.strip() == reason
    expected = ['config']
    if bad != 'compose':
        expected += ['pull', 'inspect']
        if bad == 'revision':
            expected.append('inspect')
    assert history.read_text().splitlines() == expected
    assert (root / 'current').resolve() == prior
    assert (root / 'releases' / REVISION / 'release-images.json').read_text() == BODY


INVENTORY = ['containers', 'volumes', 'networks', 'volumes_by_name', 'networks_by_name']


@pytest.mark.parametrize('resource', INVENTORY)
@pytest.mark.parametrize('outcome', ['error', 'busy'])
def test_first_staging_requires_proof_of_empty_project(tmp_path, resource, outcome):
    result, root, history, _ = run_deploy(tmp_path, resource + '_' + outcome, initial=True)
    calls = history.read_text().splitlines()
    assert 'up' not in calls and 'unexpected' not in calls
    assert calls == ['config', 'pull'] + ['inspect'] * 3 + INVENTORY[:INVENTORY.index(resource) + 1]
    assert not result.stdout and result.returncode and not (root / 'current').exists()
    assert result.stderr.strip() == ('project_inventory_unavailable' if outcome == 'error'
                                    else 'project_not_empty')


def test_empty_staging_reaches_first_start_in_test_double_only(tmp_path):
    result, root, history, _ = run_deploy(tmp_path, 'empty', initial=True)
    assert history.read_text().splitlines() == ['config', 'pull'] + ['inspect'] * 3 + INVENTORY + ['up']
    assert result.returncode == 71 and not (root / 'current').exists()


@pytest.mark.parametrize('script', ['staging-smoke-drill.sh', 'restore-drill.sh'])
@pytest.mark.parametrize('failure', ['containers_error', 'volumes_busy'])
def test_drill_refuses_before_build_and_cleanup(tmp_path, script, failure):
    (tmp_path / 'docker').symlink_to(Path(__file__).parent / 'fixtures/release/docker')
    for name in ('bash', 'dirname'):
        (tmp_path / name).symlink_to(shutil.which(name))
    (tmp_path / 'python3').symlink_to(sys.executable)
    env = dict(PATH=str(tmp_path), FAKE_RELEASE_ROOT=str(tmp_path), FAKE_RELEASE_CASE=failure)
    result = subprocess.run(['bash', str(Path(gate.__file__).parent / script)], env=env,
                            text=True, capture_output=True, timeout=10)
    calls = (tmp_path / 'calls').read_text().splitlines()
    assert result.returncode and not result.stdout
    if failure == 'containers_error':
        assert calls == ['containers'] and result.stderr.strip() == 'project_inventory_unavailable'
    else:
        assert calls == ['containers', 'volumes'] and result.stderr.strip() == 'project_not_empty'


def test_empty_project_never_accepts_production(monkeypatch):
    from scripts.ops import empty_project

    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('Docker called'))
    with pytest.raises(SystemExit, match='project_name_refused'):
        empty_project.require_empty('psptm-minutes')


@pytest.mark.parametrize('error', ['warning', 'timeout', 'missing'])
def test_empty_project_refuses_ambiguous_inventory(monkeypatch, error):
    from scripts.ops import empty_project

    def inventory(cmd, **kwargs):
        assert kwargs['timeout'] == 15 and kwargs['check'] and kwargs['capture_output']
        if error == 'missing':
            raise FileNotFoundError('private-marker')
        if error == 'timeout':
            raise subprocess.TimeoutExpired(cmd, 15)
        return subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b'private-marker')

    monkeypatch.setattr(subprocess, 'run', inventory)
    with pytest.raises(SystemExit) as exc:
        empty_project.require_empty('psptm-minutes-staging')
    assert str(exc.value) == 'project_inventory_unavailable'


@pytest.mark.parametrize('script', ['staging-smoke-drill.sh', 'restore-drill.sh'])
def test_drill_rechecks_before_arming_cleanup(tmp_path, script):
    # The test image has scripts and tests only. Provide a synthetic Compose file.
    ops = tmp_path / 'scripts/ops'
    ops.mkdir(parents=True)
    for name in (script, 'empty_project.py'):
        (ops / name).write_bytes((Path(gate.__file__).parent / name).read_bytes())
    (tmp_path / 'compose.staging-smoke.yaml').touch()
    for name in ('git', 'docker'):
        (tmp_path / name).symlink_to(Path(__file__).parent / 'fixtures/release/docker')
    for name in ('bash', 'dirname', 'mktemp', 'cat'):
        (tmp_path / name).symlink_to(shutil.which(name))
    (tmp_path / 'python3').symlink_to(sys.executable)
    env = dict(PATH=str(tmp_path), TMPDIR=str(tmp_path), FAKE_RELEASE_ROOT=str(tmp_path),
               FAKE_RELEASE_CASE='late_collision')
    result = subprocess.run(['bash', str(ops / script)], env=env, text=True,
                            capture_output=True, timeout=15)
    assert result.returncode and not result.stdout
    assert result.stderr.strip() == 'project_not_empty'
    middle = ['build', 'config'] if script.startswith('staging') else ['build']
    assert (tmp_path / 'calls').read_text().splitlines() == INVENTORY + middle + ['containers']
