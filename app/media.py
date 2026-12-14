"""Decode local media without allowing FFmpeg network protocols."""

from itertools import chain
from pathlib import Path

import av
import numpy as np

from app.ai import ProcessingError

RATE = 16000


def pcm_frames(path: Path, limit: int, code: str):
    samples = 0
    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    try:
        with av.open(str(path), options={"protocol_whitelist": "file,pipe"}) as container:
            if not container.streams.audio:
                raise ProcessingError("recording_has_no_audio")
            for frame in chain(container.decode(audio=0), (None,)):
                for resampled in resampler.resample(frame):
                    arr = resampled.to_ndarray().flatten()
                    samples += arr.size
                    if samples > limit:
                        raise ProcessingError(code)
                    if arr.size:
                        yield arr
    except av.error.FFmpegError:
        raise ProcessingError("recording_decode_failed") from None
    if not samples:
        raise ProcessingError("empty_recording")


def decode_local(path: Path):
    frames = list(pcm_frames(path, 2 * 3600 * RATE, "recording_exceeds_two_hours"))
    return np.concatenate(frames).astype(np.float32) / 32768.0
