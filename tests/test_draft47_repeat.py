import pytest

from app.draft47 import draft, format_draft, outline
from app.draft47.evidence import locate

Q = "Подготовьте проект учебного плана к среде"


def turns(*texts):
    return [dict(start=i * 4, end=i * 4 + 3, text=t) for i, t in enumerate(texts)]


@pytest.mark.parametrize("n", [0, -1, True, 2, 4, 1.0, None])
def test_no_guess(n):
    assert locate(turns(Q, "Другая тема", Q), Q, n)["status"] == "ambiguous"


def test_repeated_restrictions():
    assert locate(turns(Q, Q + ". " + Q), Q, 2)["status"] == "ambiguous"
    assert locate(turns(Q, "Подготовьте проект", "учебного плана к среде"), Q, 2)[
        "status"
    ] == "ambiguous"
    rows = turns(Q, Q)
    rows[1]["end"] = 65
    assert locate(rows, Q, 2)["status"] == "long"
    assert locate(rows, "проект учебного", 1)["status"] == "short"
    assert locate(turns("Введение", Q), Q, 1)["status"] == "moved"


def test_repeat_is_flagged_and_stays_draft():
    rows = turns(Q, "Перерыв", Q)
    task = dict(s=3, quote=Q, text=Q, basis="request", owner="", due="")
    raw = dict(insufficient=False, tasks=[task], decisions=[], notes=[], summary=[])
    result = draft(rows, raw)
    assert result["tasks"][0]["approved"] is False
    full, actions, sections = format_draft(rows, result)
    assert len(actions) == 1 and actions[0]["source_seconds"] == 8
    assert actions[0]["owner"] is None and actions[0]["evidence"] == Q
    for report in (full, sections["action_items"]):
        assert "[#3]" in report and "цитата повторяется" in report
    details = dict(chapters=[dict(s=1, title="План", text="Проект")], meanings=[task, task])
    text = outline.render(rows, details)["key_meanings"]
    assert text.count(Q) == 2 and "00:00:08" in text and "сверьте время" in text
    task["s"] = 2
    with pytest.raises(ValueError, match="unsupported_insights"):
        outline.render(rows, details)
    assert not draft(rows, raw)["tasks"]
