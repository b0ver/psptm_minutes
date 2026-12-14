import math

import pytest

from integrations.telemost.known_empty import KnownEmpty


def sample(seconds, status='only_bot'):
    return {'version':1,'status':status,'seconds':seconds}


def advance(rule, start, end, origin=0):
    result=False
    for at in range(start,end+1): result=rule.observe(sample(at-origin),at)
    return result


def test_requires_full_120_seconds_on_both_independent_clocks():
    rule=KnownEmpty()
    assert not advance(rule,0,119)
    assert rule.observe(sample(120),120)
    assert not KnownEmpty().observe(sample(999),500)  # Old DOM interval alone is insufficient.


@pytest.mark.parametrize('evidence',[None,{},sample(0,'occupied'),sample(0,'unknown'),
    sample(-1),sample(math.inf),sample(math.nan),sample(True),{'version':True,'status':'only_bot','seconds':120}])
def test_unknown_or_person_return_resets_not_pauses(evidence):
    rule=KnownEmpty();assert not advance(rule,0,119)
    assert not rule.observe(evidence,120)
    assert not advance(rule,121,240,121)
    assert rule.observe(sample(120),241)


def test_short_return_between_python_polls_resets_dom_clock():
    rule=KnownEmpty();assert not advance(rule,0,119)
    assert not rule.observe(sample(0),120)
    assert not advance(rule,121,239,120)
    assert rule.observe(sample(120),240)


def test_ui_request_gap_clock_reversal_and_explicit_outage_reset():
    rule=KnownEmpty();advance(rule,0,119)
    assert not rule.observe(sample(240),240)
    assert not advance(rule,241,359)
    assert rule.observe(sample(360),360)
    assert not rule.observe(sample(400),1)
    rule.reset()
    assert not rule.observe(sample(500),500)


@pytest.mark.parametrize('setting',[None,'0','false','true','yes','', '1'])
def test_service_auto_leave_requires_explicit_opt_in(monkeypatch,setting):
    from integrations.telemost.service import known_empty_enabled
    if setting is None:monkeypatch.delenv('MINUTES_KNOWN_EMPTY_ENABLED',raising=False)
    else:monkeypatch.setenv('MINUTES_KNOWN_EMPTY_ENABLED',setting)
    assert known_empty_enabled() is (setting=='1')


def test_calendar_early_arrival_never_counts_as_departure():
    from integrations.telemost.known_empty import Departure
    rule=Departure(KnownEmpty(),True)
    for at in range(500):
        assert not rule.observe(sample(at),at)
    assert not rule.seen_other and rule.seconds==0
    assert not rule.observe(sample(0,'occupied'),500)
    for at in range(501,621):
        assert not rule.observe(sample(at-501),at)
    assert rule.observe(sample(120),621)
    assert rule.snapshot()['auto_leave_due']


def test_shadow_mode_observes_without_leaving():
    from integrations.telemost.known_empty import Departure
    rule=Departure(KnownEmpty(),False)
    rule.observe(sample(0,'occupied'),0)
    for at in range(1,124):
        assert not rule.observe(sample(at-1),at)
    assert rule.due and not rule.enabled


@pytest.mark.parametrize('interruption',[None,{},sample(0,'occupied'),sample(0,'unknown'),sample(0)])
def test_departure_requires_new_continuous_interval(interruption):
    from integrations.telemost.known_empty import Departure
    rule=Departure(KnownEmpty(),True)
    rule.observe(sample(0,'occupied'),0)
    for at in range(1,121):
        assert not rule.observe(sample(at-1),at)
    assert not rule.observe(interruption,121)
    for at in range(122,242):
        assert not rule.observe(sample(at-122),at)
    assert rule.observe(sample(120),242)
