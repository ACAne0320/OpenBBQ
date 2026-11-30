from __future__ import annotations

from collections.abc import Sized
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from openbbq.core.asr import whispercpp
from openbbq.core.asr.whispercpp import WhisperCppBackend
from openbbq.core.asr.whispercpp import _segment_words, _to_segments, _vad_chunk_start
from openbbq.core.asr.whispercpp_vad import SpeechRegion


class Native:
    # " wor" + "ld" exercises sub-word merging; "," exercises punctuation
    # attaching to the preceding word; "[_BEG_]" is a skipped special token.
    _TEXT = ["[_BEG_]", " Hello", ",", " wor", "ld"]
    _DATA = [
        SimpleNamespace(t0=0, t1=0, p=0.5),
        SimpleNamespace(t0=12, t1=34, p=0.9),
        SimpleNamespace(t0=34, t1=40, p=0.8),
        SimpleNamespace(t0=40, t1=70, p=0.7),
        SimpleNamespace(t0=70, t1=88, p=0.6),
    ]

    def whisper_full_n_tokens(self, ctx: object, segment: int) -> int:
        return len(self._TEXT)

    def whisper_full_get_token_text(self, ctx: object, segment: int, token: int) -> str:
        return self._TEXT[token]

    def whisper_full_get_token_data(self, ctx: object, segment: int, token: int) -> object:
        return self._DATA[token]


def test_adapter_merges_tokens_into_words_from_centiseconds() -> None:
    words = _segment_words(object(), Native(), 0)
    segments = _to_segments(
        [SimpleNamespace(t0=10, t1=90, text=" Hello, world ")],
        [words],
    )

    assert segments[0].start == 0.1
    assert segments[0].end == 0.9
    assert segments[0].text == "Hello, world"
    # sub-words merged, punctuation attached, leading space dropped
    assert [w.word for w in segments[0].words or []] == ["Hello,", "world"]
    hello = (segments[0].words or [])[0]
    assert (hello.start, hello.end, hello.prob) == (0.12, 0.4, 0.9)
    world = (segments[0].words or [])[1]
    assert (world.start, world.end, world.prob) == (0.4, 0.88, 0.7)


class ByteFallbackNative:
    _TEXT = [b"[_BEG_]", "这是".encode(), b"\xe4\xb8", b"\xad", "文".encode(), " OK".encode()]
    _DATA = [
        SimpleNamespace(t0=0, t1=0, p=0.5),
        SimpleNamespace(t0=10, t1=30, p=0.9),
        SimpleNamespace(t0=30, t1=40, p=0.8),
        SimpleNamespace(t0=40, t1=50, p=0.7),
        SimpleNamespace(t0=50, t1=60, p=0.6),
        SimpleNamespace(t0=60, t1=80, p=0.5),
    ]

    def whisper_full_n_tokens(self, ctx: object, segment: int) -> int:
        return len(self._TEXT)

    def whisper_full_get_token_text(self, ctx: object, segment: int, token: int) -> bytes:
        return self._TEXT[token]

    def whisper_full_get_token_data(self, ctx: object, segment: int, token: int) -> object:
        return self._DATA[token]


def test_adapter_joins_byte_fallback_tokens_before_decoding() -> None:
    words = _segment_words(object(), ByteFallbackNative(), 0) or []

    assert [(w.word, w.start, w.end, w.prob) for w in words] == [
        ("这是中文", 0.1, 0.6, 0.9),
        ("OK", 0.6, 0.8, 0.5),
    ]


class StrictDecodingNative(Native):
    def whisper_full_get_token_text(self, ctx: object, segment: int, token: int) -> str:
        if token == 2:
            raise UnicodeDecodeError("utf-8", b"\xe4\xb8", 0, 2, "unexpected end of data")
        return super().whisper_full_get_token_text(ctx, segment, token)


