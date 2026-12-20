import contextlib
import dataclasses
import io
import json
import struct
import subprocess
import sys
import threading
import wave
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import live_asr


def _make_frame_with_amplitude(amplitude: int) -> bytes:
    return struct.pack(f"<{live_asr.FRAME_SAMPLE_COUNT}h", *([amplitude] * live_asr.FRAME_SAMPLE_COUNT))


def _make_silence_frame() -> bytes:
    return b"\x00\x00" * live_asr.FRAME_SAMPLE_COUNT


def _make_speech_frame(amplitude: int = 12000) -> bytes:
    return _make_frame_with_amplitude(amplitude)


def _feed_frames(segmenter: live_asr.UtteranceSegmenter, frames: list[bytes]) -> list[bytes]:
    emitted_utterances: list[bytes] = []
    for frame_pcm in frames:
        emitted_utterance_pcm = segmenter.feed_frame(frame_pcm)
        if emitted_utterance_pcm is not None:
            emitted_utterances.append(emitted_utterance_pcm)
    return emitted_utterances


class TestUtteranceSegmenter:
    def test_無音のあとに発話を出力しプリロールを含める(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(silence_timeout_ms=800, pre_roll_ms=300, min_utterance_ms=200)
        silence_frame = _make_silence_frame()
        speech_frame = _make_speech_frame()
        frames = [silence_frame] * 20 + [speech_frame] * 25 + [silence_frame] * 40
        emitted_utterances = _feed_frames(segmenter, frames)
        assert len(emitted_utterances) == 1
        utterance_pcm = emitted_utterances[0]
        pre_roll_pcm_bytes = 15 * live_asr.FRAME_PCM_BYTES
        assert len(utterance_pcm) == (15 + 25 + 40) * live_asr.FRAME_PCM_BYTES
        assert utterance_pcm[:pre_roll_pcm_bytes] == b"\x00\x00" * (15 * live_asr.FRAME_SAMPLE_COUNT)
        assert utterance_pcm[pre_roll_pcm_bytes : pre_roll_pcm_bytes + live_asr.FRAME_PCM_BYTES] == speech_frame

    def test_短すぎる発話は破棄する(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(silence_timeout_ms=800, pre_roll_ms=300, min_utterance_ms=200)
        silence_frame = _make_silence_frame()
        speech_frame = _make_speech_frame()
        frames = [silence_frame] * 20 + [speech_frame] * 5 + [silence_frame] * 40
        emitted_utterances = _feed_frames(segmenter, frames)
        assert emitted_utterances == []

    def test_pre_roll_msが0のとき最大発話長で打ち切り残りの発話を継続する(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(
            silence_timeout_ms=800,
            pre_roll_ms=0,
            min_utterance_ms=200,
            max_utterance_seconds=1.0,
        )
        silence_frame = _make_silence_frame()
        speech_frame = _make_speech_frame()
        emitted_at_max_utterance: list[bytes] = []
        for _ in range(50):
            emitted_utterance_pcm = segmenter.feed_frame(speech_frame)
            if emitted_utterance_pcm is not None:
                emitted_at_max_utterance.append(emitted_utterance_pcm)
        assert len(emitted_at_max_utterance) == 1
        assert len(emitted_at_max_utterance[0]) == 50 * live_asr.FRAME_PCM_BYTES
        remaining_utterances = _feed_frames(segmenter, [speech_frame] * 25 + [silence_frame] * 40)
        assert len(remaining_utterances) == 1
        assert len(remaining_utterances[0]) == 50 * live_asr.FRAME_PCM_BYTES
        assert remaining_utterances[0][: 25 * live_asr.FRAME_PCM_BYTES] == speech_frame * 25

    def test_最大長で打ち切ってもプリロールが前の発話末尾を繰り返さない(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(
            silence_timeout_ms=800,
            pre_roll_ms=300,
            min_utterance_ms=200,
            max_utterance_seconds=1.0,
        )
        speech_frames = [_make_frame_with_amplitude(12000 + index * 100) for index in range(75)]
        first_utterances = _feed_frames(segmenter, speech_frames[:50])
        assert len(first_utterances) == 1
        assert first_utterances[0] == b"".join(speech_frames[:50])
        silence_frame = _make_silence_frame()
        second_utterances = _feed_frames(segmenter, speech_frames[50:] + [silence_frame] * 40)
        assert len(second_utterances) == 1
        assert second_utterances[0] == b"".join(speech_frames[50:]) + silence_frame * 25

    def test_無音タイムアウトがプリロールより短くても前の発話を繰り返さない(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(
            silence_timeout_ms=200,
            pre_roll_ms=600,
            min_utterance_ms=200,
        )
        first_speech_frames = [_make_frame_with_amplitude(12000 + index * 100) for index in range(20)]
        intervening_silence_frames = [_make_frame_with_amplitude(100 + index * 10) for index in range(5)]
        second_speech_frames = [_make_frame_with_amplitude(15000 + index * 100) for index in range(20)]
        first_utterances = _feed_frames(
            segmenter, first_speech_frames + intervening_silence_frames[:1] + [_make_silence_frame()] * 9
        )
        assert len(first_utterances) == 1
        second_utterances = _feed_frames(
            segmenter, intervening_silence_frames[1:] + second_speech_frames + [_make_silence_frame()] * 10
        )
        assert len(second_utterances) == 1
        expected_second_utterance = (
            b"".join(intervening_silence_frames[1:]) + b"".join(second_speech_frames) + _make_silence_frame() * 10
        )
        assert second_utterances[0] == expected_second_utterance

    def test_プリロールは発話直前の直近フレームそのものである(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(silence_timeout_ms=800, pre_roll_ms=300, min_utterance_ms=200)
        silence_frames = [_make_frame_with_amplitude(100 + index * 10) for index in range(20)]
        speech_frame = _make_speech_frame()
        emitted_utterances = _feed_frames(
            segmenter, silence_frames + [speech_frame] * 20 + [_make_silence_frame()] * 40
        )
        assert len(emitted_utterances) == 1
        pre_roll_frame_count = 15
        expected_pre_roll_pcm = b"".join(silence_frames[-pre_roll_frame_count:])
        assert emitted_utterances[0][: pre_roll_frame_count * live_asr.FRAME_PCM_BYTES] == expected_pre_roll_pcm
        assert (
            emitted_utterances[0][
                pre_roll_frame_count * live_asr.FRAME_PCM_BYTES : (pre_roll_frame_count + 1) * live_asr.FRAME_PCM_BYTES
            ]
            == speech_frame
        )

    def test_発話内のポーズでは発話を分割しない(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(silence_timeout_ms=800, pre_roll_ms=300, min_utterance_ms=200)
        silence_frame = _make_silence_frame()
        speech_frame = _make_speech_frame()
        emitted_during_pause = _feed_frames(segmenter, [speech_frame] * 20 + [silence_frame] * 20)
        assert emitted_during_pause == []
        emitted_utterances = _feed_frames(segmenter, [speech_frame] * 20 + [silence_frame] * 40)
        assert len(emitted_utterances) == 1
        assert len(emitted_utterances[0]) == (20 + 20 + 20 + 40) * live_asr.FRAME_PCM_BYTES

    @pytest.mark.parametrize(("speech_frame_count", "expects_utterance"), ((9, False), (10, True)))
    def test_最小発話長の境界で採否が決まる(self, speech_frame_count: int, expects_utterance: bool) -> None:
        segmenter = live_asr.UtteranceSegmenter(silence_timeout_ms=800, pre_roll_ms=0, min_utterance_ms=200)
        frames = [_make_speech_frame()] * speech_frame_count + [_make_silence_frame()] * 40
        emitted_utterances = _feed_frames(segmenter, frames)
        assert len(emitted_utterances) == (1 if expects_utterance else 0)

    @pytest.mark.parametrize("frame_byte_count", (live_asr.FRAME_PCM_BYTES - 1, live_asr.FRAME_PCM_BYTES + 1))
    def test_feed_frameは640バイト以外のフレームを拒否する(self, frame_byte_count: int) -> None:
        segmenter = live_asr.UtteranceSegmenter()
        with pytest.raises(ValueError):
            segmenter.feed_frame(b"\x00" * frame_byte_count)

    @pytest.mark.parametrize(("amplitude", "expects_utterance"), ((655, False), (656, True)))
    def test_既定の閾値の上下で発話判定が切り替わる(
        self, amplitude: int, expects_utterance: bool
    ) -> None:
        segmenter = live_asr.UtteranceSegmenter()
        _feed_frames(segmenter, [_make_frame_with_amplitude(amplitude)] * 20)
        flushed_utterance_pcm = segmenter.flush()
        if expects_utterance:
            assert flushed_utterance_pcm is not None
            assert len(flushed_utterance_pcm) == 20 * live_asr.FRAME_PCM_BYTES
        else:
            assert flushed_utterance_pcm is None

    @pytest.mark.parametrize(
        "invalid_parameters",
        (
            pytest.param({"threshold_rms": 0.0}, id="threshold_rmsが0"),
            pytest.param({"threshold_rms": -0.1}, id="threshold_rmsが負"),
            pytest.param({"threshold_rms": 1.1}, id="threshold_rmsが1より大きい"),
            pytest.param({"threshold_rms": float("nan")}, id="threshold_rmsがnan"),
            pytest.param({"silence_timeout_ms": 0}, id="silence_timeout_msが0"),
            pytest.param({"silence_timeout_ms": -1}, id="silence_timeout_msが負"),
            pytest.param({"pre_roll_ms": -1}, id="pre_roll_msが負"),
            pytest.param({"min_utterance_ms": -1}, id="min_utterance_msが負"),
            pytest.param({"max_utterance_seconds": 0.0}, id="max_utterance_secondsが0"),
            pytest.param({"max_utterance_seconds": -1.0}, id="max_utterance_secondsが負"),
            pytest.param({"max_utterance_seconds": float("nan")}, id="max_utterance_secondsがnan"),
        ),
    )
    def test_コンストラクタは不正なパラメータを拒否する(self, invalid_parameters: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            live_asr.UtteranceSegmenter(**invalid_parameters)

    @pytest.mark.parametrize(
        "valid_parameters",
        (
            pytest.param({"threshold_rms": 1.0}, id="threshold_rmsが1"),
            pytest.param({"silence_timeout_ms": 1}, id="silence_timeout_msが1"),
            pytest.param({"pre_roll_ms": 0}, id="pre_roll_msが0"),
            pytest.param({"min_utterance_ms": 0}, id="min_utterance_msが0"),
            pytest.param({"max_utterance_seconds": 0.02}, id="max_utterance_secondsが小さい"),
        ),
    )
    def test_コンストラクタは境界値のパラメータを受け付ける(self, valid_parameters: dict[str, object]) -> None:
        live_asr.UtteranceSegmenter(**valid_parameters)

    def test_flushは末尾の発話を出力する(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(silence_timeout_ms=800, pre_roll_ms=300, min_utterance_ms=200)
        frames = [_make_silence_frame()] * 10 + [_make_speech_frame()] * 20
        emitted_utterances = _feed_frames(segmenter, frames)
        assert emitted_utterances == []
        flushed_utterance_pcm = segmenter.flush()
        assert flushed_utterance_pcm is not None
        assert len(flushed_utterance_pcm) == (10 + 20) * live_asr.FRAME_PCM_BYTES

    def test_flushは短すぎる末尾の発話を破棄する(self) -> None:
        segmenter = live_asr.UtteranceSegmenter(silence_timeout_ms=800, pre_roll_ms=0, min_utterance_ms=200)
        _feed_frames(segmenter, [_make_speech_frame()] * 5)
        assert segmenter.flush() is None

    def test_flushは待機中ならNoneを返す(self) -> None:
        segmenter = live_asr.UtteranceSegmenter()
        _feed_frames(segmenter, [_make_silence_frame()] * 10)
        assert segmenter.flush() is None


class TestActiveUtterance:
    def test_公開フィールドはframesだけである(self) -> None:
        assert [field.name for field in dataclasses.fields(live_asr.ActiveUtterance)] == ["frames"]

    def test_カウンタはフレームの種別から導出される(self) -> None:
        utterance = live_asr.ActiveUtterance(frames=[])
        utterance.add_frame(live_asr.Frame(pcm=b"speech", is_speech=True))
        utterance.add_frame(live_asr.Frame(pcm=b"silence", is_speech=False))
        utterance.add_frame(live_asr.Frame(pcm=b"silence", is_speech=False))
        assert utterance.speech_frame_count == 1
        assert utterance.trailing_silence_frame_count == 2


class TestBuildWavBytes:
    def test_期待どおりのパラメータでWAVバイト列を往復できる(self) -> None:
        utterance_pcm = _make_speech_frame() * 10
        wav_bytes = live_asr.build_wav_bytes(utterance_pcm)
        with wave.open(io.BytesIO(wav_bytes), "rb") as wav_reader:
            assert wav_reader.getnchannels() == 1
            assert wav_reader.getsampwidth() == 2
            assert wav_reader.getframerate() == 16000
            assert wav_reader.getnframes() == 10 * live_asr.FRAME_SAMPLE_COUNT
            assert wav_reader.readframes(10 * live_asr.FRAME_SAMPLE_COUNT) == utterance_pcm


class TestIterWavFrames:
    def test_非対応形式のWAVを拒否する(self, tmp_path: Path) -> None:
        wav_path = tmp_path / "unsupported.wav"
        with wave.open(str(wav_path), "wb") as wav_writer:
            wav_writer.setnchannels(1)
            wav_writer.setsampwidth(2)
            wav_writer.setframerate(44100)
            wav_writer.writeframes(_make_speech_frame() * 10)
        with pytest.raises(ValueError):
            list(live_asr.iter_wav_frames(wav_path))

    def test_末尾の不完全なフレームを破棄する(self, tmp_path: Path) -> None:
        wav_path = tmp_path / "partial.wav"
        full_frames_pcm = _make_speech_frame() * 2
        with wave.open(str(wav_path), "wb") as wav_writer:
            wav_writer.setnchannels(1)
            wav_writer.setsampwidth(2)
            wav_writer.setframerate(16000)
            wav_writer.writeframes(full_frames_pcm + b"\x00\x00" * 10)
        assert list(live_asr.iter_wav_frames(wav_path)) == [
            full_frames_pcm[: live_asr.FRAME_PCM_BYTES],
            full_frames_pcm[live_asr.FRAME_PCM_BYTES :],
        ]


class TestIterPwCatFrames:
    def test_pw_catの異常終了でOSErrorを送出する(self) -> None:
        pw_cat_like_process = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 100); sys.stdout.buffer.flush(); raise SystemExit(3)"],
            stdout=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        with pytest.raises(OSError) as raised_error:
            list(live_asr.iter_pw_cat_frames(pw_cat_like_process))
        assert "3" in str(raised_error.value)
        if pw_cat_like_process.stdout is not None:
            pw_cat_like_process.stdout.close()

    def test_pw_catの正常終了ではエラーなくフレームを返す(self) -> None:
        expected_pcm_bytes = b"x" * (2 * live_asr.FRAME_PCM_BYTES)
        pw_cat_like_process = subprocess.Popen(
            [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({expected_pcm_bytes!r}); sys.stdout.buffer.flush()"],
            stdout=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        frames = list(live_asr.iter_pw_cat_frames(pw_cat_like_process))
        assert b"".join(frames) == expected_pcm_bytes
        assert len(frames) == 2
        if pw_cat_like_process.stdout is not None:
            pw_cat_like_process.stdout.close()


class TestRunFrameLoop:
    def _make_two_utterance_frames(self) -> list[bytes]:
        single_utterance_frames = [_make_speech_frame()] * 20 + [_make_silence_frame()] * 40
        return single_utterance_frames * 2

    def test_連続モードでハンドラが失敗すると終了コード1を返す(self) -> None:
        segmenter = live_asr.UtteranceSegmenter()
        handled_utterance_count = 0

        def always_fail_handler(utterance_pcm: bytes) -> bool:
            nonlocal handled_utterance_count
            handled_utterance_count += 1
            return False

        exit_code = live_asr.run_frame_loop(
            self._make_two_utterance_frames(),
            segmenter,
            always_fail_handler,
            stop_after_first_utterance=False,
            is_verbose=False,
        )
        assert exit_code == live_asr.ExitCode.FAILURE
        assert exit_code == 1
        assert handled_utterance_count == 2

    def test_連続モードでハンドラが成功すると終了コード0を返す(self) -> None:
        segmenter = live_asr.UtteranceSegmenter()
        handled_utterance_count = 0

        def counting_handler(utterance_pcm: bytes) -> bool:
            nonlocal handled_utterance_count
            handled_utterance_count += 1
            return True

        exit_code = live_asr.run_frame_loop(
            self._make_two_utterance_frames(),
            segmenter,
            counting_handler,
            stop_after_first_utterance=False,
            is_verbose=False,
        )
        assert exit_code == live_asr.ExitCode.OK
        assert exit_code == 0
        assert handled_utterance_count == 2

    def test_flushが失敗しても終了コード1を返す(self) -> None:
        segmenter = live_asr.UtteranceSegmenter()
        frames = [_make_speech_frame()] * 20
        exit_code = live_asr.run_frame_loop(
            frames,
            segmenter,
            lambda utterance_pcm: False,
            stop_after_first_utterance=False,
            is_verbose=False,
        )
        assert exit_code == live_asr.ExitCode.FAILURE
        assert exit_code == 1

    def test_once指定時は最初の発話で停止する(self) -> None:
        segmenter = live_asr.UtteranceSegmenter()
        handled_utterances: list[bytes] = []

        def recording_handler(utterance_pcm: bytes) -> bool:
            handled_utterances.append(utterance_pcm)
            return True

        exit_code = live_asr.run_frame_loop(
            self._make_two_utterance_frames(),
            segmenter,
            recording_handler,
            stop_after_first_utterance=True,
            is_verbose=False,
        )
        assert exit_code == live_asr.ExitCode.OK
        assert exit_code == 0
        assert len(handled_utterances) == 1


class TestMainArguments:
    def test_max_utterance_secondsがAPI上限を超えると拒否される(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with pytest.raises(SystemExit) as raised_error:
                live_asr.main(["--max-utterance-seconds", "61"])
        assert raised_error.value.code == 2

    def test_silence_msが0なら拒否される(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with pytest.raises(SystemExit) as raised_error:
                live_asr.main(["--silence-ms", "0"])
        assert raised_error.value.code == 2

    def test_threshold_rmsが0なら拒否される(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with pytest.raises(SystemExit) as raised_error:
                live_asr.main(["--threshold-rms", "0"])
        assert raised_error.value.code == 2


class TestResolveApiKey:
    def test_環境変数はenvファイルより優先される(self, tmp_path: Path) -> None:
        env_file_path = tmp_path / ".env"
        env_file_path.write_text("export SARASHINA_API_KEY=file-key\n", encoding="utf-8")
        assert (
            live_asr.resolve_api_key(environ={"SARASHINA_API_KEY": "environ-key"}, env_file_path=env_file_path)
            == "environ-key"
        )

    def test_環境変数がなければenvファイルの値を使う(self, tmp_path: Path) -> None:
        env_file_path = tmp_path / ".env"
        env_file_path.write_text("export SARASHINA_API_KEY=file-key\n", encoding="utf-8")
        assert live_asr.resolve_api_key(environ={}, env_file_path=env_file_path) == "file-key"

    def test_envファイルがなければNoneを返す(self, tmp_path: Path) -> None:
        assert live_asr.resolve_api_key(environ={}, env_file_path=tmp_path / "missing.env") is None

    def test_envファイルは引用符付きの値を受け付ける(self, tmp_path: Path) -> None:
        env_file_path = tmp_path / ".env"
        env_file_path.write_text('SARASHINA_API_KEY="quoted-key"\n', encoding="utf-8")
        assert live_asr.resolve_api_key(environ={}, env_file_path=env_file_path) == "quoted-key"

    def test_envファイルは素の値を受け付ける(self, tmp_path: Path) -> None:
        env_file_path = tmp_path / ".env"
        env_file_path.write_text("SARASHINA_API_KEY=plain-key\n", encoding="utf-8")
        assert live_asr.resolve_api_key(environ={}, env_file_path=env_file_path) == "plain-key"

    @pytest.mark.parametrize(
        "env_file_content",
        (
            pytest.param("SARASHINA_API_KEY=\n", id="値が空"),
            pytest.param('SARASHINA_API_KEY="   "\n', id="値が空白のみ"),
        ),
    )
    def test_envファイルの値が空または空白のみならNoneを返す(self, tmp_path: Path, env_file_content: str) -> None:
        env_file_path = tmp_path / ".env"
        env_file_path.write_text(env_file_content, encoding="utf-8")
        assert live_asr.resolve_api_key(environ={}, env_file_path=env_file_path) is None

    def test_envファイルは変数を展開しない(self, tmp_path: Path) -> None:
        env_file_path = tmp_path / ".env"
        env_file_path.write_text("SARASHINA_API_KEY=${OTHER_KEY}\n", encoding="utf-8")
        assert (
            live_asr.resolve_api_key(environ={"OTHER_KEY": "expanded-key"}, env_file_path=env_file_path)
            == "${OTHER_KEY}"
        )


class TestTranscription:
    def test_parseはtextを取り出す(self) -> None:
        assert live_asr.Transcription.parse({"text": "こんにちは"}) == live_asr.Transcription(text="こんにちは")

    @pytest.mark.parametrize(
        "payload",
        (
            pytest.param([], id="dictでない"),
            pytest.param({"missing_text": True}, id="textがない"),
            pytest.param({"text": 123}, id="textが文字列でない"),
        ),
    )
    def test_parseは不正なペイロードを拒否する(self, payload: object) -> None:
        with pytest.raises(live_asr.AsrApiError):
            live_asr.Transcription.parse(payload)


class TestAsrClientSettings:
    def test_form_fieldsはkeywordsとbiasing_thresholdを条件付きで含める(self) -> None:
        settings = live_asr.AsrClientSettings(api_key="test-key", keywords=("テスト", "会議"), biasing_threshold=0.25)
        assert settings.form_fields() == {
            "model": "sarashina3.2-asr",
            "response_format": "json",
            "keywords": '["テスト", "会議"]',
            "biasing_threshold": "0.25",
        }
        assert live_asr.AsrClientSettings(api_key="test-key").form_fields() == {
            "model": "sarashina3.2-asr",
            "response_format": "json",
        }

    def test_reprはAPIキーを含まない(self) -> None:
        assert "secret-key" not in repr(live_asr.AsrClientSettings(api_key="secret-key"))

    @pytest.mark.parametrize(
        "invalid_parameters",
        (
            pytest.param({"timeout_seconds": 0}, id="timeout_secondsが0"),
            pytest.param({"timeout_seconds": -1}, id="timeout_secondsが負"),
            pytest.param({"timeout_seconds": float("nan")}, id="timeout_secondsがnan"),
            pytest.param({"max_retries": -1}, id="max_retriesが負"),
            pytest.param({"biasing_threshold": 0.0}, id="biasing_thresholdが0"),
            pytest.param({"biasing_threshold": 1.1}, id="biasing_thresholdが1より大きい"),
            pytest.param({"biasing_threshold": float("nan")}, id="biasing_thresholdがnan"),
        ),
    )
    def test_不正なパラメータを拒否する(self, invalid_parameters: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            live_asr.AsrClientSettings(api_key="test-key", **invalid_parameters)


class ScriptedAsrRequestHandler(BaseHTTPRequestHandler):
    captured_requests: list[dict[str, object]] = []
    response_status_code = 200
    response_body = b'{"text": "default"}'
    response_headers: dict[str, str] = {}
    queued_responses: list[tuple[int, bytes] | tuple[int, bytes, dict[str, str]]] = []
    connections_to_drop = 0

    def do_POST(self) -> None:
        request_body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        type(self).captured_requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "content_type": self.headers.get("Content-Type"),
                "body": request_body,
            }
        )
        if type(self).connections_to_drop > 0:
            type(self).connections_to_drop -= 1
            self.close_connection = True
            self.connection.close()
            return
        if type(self).queued_responses:
            queued_response = type(self).queued_responses.pop(0)
            status_code, response_body = queued_response[0], queued_response[1]
            response_headers = queued_response[2] if len(queued_response) > 2 else {}
        else:
            status_code, response_body = type(self).response_status_code, type(self).response_body
            response_headers = type(self).response_headers
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        for response_header_name, response_header_value in response_headers.items():
            self.send_header(response_header_name, response_header_value)
        self.end_headers()
        self.wfile.write(response_body)

    def log_message(self, format: str, *args: object) -> None:
        pass


class _ScriptedAsrServer(ThreadingHTTPServer):
    handler_errors: list[tuple[type[BaseException], BaseException]] = []

    def handle_error(self, request: object, client_address: object) -> None:
        _, server_error, _ = sys.exc_info()
        if isinstance(server_error, (BrokenPipeError, ConnectionResetError)):
            return
        type(self).handler_errors.append((type(server_error), server_error))


@pytest.fixture(scope="module")
def asr_base_url() -> Iterator[str]:
    _ScriptedAsrServer.handler_errors = []
    server = _ScriptedAsrServer(("127.0.0.1", 0), ScriptedAsrRequestHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    server_thread.join(timeout=5)
    assert not server_thread.is_alive()
    assert _ScriptedAsrServer.handler_errors == []


@pytest.fixture(autouse=True)
def reset_scripted_handler_state(asr_base_url: str) -> None:
    ScriptedAsrRequestHandler.captured_requests = []
    ScriptedAsrRequestHandler.response_status_code = 200
    ScriptedAsrRequestHandler.response_body = json.dumps({"text": "こんにちは"}).encode("utf-8")
    ScriptedAsrRequestHandler.response_headers = {}
    ScriptedAsrRequestHandler.queued_responses = []
    ScriptedAsrRequestHandler.connections_to_drop = 0


class TestSarashinaAsrClient:
    @pytest.fixture
    def make_client(self, asr_base_url: str) -> Iterator[Callable[..., live_asr.SarashinaAsrClient]]:
        created_clients: list[live_asr.SarashinaAsrClient] = []

        def _make_client(
            *,
            api_key: str = "test-key",
            base_url: str | None = None,
            keywords: list[str] | None = None,
            biasing_threshold: float | None = None,
            max_retries: int = 2,
        ) -> live_asr.SarashinaAsrClient:
            client = live_asr.SarashinaAsrClient(
                api_key,
                base_url=asr_base_url if base_url is None else base_url,
                keywords=keywords,
                biasing_threshold=biasing_threshold,
                timeout_seconds=5,
                max_retries=max_retries,
            )
            created_clients.append(client)
            return client

        yield _make_client
        for client in created_clients:
            client.close()

    def test_transcribe_pcmは認証ヘッダを送りtextを返す(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        client = make_client()
        transcription = client.transcribe_pcm(_make_speech_frame() * 10)
        assert transcription.text == "こんにちは"
        assert len(ScriptedAsrRequestHandler.captured_requests) == 1
        captured_request = ScriptedAsrRequestHandler.captured_requests[0]
        assert captured_request["path"] == "/v1/audio/transcriptions"
        assert captured_request["authorization"] == "Bearer test-key"
        request_body = captured_request["body"]
        assert isinstance(request_body, bytes)
        assert b'name="model"' in request_body
        assert b"sarashina3.2-asr" in request_body
        assert b'name="response_format"' in request_body
        assert b"json" in request_body
        assert b'filename="utterance.wav"' in request_body
        assert b"Content-Type: audio/wav" in request_body

    @pytest.mark.parametrize(
        ("keywords", "biasing_threshold", "expects_keywords", "expects_biasing_threshold"),
        (
            pytest.param(["テスト", "会議"], 0.25, True, True, id="keywordsとbiasing_thresholdあり"),
            pytest.param(["テスト", "会議"], None, True, False, id="keywordsのみ"),
            pytest.param(None, 0.25, False, False, id="biasing_thresholdのみ"),
        ),
    )
    def test_transcribe_pcmはkeywordsがある場合だけbiasing_thresholdを送る(
        self,
        make_client: Callable[..., live_asr.SarashinaAsrClient],
        keywords: list[str] | None,
        biasing_threshold: float | None,
        expects_keywords: bool,
        expects_biasing_threshold: bool,
    ) -> None:
        client = make_client(keywords=keywords, biasing_threshold=biasing_threshold)
        client.transcribe_pcm(_make_speech_frame() * 10)
        request_body = ScriptedAsrRequestHandler.captured_requests[0]["body"]
        assert isinstance(request_body, bytes)
        assert (b'name="keywords"' in request_body) == expects_keywords
        assert (b'name="biasing_threshold"' in request_body) == expects_biasing_threshold
        if expects_keywords:
            assert '["テスト", "会議"]'.encode("utf-8") in request_body
        if expects_biasing_threshold:
            assert b"0.25" in request_body

    @pytest.mark.parametrize(
        "invalid_keywords",
        (
            pytest.param([], id="空のリスト"),
            pytest.param(["あ" * 65], id="65文字の語"),
            pytest.param(["語" + str(index) for index in range(201)], id="201語"),
        ),
    )
    def test_クライアントはAPIの制限外のkeywordsを拒否する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient], invalid_keywords: list[str]
    ) -> None:
        with pytest.raises(ValueError):
            make_client(keywords=invalid_keywords)

    def test_transcribe_pcmはエラーステータスでmessageを含むエラーを送出する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        ScriptedAsrRequestHandler.response_status_code = 400
        ScriptedAsrRequestHandler.response_body = json.dumps({"message": "invalid audio format"}).encode("utf-8")
        client = make_client()
        with pytest.raises(live_asr.AsrApiError) as raised_error:
            client.transcribe_pcm(_make_speech_frame() * 10)
        assert "invalid audio format" in str(raised_error.value)
        assert raised_error.value.status_code == 400
        assert len(ScriptedAsrRequestHandler.captured_requests) == 1

    def test_transcribe_pcmは100ミリ秒未満の発話を拒否する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        client = make_client()
        with pytest.raises(ValueError):
            client.transcribe_pcm(_make_speech_frame() * 4)
        assert ScriptedAsrRequestHandler.captured_requests == []

    def test_transcribe_pcmは再試行可能なエラーステータスのあと再試行する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        ScriptedAsrRequestHandler.queued_responses = [
            (503, json.dumps({"message": "service busy"}).encode("utf-8")),
            (200, json.dumps({"text": "復旧した"}).encode("utf-8")),
        ]
        client = make_client()
        transcription = client.transcribe_pcm(_make_speech_frame() * 10)
        assert transcription.text == "復旧した"
        assert len(ScriptedAsrRequestHandler.captured_requests) == 2

    def test_transcribe_pcmは429のRetry_Afterヘッダのあと再試行する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        ScriptedAsrRequestHandler.queued_responses = [
            (429, json.dumps({"message": "rate limited"}).encode("utf-8"), {"Retry-After": "0"}),
            (200, json.dumps({"text": "再試行成功"}).encode("utf-8")),
        ]
        client = make_client()
        transcription = client.transcribe_pcm(_make_speech_frame() * 10)
        assert transcription.text == "再試行成功"
        assert len(ScriptedAsrRequestHandler.captured_requests) == 2

    def test_transcribe_pcmはJSONでないエラー本文を報告する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        ScriptedAsrRequestHandler.response_status_code = 400
        ScriptedAsrRequestHandler.response_body = b"plain error text"
        client = make_client()
        with pytest.raises(live_asr.AsrApiError) as raised_error:
            client.transcribe_pcm(_make_speech_frame() * 10)
        assert "plain error text" in str(raised_error.value)
        assert raised_error.value.status_code == 400

    @pytest.mark.parametrize(
        "invalid_response_body",
        (
            pytest.param(b"not json", id="JSONでない本文"),
            pytest.param(json.dumps({"missing_text": True}).encode("utf-8"), id="textがない"),
            pytest.param(json.dumps({"text": 123}).encode("utf-8"), id="textが文字列でない"),
        ),
    )
    def test_transcribe_pcmは不正な成功レスポンスを拒否する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient], invalid_response_body: bytes
    ) -> None:
        ScriptedAsrRequestHandler.response_body = invalid_response_body
        client = make_client()
        with pytest.raises(live_asr.AsrApiError):
            client.transcribe_pcm(_make_speech_frame() * 10)

    def test_transcribe_pcmはbase_urlの末尾スラッシュを受け付ける(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient], asr_base_url: str
    ) -> None:
        client = make_client(base_url=asr_base_url + "/")
        transcription = client.transcribe_pcm(_make_speech_frame() * 10)
        assert transcription.text == "こんにちは"
        assert ScriptedAsrRequestHandler.captured_requests[0]["path"] == "/v1/audio/transcriptions"

    def test_transcribe_pcmは切断された接続のあと再試行する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        ScriptedAsrRequestHandler.connections_to_drop = 1
        client = make_client()
        transcription = client.transcribe_pcm(_make_speech_frame() * 10)
        assert transcription.text == "こんにちは"
        assert len(ScriptedAsrRequestHandler.captured_requests) == 2

    def test_transcribe_pcmは60秒を超える発話をリクエストせずに拒否する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        client = make_client()
        longer_than_sixty_seconds_pcm = _make_speech_frame() * (60 * 50 + 1)
        with pytest.raises(ValueError):
            client.transcribe_pcm(longer_than_sixty_seconds_pcm)
        assert ScriptedAsrRequestHandler.captured_requests == []

    def test_リトライ設定がHTTPアダプタに配線されている(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        client = make_client()
        http_adapter = client._session.get_adapter("http://example.invalid")
        retry = http_adapter.max_retries
        assert retry.total == 2
        assert retry.respect_retry_after_header
        assert retry.retry_after_max == 30.0
        assert "POST" in retry.allowed_methods

    def test_transcribe_pcmはエラー本文が空ならHTTPステータスを使う(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        ScriptedAsrRequestHandler.response_status_code = 400
        ScriptedAsrRequestHandler.response_body = b""
        client = make_client()
        with pytest.raises(live_asr.AsrApiError) as raised_error:
            client.transcribe_pcm(_make_speech_frame() * 10)
        assert str(raised_error.value) == "HTTP 400"

    @pytest.mark.parametrize(("max_retries", "expected_request_count"), ((2, 3), (0, 1)))
    def test_transcribe_pcmは再試行を使い切ると停止する(
        self,
        make_client: Callable[..., live_asr.SarashinaAsrClient],
        max_retries: int,
        expected_request_count: int,
    ) -> None:
        ScriptedAsrRequestHandler.response_status_code = 503
        ScriptedAsrRequestHandler.response_headers = {"Retry-After": "0"}
        ScriptedAsrRequestHandler.response_body = json.dumps({"message": "service busy"}).encode("utf-8")
        client = make_client(max_retries=max_retries)
        with pytest.raises(live_asr.AsrApiError):
            client.transcribe_pcm(_make_speech_frame() * 10)
        assert len(ScriptedAsrRequestHandler.captured_requests) == expected_request_count

    def test_APIキーはリクエストエラーの文言に含まれない(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        api_key_with_newline = "secret-part\nsecond-part"
        client = make_client(api_key=api_key_with_newline)
        with pytest.raises(live_asr.AsrApiError) as raised_error:
            client.transcribe_pcm(_make_speech_frame() * 10)
        error_message = str(raised_error.value)
        assert "secret-part" not in error_message
        assert api_key_with_newline not in error_message
        assert raised_error.value.__cause__ is None

    def test_非ASCIIと引用符を含むAPIキーも伏せ字になる(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        api_key = '秘密"part\nsecond'
        client = make_client(api_key=api_key)
        escaped_api_key = repr(api_key)[1:-1]
        redacted_message = client._redact_api_key(f"Invalid header value: 'Bearer {escaped_api_key}'")
        assert escaped_api_key not in redacted_message
        assert api_key not in redacted_message

    def test_クライアントは呼び出し元がリストを変更してもkeywordsのスナップショットを保持する(
        self, make_client: Callable[..., live_asr.SarashinaAsrClient]
    ) -> None:
        caller_keywords = ["テスト"]
        client = make_client(keywords=caller_keywords)
        caller_keywords.append("追加キーワード")
        client.transcribe_pcm(_make_speech_frame() * 10)
        request_body = ScriptedAsrRequestHandler.captured_requests[0]["body"]
        assert isinstance(request_body, bytes)
        assert '["テスト"]'.encode("utf-8") in request_body
        assert "追加キーワード".encode("utf-8") not in request_body
