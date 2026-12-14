"""No model, GPU, private input or external services."""

import wave
from types import SimpleNamespace

import numpy as np
import pytest

from app import long_audio as long
from app import worker
from app.ai import ProcessingError
from app.media import RATE


def write_wav(path, pcm):
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", "none"))
        w.writeframes(pcm.tobytes())


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(long, "WINDOW", 4 * RATE)
    monkeypatch.setattr(long, "SEARCH", 2 * RATE)
    monkeypatch.setattr(long, "MAX_SAMPLES", 12 * RATE)


def test_seams_preserve_every_sample(small, tmp_path):
    pcm = np.zeros(12 * RATE, dtype=np.int16)
    pcm[::RATE] = 1700
    path = tmp_path / "test.wav"
    write_wav(path, pcm)
    pieces = []
    total = 0
    for offset, audio in long.windows(path):
        assert offset == total and 0 < len(audio) <= 4 * RATE
        pieces.append(audio)
        total += len(audio)
    assert len(pieces) > 2
    np.testing.assert_array_equal(np.concatenate(pieces) * 32768, pcm)


@pytest.mark.parametrize(
    "size,value,code",
    [
        (12 * RATE + 1, 0, "recording_exceeds_six_hours"),
        (5 * RATE, -32768, "recording_no_safe_split"),
    ],
)
def test_preflight_before_model(small, tmp_path, size, value, code):
    path = tmp_path / "test.wav"
    write_wav(path, np.full(size, value, dtype=np.int16))
    with pytest.raises(ProcessingError, match=code):
        long.transcribe_long(path, lambda: pytest.fail("model loaded"), lambda m: None)


def test_long_audio_worker_opt_in(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.wav"
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", "none"))
        for _ in range(139):
            w.writeframesraw(bytes(60 * RATE * 2))
    lengths = []
    released = []

    class Model:
        def transcribe(self, audio, **kwargs):
            lengths.append(len(audio))
            return [SimpleNamespace(start=0.1, end=0.2, text="marker")], None

    monkeypatch.setattr(worker, "create_model", Model)
    monkeypatch.setattr(worker, "release_model", released.append)
    monkeypatch.delenv("MINUTES_LONG_STT", raising=False)
    with pytest.raises(ProcessingError, match="recording_exceeds_two_hours"):
        worker.transcribe(path)
    assert not lengths
    monkeypatch.setenv("MINUTES_LONG_STT", "1")
    rows = worker.transcribe(path)
    assert len(released) == 1 and len(rows) == len(lengths) == 7
    assert max(lengths) <= 1200 * RATE and sum(lengths) == 139 * 60 * RATE
    for i, row in enumerate(rows):
        assert row["start"] == sum(lengths[:i]) / RATE + 0.1
        assert row["end"] == sum(lengths[:i]) / RATE + 0.2


@pytest.mark.parametrize(
    "start,end", [(1, 0), (-1, 1), (0, float("inf")), (float("nan"), 1), (0, 20)]
)
def test_bad_second_piece_never_returns_partial(small, tmp_path, start, end):
    path = tmp_path / "test.wav"
    write_wav(path, np.zeros(6 * RATE, dtype=np.int16))
    calls = []
    released = []

    class Model:
        def transcribe(self, audio, **kwargs):
            calls.append(1)
            a, b = (0, 1) if len(calls) == 1 else (start, end)
            return [SimpleNamespace(start=a, end=b, text="marker")], None

    with pytest.raises(ProcessingError, match="invalid_segment_time"):
        long.transcribe_long(path, Model, released.append)
    assert len(released) == 1 and len(calls) == 2
