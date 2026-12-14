"""Synthetic recorder states only. Execute the exact stdin and watchdog probes."""
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID

import pytest

from scripts.ops.capacity_watchdog import AGENT_PROBE


@pytest.fixture(params=['deploy', 'capacity'])
def check(request, tmp_path):
    deploy = request.param == 'deploy'
    source = (Path('/app/scripts/ops/agent_idle.py').read_text() if deploy else AGENT_PROBE)
    source = source.replace("'/data/telemost'", repr(str(tmp_path)))

    def run(*, other_root=False):
        env = dict(os.environ, PYTHONPATH='/app/integrations/telemost',
                   AGENT_DATA_DIR='/unexpected' if other_root else str(tmp_path))
        result = subprocess.run([sys.executable, '-B', '-'], input=source, env=env,
                                text=True, capture_output=True, timeout=5)
        assert not result.stderr
        assert 'private-marker' not in result.stdout
        return result.returncode, json.loads(result.stdout)
    run.deploy = deploy
    return run


def session(root, index=1, status='uploaded', **values):
    sid = str(UUID(int=index))
    folder = root / sid
    folder.mkdir()
    path = folder / 'state.json'
    path.write_text(json.dumps(dict(id=sid, status=status, title='private-marker', **values)))
    return path


def test_idle_and_partial_policy(check, tmp_path):
    for i, status in enumerate(['uploaded', 'cancelled', 'failed']):
        session(tmp_path, i, status, recovery_pending=False)
    assert check() == (0, {'sessions': 3, 'blocked': 0} if check.deploy else {'blocked': 0})
    session(tmp_path, 4, 'partial_saved')
    assert check() == ((1, {'sessions': 4, 'blocked': 1}) if check.deploy else (0, {'blocked': 0}))


def test_full_scan_and_pending_recovery(check, tmp_path):
    session(tmp_path, 1, 'recording')
    session(tmp_path, 2, 'upload_uncertain')
    session(tmp_path, 3, 'failed', recovery_pending=True)
    session(tmp_path, 4, 'cancelled', repair_requested=True)
    for i in range(5, 45):
        session(tmp_path, i)
    assert check() == ((1, {'sessions': 44, 'blocked': 4}) if check.deploy else (0, {'blocked': 4}))


@pytest.mark.parametrize('bad', [
    'missing', 'directory_link', 'file_link', 'wrong_root', 'malformed', 'foreign_id',
    'missing_id', 'nonboolean', 'duplicate_status', 'unreadable_root',
])
def test_ambiguous_refused_without_sensitive_output(check, tmp_path, bad):
    path = session(tmp_path)
    if bad == 'missing':
        path.unlink()
    elif bad == 'directory_link':
        (tmp_path / 'link').symlink_to(path.parent)
    elif bad == 'file_link':
        original = path.rename(tmp_path / 'stored')
        path.symlink_to(original)
    elif bad == 'malformed':
        path.write_text('private-marker')
    elif bad == 'foreign_id':
        path.write_text(json.dumps(dict(id=str(UUID(int=2)), status='uploaded')))
    elif bad == 'missing_id':
        path.write_text('{"status":"uploaded"}')
    elif bad == 'nonboolean':
        path.write_text(json.dumps(dict(id=path.parent.name, status='uploaded', recovery_pending=0)))
    elif bad == 'duplicate_status':
        path.write_text('{"id":"' + path.parent.name + '","status":"recording","status":"uploaded"}')
    elif bad == 'unreadable_root':
        path.unlink()
        path.parent.rmdir()
        tmp_path.rmdir()
    assert check(other_root=bad == 'wrong_root') == (2, {'error': 'agent_probe_unavailable'})


def test_self_contained_probes_share_validation_code():
    # The server copies the watchdog alone. Keep the two policies explicit
    # and disallow drift in their shared on-disk state validation.
    def validation(source):
        return source[source.index('def unique_fields'):source.index('print(json.dumps({', source.index('raise SystemExit(2)'))]
    assert validation(AGENT_PROBE) == validation(Path('/app/scripts/ops/agent_idle.py').read_text())
