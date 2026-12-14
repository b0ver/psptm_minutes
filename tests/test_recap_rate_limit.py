"""Telegram rejects one Recap delivery step. No media or external requests."""
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

from app.recap_bridge import inbox, menu
from app.recap_bridge.core import Bridge, Gate, Principal, Receipt, Report


@pytest.fixture
def ready(tmp_path, monkeypatch):
    root = tmp_path / 'registry'
    root.mkdir(mode=0o700)
    clock = SimpleNamespace(now=1_800_000_000)
    clock.time = lambda: clock.now
    for module in (inbox, menu):
        monkeypatch.setattr(module, 'time', clock)

    class Port:
        uploads = 0

        def upload(self, request):
            self.uploads += 1
            return Receipt(str(UUID(int=3)), 'queued')

        def report(self, mid, template):
            assert mid == str(UUID(int=3)) and template == 'tldr'
            return Report('ready', 'fixture')

    backend = Port()

    def reopen(owner='101'):
        return Bridge(root, UUID(int=4), owner, 'tldr',
                      lambda _: Principal('recap', owner, True, True),
                      lambda: Gate(True, True, True, True), backend)

    inbox.Inbox(reopen()).submit({}, 'test', '.wav', b'synthetic')
    return reopen, clock, backend


def rate_limit(seconds):
    payload = {'ok': False, 'error_code': 429}
    if seconds is not None:
        payload['parameters'] = {'retry_after': seconds}
    response = httpx.Response(429, json=payload, request=httpx.Request('POST', 'https://fixture.invalid'))
    response.raise_for_status()


@pytest.mark.parametrize('stage', ['brief', 'options'])
@pytest.mark.parametrize('seconds', [13, None])
def test_retry_exact_rejected_stage_after_restart(ready, stage, seconds):
    reopen, clock, backend = ready
    attempts, sent = [], []

    def bot(method, payload):
        assert method == 'sendMessage' and payload['chat_id'] == '101'
        leg = 'options' if 'reply_markup' in payload else 'brief'
        attempts.append(leg)
        if leg == stage and attempts.count(leg) == 1:
            rate_limit(seconds)
        sent.append(leg)

    menu.deliver_pending(reopen(), bot)
    initial = ['brief'] if stage == 'brief' else ['brief', 'options']
    assert attempts == initial
    clock.now += (seconds or 30) - 1
    menu.deliver_pending(reopen(), bot)
    clock.now += 1
    menu.deliver_pending(reopen('202'), bot)
    assert attempts == initial
    menu.deliver_pending(reopen(), bot)
    menu.deliver_pending(reopen(), bot)
    assert sent == ['brief', 'options']
    assert attempts.count(stage) == 2 and len(attempts) == 3
    assert backend.uploads == 1


@pytest.mark.parametrize('stage', ['brief', 'options'])
def test_timeout_during_rate_limit_retry_stops_automatic_delivery(ready, stage):
    reopen, clock, backend = ready
    attempts = []

    def bot(method, payload):
        leg = 'options' if 'reply_markup' in payload else 'brief'
        attempts.append(leg)
        if leg == stage:
            if attempts.count(leg) == 1:
                rate_limit(5)
            raise httpx.ReadTimeout('synthetic')

    menu.deliver_pending(reopen(), bot)
    clock.now += 5
    menu.deliver_pending(reopen(), bot)
    clock.now += 3600
    menu.deliver_pending(reopen(), bot)
    assert attempts == (['brief', 'brief'] if stage == 'brief' else ['brief', 'options', 'options'])
    assert backend.uploads == 1