def test_adapter_falls_back_to_one_segment_word_when_tokens_cannot_be_decoded() -> None:
    words = _segment_words(object(), StrictDecodingNative(), 0)
    segments = _to_segments([SimpleNamespace(t0=10, t1=90, text=" 这是中文 ")], [words])

    assert [(w.word, w.start, w.end, w.prob) for w in segments[0].words or []] == [
        ("这是中文", 0.1, 0.9, None),
    ]


def test_vad_recall_looks_back_only_after_a_long_gap() -> None:
    previous = SpeechRegion(10.0, 12.0)

    assert _vad_chunk_start(SpeechRegion(14.9, 18.0), previous) == 14.9
    assert _vad_chunk_start(SpeechRegion(15.0, 18.0), previous) == 13.5
    assert _vad_chunk_start(SpeechRegion(15.0, 18.0), None) == 15.0


def test_transcribe_passes_cpu_context_to_pywhispercpp(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("OPENBBQ_HOME", str(tmp_path / "home"))
    model = tmp_path / "home" / "models" / "whisper.cpp" / "ggml-base.bin"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"fake")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"fake")

    seen: dict[str, object] = {}

    class Model:
        def __init__(self, path: str, **kwargs: object) -> None:
            seen["path"] = path
            seen["kwargs"] = kwargs
            self._ctx = object()

        def transcribe(self, _audio: str, **_kwargs: object) -> list[object]:
            return [SimpleNamespace(t0=0, t1=100, text="hello")]

    class Native:
        def whisper_full_n_segments(self, _ctx: object) -> int:
            return 1

        def whisper_full_n_tokens(self, _ctx: object, _segment: int) -> int:
            return 0

    monkeypatch.setattr(whispercpp, "_pywhispercpp", lambda: (Model, Native()))
    monkeypatch.setattr(whispercpp.media, "wav_duration", lambda _path: 1.0)

    result = WhisperCppBackend().transcribe(
        audio, model="base", language="en", use_gpu=False
    )

    assert result.language == "en"
    assert seen["path"] == str(model)
    assert seen["kwargs"] == {
        "print_progress": False,
        "redirect_whispercpp_logs_to": None,
        "context_params": {"use_gpu": False},
    }


def test_transcribe_resolves_and_passes_vad_model_to_pywhispercpp(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("OPENBBQ_HOME", str(home))
    model = home / "models" / "whisper.cpp" / "ggml-base.bin"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"fake")
    vad_model = home / "models" / "whisper.cpp-vad" / "ggml-silero-v6.2.0.bin"
    vad_model.parent.mkdir(parents=True)
    vad_model.write_bytes(b"fake")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"fake")

    calls: list[tuple[object, dict[str, object]]] = []

    class Model:
        def __init__(self, _path: str, **_kwargs: object) -> None:
            self._ctx = object()

        @staticmethod
        def _load_audio(_audio: str) -> list[float]:
            return [0.0] * (7 * 16_000)

        def transcribe(self, audio_chunk: object, **kwargs: object) -> list[object]:
            calls.append((audio_chunk, kwargs))
            return [SimpleNamespace(t0=10, t1=50, text=" hello")]

    class Native:
        def whisper_full_n_segments(self, _ctx: object) -> int:
            return 1

        def whisper_full_n_tokens(self, _ctx: object, _segment: int) -> int:
            return 1

        def whisper_full_get_token_text(
            self, _ctx: object, _segment: int, _token: int
        ) -> str:
            return " hello"

        def whisper_full_get_token_data(
            self, _ctx: object, _segment: int, _token: int
        ) -> object:
            return SimpleNamespace(t0=15, t1=40, p=0.9)

    monkeypatch.setattr(whispercpp, "_pywhispercpp", lambda: (Model, Native()))
    monkeypatch.setattr(whispercpp.media, "wav_duration", lambda _path: 7.0)
    monkeypatch.setattr(
        whispercpp.whispercpp_vad,
        "detect_speech_file",
        lambda _audio, _model: [
            SpeechRegion(1.0, 2.0),
            SpeechRegion(4.0, 5.0),
        ],
    )

    result = WhisperCppBackend().transcribe(
        audio,
        model="base",
        language="en",
        vad=True,
        vad_model="silero-v6.2.0",
    )

    assert [len(cast(Sized, chunk)) for chunk, _kwargs in calls] == [16_000, 16_000]
    assert all("vad" not in kwargs for _chunk, kwargs in calls)
    assert all("vad_model_path" not in kwargs for _chunk, kwargs in calls)
    assert [(segment.start, segment.end) for segment in result.segments] == [
        (1.1, 1.5),
        (4.1, 4.5),
    ]
    assert [segment.id for segment in result.segments] == [0, 1]
    assert [
        (word.start, word.end)
        for segment in result.segments
        for word in segment.words or []
    ] == [(1.15, 1.4), (4.15, 4.4)]


