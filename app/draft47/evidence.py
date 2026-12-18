import bisect
import re


def locate(t, q, n):
    if not isinstance(q, str) or len(q.split()) < 3:
        return {"status": "short"}

    def norm(s):
        return s.lower().replace("ё", "е")

    text = ""
    offsets = []
    for s in t:
        offsets.append(len(text))
        text += norm(s["text"]) + " "
    rx = r"(?<!\w)" + r"\s+".join(re.escape(norm(w)) for w in q.split()) + r"(?!\w)"
    match = list(re.finditer(rx, text))
    if not match:
        return {"status": "missing"}
    repeated = len(match) > 1
    if repeated:
        # A supplied turn may disambiguate a quote, never a global first hit.
        if type(n) is not int or not 1 <= n <= len(t):
            return {"status": "ambiguous"}
        start = offsets[n - 1]
        end = start + len(norm(t[n - 1]["text"]))
        match = [h for h in match if start <= h.start() and h.end() <= end]
        if len(match) != 1:
            return {"status": "ambiguous"}
    h = match[0]
    a = bisect.bisect_right(offsets, h.start()) - 1
    b = bisect.bisect_right(offsets, h.end() - 1) - 1
    if b - a >= 8 or t[b]["end"] - t[a]["start"] > 60:
        return {"status": "long"}
    if any(not -0.5 <= t[j]["start"] - t[j - 1]["end"] <= 2 for j in range(a + 1, b + 1)):
        return {"status": "gap"}
    if repeated:
        return {"status": "same", "first": n, "last": n, "repeated": True}
    return {"status": "same" if a + 1 == n else "moved", "first": a + 1, "last": b + 1}
