"""Bounded fallback for an over-limit recording. No new files or queue entries."""

from contextlib import closing
from math import isfinite

import numpy as np

from app.ai import ProcessingError
from app.media import RATE, pcm_frames

MAX_SAMPLES = 6 * 3600 * RATE
WINDOW = 20 * 60 * RATE
SEARCH = 60 * RATE
QUIET = RATE * 2 // 5


def _boundary(buffer):
    # Stay away from the last second to avoid a sub-second trailing window.
    end = WINDOW - RATE
    region = buffer[end - SEARCH : end].reshape(-1, QUIET)
    # Convert before abs: abs(int16(-32768)) would otherwise wrap.
    quiet = np.flatnonzero(np.max(np.abs(region.astype(np.int32)), axis=1) <= 128)
    if not len(quiet):
        raise ProcessingError("recording_no_safe_split")
    return end - SEARCH + int(quiet[-1]) * QUIET + QUIET // 2


def windows(path):
    buffer = np.empty(WINDOW, dtype=np.int16)
    used = offset = 0
    with closing(pcm_frames(path, MAX_SAMPLES, "recording_exceeds_six_hours")) as frames:
        for frame in frames:
            while frame.size:
                if used == WINDOW:
                    cut = _boundary(buffer)
                    yield offset, buffer[:cut].astype(np.float32) / 32768
                    buffer[: used - cut] = buffer[cut:used]
                    used -= cut
                    offset += cut
                count = min(WINDOW - used, frame.size)
                buffer[used : used + count] = frame[:count]
                used += count
                frame = frame[count:]
        if used:
            yield offset, buffer[:used].astype(np.float32) / 32768


def transcribe_long(path, create_model, release_model):
    # Reject oversized input and unsafe seams before allocating the model.
    plan = [(offset, len(audio)) for offset, audio in windows(path)]
    if not plan:
        raise ProcessingError("empty_recording")
    result = []
    model = create_model()
    try:
        with closing(windows(path)) as chunks:
            for expected, (offset, audio) in zip(plan, chunks, strict=True):
                if expected != (offset, len(audio)):
                    raise ProcessingError("recording_split_changed")
                segments, _ = model.transcribe(audio, language="ru", beam_size=5, vad_filter=True)
                for segment in segments:
                    if not segment.text.strip():
                        continue
                    start, end = segment.start, segment.end
                    if not (
                        isfinite(start) and isfinite(end) and 0 <= start <= end <= len(audio) / RATE
                    ):
                        raise ProcessingError("invalid_segment_time")
                    absolute_start = offset / RATE + start
                    if result and absolute_start < result[-1]["start"]:
                        raise ProcessingError("invalid_segment_order")
                    result.append(
                        {
                            "start": absolute_start,
                            "end": offset / RATE + end,
                            "text": segment.text.strip(),
                        }
                    )
    finally:
        release_model(model)
    return result
