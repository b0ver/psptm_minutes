"""Shared presentation and ranking. Safe to import in the DB-less Recap gateway."""
import json
from pathlib import Path
import re

_CATALOG = json.loads((Path(__file__).resolve().parents[1] / "config/meeting_kit/templates.json").read_text())
_START = ("meeting_notes", "action_items", "protocol", "key_meanings", "chapters", "followup_email")


def report_names() -> dict[str, str]:
    return {key: item["name"] for key, item in _CATALOG.items() if key != "tldr"}


def suggestions(counts: dict[str, int]) -> list[str]:
    """One explicit vote per owner, meeting and template. Stable cold-start tie order."""
    order = list(dict.fromkeys((*_START, *report_names())))
    votes = {key: max(counts.get(key, 0), 0) for key in order}
    size = max(4, 6 - sum(votes.values()) // 2)
    return sorted(order, key=lambda key: -votes[key])[:size]


def brief(text: str, *, partial=False) -> str:
    """Plain text only. Never infer decisions or owners from unstructured content."""
    lines = ["Краткий итог · Черновик"]
    if partial:
        lines.append("Неполная запись. Итог относится только к сохраненной части.")
    body = re.sub(r"(?m)^[ \t]*#{1,6}\s+", "", text.strip()).replace("**", "").strip()
    if not body:
        raise ValueError("empty_summary")
    if len(body) > 650:
        end = max((body.rfind(mark, 0, 620) for mark in (". ", "! ", "? ", "\n")))
        body = (body[:end + 1].rstrip() if end > 200 else body[:615].rsplit(" ", 1)[0] + "…")
        body += "\nЭто фрагмент. Полный текст доступен в файле."
    return "\n\n".join([*lines, body, "Поручения требуют подтверждения человеком."])
