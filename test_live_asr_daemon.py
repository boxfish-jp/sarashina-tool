import json
import os
import socket
import stat
import struct
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import live_asr
import live_asr_daemon as daemon

FRAME_PCM_BYTES = live_asr.FRAME_PCM_BYTES
UTTERANCE_FRAME_COUNT = 65


def _make_silence_frame() -> bytes:
    return b"\x00\x00" * (FRAME_PCM_BYTES // 2)


def _make_speech_frame(amplitude: int = 12000) -> bytes:
    return struct.pack(f"<{FRAME_PCM_BYTES // 2}h", *([amplitude] * (FRAME_PCM_BYTES // 2)))


UTTERANCE_FRAMES = [_make_silence_frame()] * 20 + [_make_speech_frame()] * 10 + [_make_silence_frame()] * 40


def _wait_until(predicate: Callable[[], bool], timeout_seconds: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not met before the timeout")


class FakeFrameSource:
    def __init__(
        self,
        frames: list[bytes],
        *,
        finishes_after_frames: bool = False,
        frame_error: Exception | None = None,
    ) -> None:
        self._frames = frames
        self._finishes_after_frames = finishes_after_frames
        self._frame_error = frame_error
        self._start_event = threading.Event()
        self._release_event = threading.Event()
        self.is_closed = False

    def go(self) -> None:
        self._start_event.set()

    def __iter__(self) -> Iterator[bytes]:
        self._start_event.wait(timeout=5)
        yield from self._frames
        if self._frame_error is not None:
            raise self._frame_error
        if not self._finishes_after_frames:
            self._release_event.wait(timeout=5)

    def close(self) -> None:
        self.is_closed = True
        self._release_event.set()
        self._start_event.set()


class DaemonHarness:
    def __init__(self, socket_path: Path) -> None:
        self.socket_path = socket_path
        self.frame_sources: list[FakeFrameSource] = []
        self.transcribed_pcm: list[bytes] = []
        self.transcription_error: Exception | None = None
        self.frames = UTTERANCE_FRAMES
        self.finishes_after_frames = False
        self.frame_error: Exception | None = None
        self.server: daemon.TranscriptionServer | None = None

    def create_frame_source(self) -> FakeFrameSource:
        frame_source = FakeFrameSource(
            self.frames,
            finishes_after_frames=self.finishes_after_frames,
            frame_error=self.frame_error,
        )
        self.frame_sources.append(frame_source)
        return frame_source

    def transcribe(self, utterance_pcm: bytes) -> live_asr.Transcription:
        self.transcribed_pcm.append(utterance_pcm)
        if self.transcription_error is not None:
            raise self.transcription_error
        return live_asr.Transcription(text="こんにちは")

    def latest_frame_source(self) -> FakeFrameSource:
        return self.frame_sources[-1]


def _can_connect(socket_path: Path) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        try:
            probe.connect(str(socket_path))
        except OSError:
            return False
    return True


@pytest.fixture
def daemon_harness(tmp_path: Path) -> Iterator[DaemonHarness]:
    harness = DaemonHarness(tmp_path / "asr-sarashina.sock")
    harness.server = daemon.TranscriptionServer(
        socket_path=harness.socket_path,
        frame_source_factory=harness.create_frame_source,
        segmenter_factory=live_asr.UtteranceSegmenter,
        transcribe=harness.transcribe,
    )
    server_thread = threading.Thread(target=harness.server.serve_forever, daemon=True)
    server_thread.start()
    _wait_until(lambda: _can_connect(harness.socket_path))
    yield harness
    harness.server.shutdown()
    server_thread.join(timeout=5)
    assert not server_thread.is_alive()


class _TestClient:
    def __init__(self, socket_path: Path) -> None:
        self._connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._connection.settimeout(5)
        self._connection.connect(str(socket_path))
        self._reader = self._connection.makefile("rb")

    def send(self, message_type: str) -> None:
        self.send_raw(daemon.encode_client_message(message_type))

    def send_raw(self, line: bytes) -> None:
        self._connection.sendall(line)

    def read_event(self) -> dict[str, object]:
        line = self.read_line()
        assert line, "server closed the connection"
        return json.loads(line)

    def read_line(self) -> bytes:
        return self._reader.readline()

    def close(self) -> None:
        self._reader.close()
        self._connection.close()

    def __enter__(self) -> "_TestClient":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()


@pytest.mark.parametrize("message_type", ["subscribe", "unsubscribe", "status"])
def test_parse_client_message_accepts_known_types(message_type: str) -> None:
    message = daemon.parse_client_message(json.dumps({"type": message_type}).encode("utf-8"))
    assert message == daemon.ClientMessage(message_type=message_type)


@pytest.mark.parametrize(
    "line",
    [b"not json", b"[]", b"{}", b'{"type": 1}', b'{"type": "unknown"}', "{\"type\": \"購読\"}".encode("utf-8")],
)
def test_parse_client_message_rejects_invalid_messages(line: bytes) -> None:
    with pytest.raises(daemon.ProtocolError):
        daemon.parse_client_message(line)


def test_encode_client_message_returns_json_line() -> None:
    assert json.loads(daemon.encode_client_message("subscribe")) == {"type": "subscribe"}


def test_transcription_event_payload_contains_protocol_fields() -> None:
    event = daemon.TranscriptionEvent(text="テスト", finished_at="2026-12-19T18:00:00+09:00", duration_seconds=1.7)
    assert event.to_payload() == {
        "type": "transcription",
        "text": "テスト",
        "finished_at": "2026-12-19T18:00:00+09:00",
        "duration_seconds": 1.7,
    }


def test_encode_event_returns_utf8_json_line() -> None:
    assert json.loads(daemon.encode_event(daemon.StateEvent(is_transcribing=True))) == {
        "type": "state",
        "is_transcribing": True,
    }


def test_default_socket_path_uses_xdg_runtime_directory() -> None:
    assert daemon.default_socket_path({"XDG_RUNTIME_DIR": "/run/user/1234"}) == Path("/run/user/1234/asr-sarashina.sock")


def test_default_socket_path_falls_back_to_temporary_directory() -> None:
    assert daemon.default_socket_path({}) == Path(f"/tmp/asr-sarashina-{os.getuid()}.sock")


def test_main_dispatches_daemon_subcommands() -> None:
    with pytest.raises(SystemExit) as exit_info:
        live_asr.main(["status", "--help"])
    assert exit_info.value.code == 0


def test_serve_requires_an_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(daemon, "resolve_api_key", lambda: None)
    argument_parser = daemon.build_daemon_argument_parser()
    args = argument_parser.parse_args(["serve", "--socket-path", str(tmp_path / "asr-sarashina.sock")])
    assert daemon.run_serve(argument_parser, args) == live_asr.ExitCode.INPUT_ERROR


def test_socket_is_only_accessible_by_the_owner(daemon_harness: DaemonHarness) -> None:
    assert stat.S_IMODE(daemon_harness.socket_path.stat().st_mode) == 0o600


def test_status_reports_server_state(daemon_harness: DaemonHarness) -> None:
    with _TestClient(daemon_harness.socket_path) as client:
        client.send("status")
        event = client.read_event()
    assert event == {
        "type": "status",
        "is_transcribing": False,
        "subscriber_count": 0,
        "socket_path": str(daemon_harness.socket_path),
    }


def test_subscribe_starts_capture_and_delivers_transcription(daemon_harness: DaemonHarness) -> None:
    with _TestClient(daemon_harness.socket_path) as client:
        client.send("subscribe")
        assert client.read_event() == {"type": "state", "is_transcribing": True}
        daemon_harness.latest_frame_source().go()
        event = client.read_event()
        client.send("status")
        status_event = client.read_event()
    assert event["type"] == "transcription"
    assert event["text"] == "こんにちは"
    assert event["duration_seconds"] == pytest.approx(UTTERANCE_FRAME_COUNT * live_asr.FRAME_DURATION_MS / 1000)
    assert event["finished_at"]
    assert status_event["is_transcribing"] is True
    assert len(daemon_harness.transcribed_pcm) == 1


def test_multiple_subscribers_receive_the_same_transcription(daemon_harness: DaemonHarness) -> None:
    with _TestClient(daemon_harness.socket_path) as first_client, _TestClient(daemon_harness.socket_path) as second_client:
        first_client.send("subscribe")
        assert first_client.read_event()["type"] == "state"
        second_client.send("subscribe")
        assert second_client.read_event()["type"] == "state"
        daemon_harness.latest_frame_source().go()
        first_event = first_client.read_event()
        second_event = second_client.read_event()
    assert first_event == second_event
    assert first_event["type"] == "transcription"


def test_unsubscribe_stops_capture_after_the_last_subscriber(daemon_harness: DaemonHarness) -> None:
    with _TestClient(daemon_harness.socket_path) as client:
        client.send("subscribe")
        assert client.read_event()["is_transcribing"] is True
        frame_source = daemon_harness.latest_frame_source()
        client.send("unsubscribe")
        assert client.read_event() == {"type": "state", "is_transcribing": False}
        _wait_until(lambda: frame_source.is_closed)
        _wait_until(lambda: daemon_harness.server.subscriber_count == 0)
        assert not daemon_harness.server.is_transcribing


def test_disconnect_unsubscribes_and_stops_capture(daemon_harness: DaemonHarness) -> None:
    client = _TestClient(daemon_harness.socket_path)
    client.send("subscribe")
    assert client.read_event()["is_transcribing"] is True
    frame_source = daemon_harness.latest_frame_source()
    client.close()
    _wait_until(lambda: frame_source.is_closed)
    _wait_until(lambda: daemon_harness.server.subscriber_count == 0)


def test_transcription_error_is_broadcast_and_server_keeps_running(daemon_harness: DaemonHarness) -> None:
    daemon_harness.transcription_error = live_asr.AsrApiError("boom")
    with _TestClient(daemon_harness.socket_path) as client:
        client.send("subscribe")
        assert client.read_event()["type"] == "state"
        daemon_harness.latest_frame_source().go()
        assert client.read_event() == {"type": "error", "message": "boom"}
        client.send("status")
        assert client.read_event()["type"] == "status"


def test_invalid_json_is_reported_and_connection_stays_open(daemon_harness: DaemonHarness) -> None:
    with _TestClient(daemon_harness.socket_path) as client:
        client.send_raw(b"not json\n")
        assert client.read_event()["type"] == "error"
        client.send("status")
        assert client.read_event()["type"] == "status"


def test_unknown_message_type_is_reported(daemon_harness: DaemonHarness) -> None:
    with _TestClient(daemon_harness.socket_path) as client:
        client.send_raw(b'{"type": "unknown"}\n')
        event = client.read_event()
    assert event["type"] == "error"
    assert "unknown" in str(event["message"])


def test_oversized_message_is_reported_and_connection_closed(daemon_harness: DaemonHarness) -> None:
    with _TestClient(daemon_harness.socket_path) as client:
        client.send_raw(b'{"type": "' + b"a" * daemon.MAX_CLIENT_MESSAGE_BYTES + b'"}\n')
        event = client.read_event()
        assert event["type"] == "error"
        assert client.read_line() == b""


def test_subscriber_is_dropped_when_pending_events_overflow() -> None:
    server_end, client_end = socket.socketpair()
    client_end.settimeout(5)
    subscriber = daemon.SubscriberConnection(server_end, max_pending_events=1)
    try:
        assert subscriber.try_enqueue(b"x" * (4 * 1024 * 1024)) is True
        assert client_end.recv(1) == b"x"
        assert subscriber.try_enqueue(b"first") is True
        assert subscriber.try_enqueue(b"second") is False
    finally:
        client_end.close()
        subscriber.close()


def _read_until(client: _TestClient, predicate: Callable[[dict[str, object]], bool]) -> dict[str, object]:
    while True:
        event = client.read_event()
        if predicate(event):
            return event


def _make_unused_frame_source() -> FakeFrameSource:
    raise AssertionError("frame source must not be created")


def test_second_server_does_not_remove_the_running_socket(daemon_harness: DaemonHarness) -> None:
    second_server = daemon.TranscriptionServer(
        socket_path=daemon_harness.socket_path,
        frame_source_factory=daemon_harness.create_frame_source,
        segmenter_factory=live_asr.UtteranceSegmenter,
        transcribe=daemon_harness.transcribe,
    )
    with pytest.raises(OSError):
        second_server.serve_forever()
    second_server.shutdown()
    assert _can_connect(daemon_harness.socket_path)
    assert daemon_harness.socket_path.exists()


def test_regular_file_at_socket_path_is_rejected_and_kept(tmp_path: Path) -> None:
    socket_path = tmp_path / "occupied.sock"
    socket_path.write_text("keep me")
    server = daemon.TranscriptionServer(
        socket_path=socket_path,
        frame_source_factory=_make_unused_frame_source,
        segmenter_factory=live_asr.UtteranceSegmenter,
        transcribe=lambda utterance_pcm: live_asr.Transcription(text=""),
    )
    with pytest.raises(OSError):
        server.serve_forever()
    server.shutdown()
    assert socket_path.read_text() == "keep me"


def test_unwritable_socket_directory_fails_cleanly(tmp_path: Path) -> None:
    socket_directory = tmp_path / "read-only"
    socket_directory.mkdir()
    socket_directory.chmod(0o555)
    server = daemon.TranscriptionServer(
        socket_path=socket_directory / "asr-sarashina.sock",
        frame_source_factory=_make_unused_frame_source,
        segmenter_factory=live_asr.UtteranceSegmenter,
        transcribe=lambda utterance_pcm: live_asr.Transcription(text=""),
    )
    try:
        with pytest.raises(OSError):
            server.serve_forever()
        server.shutdown()
    finally:
        socket_directory.chmod(0o755)


def test_capture_restarts_after_natural_end(daemon_harness: DaemonHarness) -> None:
    daemon_harness.finishes_after_frames = True
    with _TestClient(daemon_harness.socket_path) as client:
        client.send("subscribe")
        _read_until(client, lambda event: event["type"] == "state" and event["is_transcribing"] is True)
        daemon_harness.latest_frame_source().go()
        finished_state = _read_until(
            client,
            lambda event: event["type"] == "state" and event["is_transcribing"] is False,
        )
        assert finished_state == {"type": "state", "is_transcribing": False}
        client.send("subscribe")
        _read_until(client, lambda event: event["type"] == "state" and event["is_transcribing"] is True)
        assert len(daemon_harness.frame_sources) == 2


def test_late_subscriber_receives_current_state(daemon_harness: DaemonHarness) -> None:
    with _TestClient(daemon_harness.socket_path) as first_client, _TestClient(daemon_harness.socket_path) as second_client:
        first_client.send("subscribe")
        _read_until(first_client, lambda event: event["type"] == "state" and event["is_transcribing"] is True)
        second_client.send("subscribe")
        late_state = _read_until(second_client, lambda event: event["type"] == "state")
        assert late_state["is_transcribing"] is True


def test_unexpected_capture_error_is_reported(daemon_harness: DaemonHarness) -> None:
    daemon_harness.frame_error = RuntimeError("broken source")
    with _TestClient(daemon_harness.socket_path) as client:
        client.send("subscribe")
        assert client.read_event()["type"] == "state"
        daemon_harness.latest_frame_source().go()
        error_event = _read_until(client, lambda event: event["type"] == "error")
    assert "RuntimeError" in str(error_event["message"])


def test_last_state_event_matches_actual_state(daemon_harness: DaemonHarness) -> None:
    daemon_harness.frames = []
    daemon_harness.finishes_after_frames = True
    with _TestClient(daemon_harness.socket_path) as client:
        client.send("subscribe")
        _read_until(client, lambda event: event["type"] == "state" and event["is_transcribing"] is True)
        daemon_harness.latest_frame_source().go()
        _read_until(client, lambda event: event["type"] == "state" and event["is_transcribing"] is False)
        client.send("status")
        status_event = _read_until(client, lambda event: event["type"] == "status")
    assert status_event["is_transcribing"] is False


def test_subscribe_during_shutdown_is_ignored(daemon_harness: DaemonHarness) -> None:
    server_end, client_end = socket.socketpair()
    subscriber = daemon.SubscriberConnection(server_end)
    try:
        daemon_harness.server.shutdown()
        daemon_harness.server._subscribe(subscriber)
        assert daemon_harness.server.subscriber_count == 0
        assert daemon_harness.frame_sources == []
    finally:
        subscriber.close()
        client_end.close()
