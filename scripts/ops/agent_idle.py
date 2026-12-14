"""Run via stdin in the recorder. Fail closed without logging session data."""
import json
import os
from pathlib import Path
from uuid import UUID

BLOCKING_TERMINAL = {'partial_saved', 'upload_uncertain'}


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def inspect_states():
    from states import TERMINAL
    root = Path('/data/telemost')
    if (Path(os.environ.get('AGENT_DATA_DIR', str(root))) != root or
            not root.is_dir() or root.is_symlink() or
            TERMINAL != {'uploaded', 'partial_saved', 'upload_uncertain', 'failed', 'cancelled'}):
        raise ValueError
    total = blocked = 0
    for folder in root.iterdir():
        if folder.is_symlink():
            raise ValueError
        if not folder.is_dir():
            continue
        path = folder / 'state.json'
        if path.is_symlink() or not path.is_file():
            raise ValueError
        state = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
        if (not isinstance(state, dict) or str(UUID(folder.name)) != folder.name or
                state.get('id') != folder.name or not isinstance(state.get('status'), str)):
            raise ValueError
        flags = [state.get(k, False) for k in ('recovery_pending', 'repair_requested')]
        if any(type(value) is not bool for value in flags):
            raise ValueError
        total += 1
        if state['status'] not in TERMINAL or state['status'] in BLOCKING_TERMINAL or any(flags):
            blocked += 1
    return total, blocked


try:
    total, blocked = inspect_states()
except Exception:
    print(json.dumps({'error': 'agent_probe_unavailable'}))
    raise SystemExit(2) from None
print(json.dumps({'sessions': total, 'blocked': blocked}))
raise SystemExit(1 if blocked else 0)
