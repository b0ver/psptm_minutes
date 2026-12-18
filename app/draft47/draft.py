"""Local draft adapter. No network, persistence, approval or delivery."""

import re

from .evidence import locate


def draft(segments, result):
    if type(result.get("insufficient")) is not bool:
        raise ValueError("invalid_flag")
    keys = ("summary", "decisions", "tasks", "notes")
    for key in keys:
        if not isinstance(result.get(key), list):
            raise TypeError("missing_section")
        for r in result[key]:
            if (
                not isinstance(r, dict)
                or type(r.get("s")) is not int
                or not 1 <= r["s"] <= len(segments)
                or not isinstance(r.get("text"), str)
                or not r["text"].strip()
            ):
                raise ValueError("invalid_item")
    out = {
        "status": "draft",
        "approved": False,
        "summary": [],
        "decisions": [],
        "tasks": [],
        "notes": [],
        "review": [],
    }
    if result["insufficient"]:
        if any(result[k] for k in ("tasks", "decisions", "notes")):
            raise ValueError("conflicting_empty")
        out["status"] = "insufficient"
        return out
    for n, r in enumerate(result["summary"]):
        if (
            n == 0
            and len(r["text"]) <= 350
            and not re.search(
                r"[\u3400-\u9fff]|решили|согласован|договорились|назначен", r["text"], re.IGNORECASE
            )
        ):
            out["summary"].append({"text": r["text"], "s": r["s"], "approved": False})
        else:
            out["review"].append(
                {
                    "kind": "summary",
                    "text": r["text"],
                    "s": r["s"],
                    "reason": "check_conclusion",
                    "approved": False,
                }
            )
    for r in result["notes"]:
        out["notes"].append({"text": r["text"], "s": r["s"], "approved": False})
    previous = None
    for key in ("decisions", "tasks"):
        for r in result[key]:
            q = r.get("quote", "")
            link = locate(segments, q, r["s"])
            row = {"text": r["text"], "s": r["s"], "source": link, "approved": False}
            reason = None
            if link["status"] not in ("same", "moved"):
                reason = "check_source"
            else:
                row["s"] = link["first"]
                row["evidence"] = q
                if key == "decisions":
                    accepted = r.get("accepted")
                    if (
                        not isinstance(accepted, str)
                        or not accepted.strip()
                        or accepted not in q
                        or not re.search(
                            r"\b(решили|согласовали|утверждаем|договорились|принимаем|фиксируем|утвердили|выбрали|оставляем|оставили|решено|фокусируемся на|не будем менять|не берем|не берём)\b",
                            accepted,
                            re.IGNORECASE,
                        )
                    ):
                        reason = "check_acceptance"
                    elif re.search(
                        r"\b(я бы|можно было бы|предлагаю|не решили|надо бы|рекомендую)\b",
                        q,
                        re.IGNORECASE,
                    ):
                        reason = "check_modality"
                else:
                    row.update(owner=None, due=None, basis=r.get("basis"), suggestions={})
                    if row["basis"] not in ("promise", "assigned", "request"):
                        reason = "check_commitment"
                    for field in ("owner", "due"):
                        value = r.get(field)
                        if not isinstance(value, str):
                            raise TypeError("invalid_field")
                        value = value.strip()
                        if value and re.search(
                            r"(?<!\w)" + re.escape(value) + r"(?!\w)", q, re.IGNORECASE
                        ):
                            row["suggestions"][field] = value
            if reason:
                out["review"].append(dict(row, kind=key, reason=reason))
            else:
                if key == "tasks":
                    # One request immediately acknowledged in the next turn. Preserve
                    # the original source and never merge conflicting names or dates.
                    if previous is not None:
                        prev, original = previous
                        if (
                            row["text"] == prev["text"]
                            and r["due"] == original["due"]
                            and (not r["owner"] or r["owner"] == original["owner"])
                            and prev["basis"] == "request"
                            and row["basis"] == "promise"
                            and row["s"] == prev["s"] + 1
                            and -0.5
                            <= segments[row["s"] - 1]["start"] - segments[prev["s"] - 1]["end"]
                            <= 2
                            and prev["source"]["last"] == prev["s"]
                            and row["source"]["last"] == row["s"]
                        ):
                            prev["basis"] = "promise"
                            prev["evidence"] = " ".join(
                                segments[j]["text"] for j in (prev["s"] - 1, row["s"] - 1)
                            )
                            if row["source"].get("repeated"):
                                prev["source"]["repeated"] = True
                            prev["source"]["last"] = row["s"]
                            previous = None
                            continue
                        if row == prev and r == original:
                            continue
                    previous = row, r
                out[key].append(row)
    if not out["summary"]:
        out["status"] = "review"
    return out