@pytest.mark.parametrize(
    ("name", "is_ggml"),
    [
        ("libggml.0.9.8.dylib", True),
        ("libggml.so", True),
        ("libggml-c28dfeb1.so.0.13.1", True),  # auditwheel
        ("ggml-2baff2768e83808aebfef26c4d759c7f.dll", True),  # delvewheel
        ("ggml.dll", True),
        ("libggml-base.0.9.8.dylib", False),
        ("ggml-cpu-e61657b2c0b4ea5236d60be97f6b709f.dll", False),
        ("ggml-vulkan.dll", False),
        ("libggml-cuda.so", False),
    ],
)
def test_ggml_library_name_matches_only_the_registry_library(name: str, is_ggml: bool) -> None:
    assert bool(whispercpp._GGML_LIBRARY.match(name)) is is_ggml


@pytest.mark.parametrize(
    ("name", "is_base"),
    [
        ("libggml-base.0.9.8.dylib", True),
        ("libggml-base-64073f84.so.0.13.1", True),  # auditwheel
        ("ggml-base-6d3a8d4460fb79a0f0b91c356c4cd6f3.dll", True),  # delvewheel
        ("ggml-2baff2768e83808aebfef26c4d759c7f.dll", False),
        ("ggml-cpu-e61657b2c0b4ea5236d60be97f6b709f.dll", False),
    ],
)
def test_ggml_base_library_name_matches_only_ggml_base(name: str, is_base: bool) -> None:
    assert bool(whispercpp._GGML_BASE_LIBRARY.match(name)) is is_base


class _Registry:
    def __init__(self, devices: list[tuple[bytes, bytes, int]]) -> None:
        self._devices = devices

    def ggml_backend_dev_count(self) -> int:
        return len(self._devices)

    def ggml_backend_dev_get(self, index: int) -> int:
        return index

    def ggml_backend_dev_name(self, device: int) -> bytes:
        return self._devices[device][0]

    def ggml_backend_dev_description(self, device: int) -> bytes:
        return self._devices[device][1]

    def ggml_backend_dev_type(self, device: int) -> int:
        return self._devices[device][2]


@pytest.mark.parametrize(
    ("devices", "expected"),
    [
        ([(b"CPU", b"AMD Ryzen 7", 0), (b"Vulkan0", b"NVIDIA GeForce RTX 4070", 1)], "Vulkan (NVIDIA GeForce RTX 4070)"),
        ([(b"Vulkan0", b"Intel(R) UHD Graphics", 2), (b"CPU", b"Intel", 0)], "Vulkan (Intel(R) UHD Graphics)"),
        ([(b"MTL0", b"Apple M5", 1), (b"BLAS", b"Accelerate", 3)], "Metal (Apple M5)"),
        ([(b"CPU", b"AMD Ryzen 7", 0)], None),
    ],
)
def test_gpu_device_reports_the_first_gpu_ggml_registered(
    monkeypatch: pytest.MonkeyPatch, devices: list[tuple[bytes, bytes, int]], expected: str | None
) -> None:
    monkeypatch.setattr(whispercpp, "_ggml_library", lambda: _Registry(devices))

    assert whispercpp._gpu_device() == expected
