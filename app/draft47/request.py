"""Pure request builder. Does not read data from services or send requests."""

import hashlib
import json
from pathlib import Path

base = Path(__file__).parent


def request(segments):
    settings = json.loads((base / "model.json").read_text())
    body = {
        k: settings[k] for k in ("temperature", "seed", "max_tokens", "stream", "response_format")
    }
    prompt = (base / "prompt.txt").read_bytes().decode("utf-8")
    if hashlib.sha256(prompt.encode()).hexdigest() != settings["prompt_sha256"]:
        raise ValueError("draft47_prompt_changed")
    lines = (
        json.dumps([i, item["text"]], ensure_ascii=False) for i, item in enumerate(segments, 1)
    )
    messages = [{"role": "user", "content": prompt + "\n".join(lines)}]
    # Match the lab serializer byte-for-byte, including field order.
    return {"messages": messages, **body}
