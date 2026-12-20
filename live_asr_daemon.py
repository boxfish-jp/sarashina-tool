#!/usr/bin/env python3
import argparse
import contextlib
import json
import os
import queue
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import ClassVar, Protocol

from live_asr import (
    AsrApiError,
    ExitCode,
    SAMPLE_RATE_HZ,
    SAMPLE_WIDTH_BYTES,
    SarashinaAsrClient,
    SegmenterSettings,
    Transcription,
    UtteranceSegmenter,
    add_transcription_arguments,
    build_pw_cat_record_command,
    iter_pw_cat_frames,
    parse_keywords,
    resolve_api_key,
    terminate_process_with_kill_fallback,
    validate_transcription_arguments,
)

MAX_CLIENT_MESSAGE_BYTES = 64 * 1024
MAX_PENDING_EVENTS = 100
SOCKET_FILE_UMASK = 0o177
DEFAULT_SOCKET_FILE_NAME = "asr-sarashina.sock"
CLIENT_MESSAGE_TYPES = frozenset({"subscribe", "unsubscribe", "status"})
CAPTURE_JOIN_TIMEOUT_SECONDS = 5
CONNECTION_JOIN_TIMEOUT_SECONDS = 5
WRITER_JOIN_TIMEOUT_SECONDS = 1
CONNECT_TIMEOUT_SECONDS = 10.0
READ_TIMEOUT_SECONDS = 30.0
ACCEPT_BACKLOG = 8
ACCEPT_POLL_SECONDS = 0.2


class ProtocolError(Exception):
    pass


@dataclass(frozen=True)
class ServerEvent:
    message_type: ClassVar[str] = ""

    def to_payload(self) -> dict[str, object]:
        return {"type": self.message_type, **asdict(self)}


@dataclass(frozen=True)
class TranscriptionEvent(ServerEvent):
    text: str
    finished_at: str
    duration_seconds: float
    message_type: ClassVar[str] = "transcription"


@dataclass(frozen=True)
class StateEvent(ServerEvent):
    is_transcribing: bool
    message_type: ClassVar[str] = "state"


@dataclass(frozen=True)
class StatusEvent(ServerEvent):
    is_transcribing: bool
    subscriber_count: int
    socket_path: str
    message_type: ClassVar[str] = "status"


@dataclass(frozen=True)
class ErrorEvent(ServerEvent):
    message: str
    message_type: ClassVar[str] = "error"


def encode_event(event: ServerEvent) -> bytes:
    return (json.dumps(event.to_payload(), ensure_ascii=False) + "\n").encode("utf-8")


@dataclass(frozen=True)
class ClientMessage:
    message_type: str


def parse_client_message(line: bytes) -> ClientMessage:
    try:
        payload = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as parse_error:
        raise ProtocolError("message must be valid JSON") from parse_error
    if not isinstance(payload, dict):
        raise ProtocolError("message must be a JSON object")
    message_type = payload.get("type")
    if not isinstance(message_type, str):
        raise ProtocolError("message must have a string type field")
    if message_type not in CLIENT_MESSAGE_TYPES:
        raise ProtocolError(f"unknown message type: {message_type}")
    return ClientMessage(message_type=message_type)


def encode_client_message(message_type: str) -> bytes:
    return (json.dumps({"type": message_type}) + "\n").encode("utf-8")


def default_socket_path(environ: Mapping[str, str] | None = None) -> Path:
    source_environ = os.environ if environ is None else environ
    runtime_directory = source_environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_directory:
        return Path(runtime_directory) / DEFAULT_SOCKET_FILE_NAME
    return Path(f"/tmp/asr-sarashina-{os.getuid()}.sock")


def format_iso8601_timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class SubscriberConnection:
    def __init__(self, connection: socket.socket, *, max_pending_events: int = MAX_PENDING_EVENTS) -> None:
        self._connection = connection
        self._send_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=max_pending_events)
        self._close_lock = threading.Lock()
        self._is_closed = False
        self._writer_thread = threading.Thread(target=self._write_events, daemon=True)
        self._writer_thread.start()

    def try_enqueue(self, payload: bytes) -> bool:
        if self._is_closed:
            return False
        try:
            self._send_queue.put_nowait(payload)
        except queue.Full:
            return False
        return True

    def close(self) -> None:
        with self._close_lock:
            if self._is_closed:
                return
            self._is_closed = True
        with contextlib.suppress(queue.Full):
            self._send_queue.put_nowait(None)
        if threading.current_thread() is not self._writer_thread:
            self._writer_thread.join(timeout=WRITER_JOIN_TIMEOUT_SECONDS)
        with contextlib.suppress(OSError):
            self._connection.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._connection.close()

    def _write_events(self) -> None:
        while True:
            payload = self._send_queue.get()
            if payload is None:
                return
            try:
                self._connection.sendall(payload)
            except OSError:
                self.close()
                return


class FrameSource(Protocol):
    def __iter__(self) -> Iterator[bytes]: ...

    def close(self) -> None: ...


class PwCatFrameSource:
    def __init__(self, pw_cat_target: str | None) -> None:
        self._process = subprocess.Popen(
            build_pw_cat_record_command(pw_cat_target),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        )

    def __iter__(self) -> Iterator[bytes]:
        return iter_pw_cat_frames(self._process)

    def close(self) -> None:
        terminate_process_with_kill_fallback(self._process)


class CaptureSession:
    def __init__(
        self,
        frame_source: FrameSource,
        segmenter: UtteranceSegmenter,
        handle_utterance: Callable[[bytes], None],
        handle_capture_started: Callable[["CaptureSession"], None],
        handle_capture_finished: Callable[["CaptureSession"], None],
        handle_capture_error: Callable[[str], None],
    ) -> None:
        self._frame_source = frame_source
        self._segmenter = segmenter
        self._handle_utterance = handle_utterance
        self._handle_capture_started = handle_capture_started
        self._handle_capture_finished = handle_capture_finished
        self._handle_capture_error = handle_capture_error
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._frame_source.close()
        if threading.current_thread() is not self._thread and self._thread.ident is not None:
            self._thread.join(timeout=CAPTURE_JOIN_TIMEOUT_SECONDS)

    def _run(self) -> None:
        try:
            self._handle_capture_started(self)
            for frame_pcm in self._frame_source:
                if self._stop_event.is_set():
                    break
                utterance_pcm = self._segmenter.feed_frame(frame_pcm)
                if utterance_pcm is not None:
                    self._handle_utterance(utterance_pcm)
        except OSError as capture_error:
            if not self._stop_event.is_set():
                self._handle_capture_error(str(capture_error))
        except Exception as capture_error:
            self._handle_capture_error(f"unexpected capture error: {capture_error!r}")
        finally:
            self._handle_capture_finished(self)


class TranscriptionServer:
    def __init__(
        self,
        *,
        socket_path: Path,
        frame_source_factory: Callable[[], FrameSource],
        segmenter_factory: Callable[[], UtteranceSegmenter],
        transcribe: Callable[[bytes], Transcription],
    ) -> None:
        self._socket_path = socket_path
        self._frame_source_factory = frame_source_factory
        self._segmenter_factory = segmenter_factory
        self._transcribe = transcribe
        self._lock = threading.Lock()
        self._subscribers: set[SubscriberConnection] = set()
        self._capture_session: CaptureSession | None = None
        self._connection_threads: set[threading.Thread] = set()
        self._listener: socket.socket | None = None
        self._socket_file_identity: tuple[int, int] | None = None
        self._is_shutting_down = threading.Event()

    @property
    def is_transcribing(self) -> bool:
        with self._lock:
            return self._capture_session is not None

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def serve_forever(self) -> None:
        listener = self._bind_listener()
        listener.settimeout(ACCEPT_POLL_SECONDS)
        with contextlib.closing(listener):
            while not self._is_shutting_down.is_set():
                try:
                    connection, _ = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._is_shutting_down.is_set():
                        return
                    raise
                connection_thread = threading.Thread(target=self._handle_connection, args=(connection,), daemon=True)
                with self._lock:
                    self._connection_threads.add(connection_thread)
                connection_thread.start()

    def shutdown(self) -> None:
        self._is_shutting_down.set()
        listener = self._listener
        self._listener = None
        if listener is not None:
            with contextlib.suppress(OSError):
                listener.close()
        with self._lock:
            capture_session = self._capture_session
            self._capture_session = None
            subscribers = list(self._subscribers)
            self._subscribers.clear()
            connection_threads = list(self._connection_threads)
        if capture_session is not None:
            capture_session.stop()
        for subscriber in subscribers:
            subscriber.close()
        for connection_thread in connection_threads:
            if connection_thread is not threading.current_thread():
                connection_thread.join(timeout=CONNECTION_JOIN_TIMEOUT_SECONDS)
        self._remove_owned_socket_file()

    def _bind_listener(self) -> socket.socket:
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self._socket_path.exists():
            if not stat.S_ISSOCK(self._socket_path.stat().st_mode):
                raise OSError(f"{self._socket_path} exists and is not a socket")
            if self._can_connect():
                raise OSError(f"another server is already listening on {self._socket_path}")
            self._socket_path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous_umask = os.umask(SOCKET_FILE_UMASK)
        try:
            listener.bind(str(self._socket_path))
        except OSError:
            listener.close()
            raise
        finally:
            os.umask(previous_umask)
        socket_file_stat = self._socket_path.stat()
        self._socket_file_identity = (socket_file_stat.st_dev, socket_file_stat.st_ino)
        listener.listen(ACCEPT_BACKLOG)
        self._listener = listener
        print(f"listening on {self._socket_path}", file=sys.stderr, flush=True)
        return listener

    def _can_connect(self) -> bool:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(CONNECT_TIMEOUT_SECONDS)
            try:
                probe.connect(str(self._socket_path))
            except OSError:
                return False
        return True

    def _remove_owned_socket_file(self) -> None:
        socket_file_identity = self._socket_file_identity
        self._socket_file_identity = None
        if socket_file_identity is None:
            return
        try:
            socket_file_stat = self._socket_path.stat()
        except FileNotFoundError:
            return
        if (socket_file_stat.st_dev, socket_file_stat.st_ino) != socket_file_identity:
            return
        with contextlib.suppress(OSError):
            self._socket_path.unlink()

    def _handle_connection(self, connection: socket.socket) -> None:
        subscriber = SubscriberConnection(connection)
        try:
            with connection.makefile("rb") as reader:
                while True:
                    line = reader.readline(MAX_CLIENT_MESSAGE_BYTES + 1)
                    if not line:
                        return
                    if len(line) > MAX_CLIENT_MESSAGE_BYTES:
                        subscriber.try_enqueue(encode_event(ErrorEvent(message="message is too long")))
                        return
                    self._handle_client_message(subscriber, line)
        except OSError:
            pass
        finally:
            self._unsubscribe(subscriber)
            subscriber.close()
            with self._lock:
                self._connection_threads.discard(threading.current_thread())

    def _handle_client_message(self, subscriber: SubscriberConnection, line: bytes) -> None:
        try:
            client_message = parse_client_message(line)
        except ProtocolError as protocol_error:
            subscriber.try_enqueue(encode_event(ErrorEvent(message=str(protocol_error))))
            return
        if client_message.message_type == "subscribe":
            self._subscribe(subscriber)
        elif client_message.message_type == "unsubscribe":
            self._unsubscribe(subscriber)
        else:
            self._send_status(subscriber)

    def _subscribe(self, subscriber: SubscriberConnection) -> None:
        with self._lock:
            if self._is_shutting_down.is_set():
                return
            self._subscribers.add(subscriber)
            needs_capture = self._capture_session is None
        capture_session = self._start_capture_session() if needs_capture else None
        if capture_session is None:
            self._send_state_snapshot(subscriber)

    def _unsubscribe(self, subscriber: SubscriberConnection) -> None:
        capture_session: CaptureSession | None = None
        is_last_subscriber = False
        with self._lock:
            if subscriber not in self._subscribers:
                return
            self._subscribers.discard(subscriber)
            is_last_subscriber = not self._subscribers
            if is_last_subscriber:
                capture_session = self._capture_session
                self._capture_session = None
                self._enqueue_state_event_locked(is_transcribing=False, only_subscriber=subscriber)
        if capture_session is not None:
            capture_session.stop()

    def _start_capture_session(self) -> CaptureSession | None:
        try:
            frame_source = self._frame_source_factory()
        except OSError as source_error:
            self._broadcast(ErrorEvent(message=f"failed to start audio capture: {source_error}"))
            return None
        candidate_session = CaptureSession(
            frame_source=frame_source,
            segmenter=self._segmenter_factory(),
            handle_utterance=self._handle_utterance,
            handle_capture_started=self._handle_capture_started,
            handle_capture_finished=self._handle_capture_finished,
            handle_capture_error=self._handle_capture_error,
        )
        with self._lock:
            if self._capture_session is not None or self._is_shutting_down.is_set():
                is_accepted = False
            else:
                self._capture_session = candidate_session
                is_accepted = True
        if not is_accepted:
            candidate_session.stop()
            return None
        candidate_session.start()
        return candidate_session

    def _send_status(self, subscriber: SubscriberConnection) -> None:
        subscriber.try_enqueue(
            encode_event(
                StatusEvent(
                    is_transcribing=self.is_transcribing,
                    subscriber_count=self.subscriber_count,
                    socket_path=str(self._socket_path),
                )
            )
        )

    def _handle_utterance(self, utterance_pcm: bytes) -> None:
        if self.subscriber_count == 0:
            return
        try:
            transcription = self._transcribe(utterance_pcm)
        except (AsrApiError, ValueError) as transcribe_error:
            self._broadcast(ErrorEvent(message=str(transcribe_error)))
            return
        self._broadcast(
            TranscriptionEvent(
                text=transcription.text,
                finished_at=format_iso8601_timestamp(),
                duration_seconds=len(utterance_pcm) / (SAMPLE_RATE_HZ * SAMPLE_WIDTH_BYTES),
            )
        )

    def _handle_capture_started(self, capture_session: CaptureSession) -> None:
        with self._lock:
            if self._capture_session is not capture_session:
                return
            self._enqueue_state_event_locked(is_transcribing=True)

    def _handle_capture_finished(self, capture_session: CaptureSession) -> None:
        with self._lock:
            if self._capture_session is not capture_session:
                return
            self._capture_session = None
            self._enqueue_state_event_locked(is_transcribing=False)

    def _handle_capture_error(self, message: str) -> None:
        self._broadcast(ErrorEvent(message=message))

    def _enqueue_state_event_locked(
        self,
        *,
        is_transcribing: bool,
        only_subscriber: SubscriberConnection | None = None,
    ) -> None:
        payload = encode_event(StateEvent(is_transcribing=is_transcribing))
        if only_subscriber is not None:
            only_subscriber.try_enqueue(payload)
            return
        for subscriber in self._subscribers:
            subscriber.try_enqueue(payload)

    def _send_state_snapshot(self, subscriber: SubscriberConnection) -> None:
        with self._lock:
            is_transcribing = self._capture_session is not None
            subscriber.try_enqueue(encode_event(StateEvent(is_transcribing=is_transcribing)))

    def _broadcast(self, event: ServerEvent) -> None:
        payload = encode_event(event)
        with self._lock:
            subscribers = list(self._subscribers)
        for subscriber in subscribers:
            if not subscriber.try_enqueue(payload):
                self._unsubscribe(subscriber)
                subscriber.close()


def add_socket_path_argument(argument_parser: argparse.ArgumentParser) -> None:
    argument_parser.add_argument(
        "--socket-path",
        type=Path,
        help=(
            f"Unix socket path (default: $XDG_RUNTIME_DIR/{DEFAULT_SOCKET_FILE_NAME}, "
            f"or /tmp/asr-sarashina-<uid>.sock when XDG_RUNTIME_DIR is unset)"
        ),
    )


def build_daemon_argument_parser() -> argparse.ArgumentParser:
    argument_parser = argparse.ArgumentParser(prog="asr-sarashina", description="Resident transcription server and its clients")
    subparsers = argument_parser.add_subparsers(dest="command", required=True)
    serve_parser = subparsers.add_parser("serve", help="run the resident transcription server")
    add_socket_path_argument(serve_parser)
    add_transcription_arguments(serve_parser)
    listen_parser = subparsers.add_parser("listen", help="subscribe to the server and print transcriptions")
    add_socket_path_argument(listen_parser)
    listen_parser.add_argument("--json", action="store_true", help="print raw JSONL events")
    status_parser = subparsers.add_parser("status", help="query the server status")
    add_socket_path_argument(status_parser)
    return argument_parser


@contextlib.contextmanager
def connect_to_server(socket_path: Path) -> Iterator[socket.socket]:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(CONNECT_TIMEOUT_SECONDS)
    try:
        connection.connect(str(socket_path))
        connection.settimeout(READ_TIMEOUT_SECONDS)
        yield connection
    finally:
        connection.close()


def run_serve(argument_parser: argparse.ArgumentParser, args: argparse.Namespace) -> ExitCode:
    validate_transcription_arguments(argument_parser, args)
    try:
        SegmenterSettings(
            threshold_rms=args.threshold_rms,
            silence_timeout_ms=args.silence_ms,
            pre_roll_ms=args.pre_roll_ms,
            min_utterance_ms=args.min_utterance_ms,
            max_utterance_seconds=args.max_utterance_seconds,
        )
    except ValueError as settings_error:
        argument_parser.error(str(settings_error))
    api_key = resolve_api_key()
    if not api_key:
        print(
            "SARASHINA_API_KEY is not set. Set the SARASHINA_API_KEY environment variable "
            "or add it to a .env file in the current directory.",
            file=sys.stderr,
        )
        return ExitCode.INPUT_ERROR
    try:
        asr_client = SarashinaAsrClient(
            api_key,
            base_url=args.api_base_url,
            model=args.model,
            keywords=parse_keywords(args.keywords),
            biasing_threshold=args.biasing_threshold,
            timeout_seconds=args.timeout_seconds,
            max_retries=args.max_retries,
        )
    except ValueError as client_error:
        argument_parser.error(str(client_error))
    if shutil.which("pw-cat") is None:
        print(
            "pw-cat was not found in PATH. Install PipeWire (which provides pw-cat) to run the server.",
            file=sys.stderr,
        )
        asr_client.close()
        return ExitCode.INPUT_ERROR

    def create_segmenter() -> UtteranceSegmenter:
        return UtteranceSegmenter(
            threshold_rms=args.threshold_rms,
            silence_timeout_ms=args.silence_ms,
            pre_roll_ms=args.pre_roll_ms,
            min_utterance_ms=args.min_utterance_ms,
            max_utterance_seconds=args.max_utterance_seconds,
        )

    transcription_server = TranscriptionServer(
        socket_path=args.socket_path,
        frame_source_factory=lambda: PwCatFrameSource(args.pw_cat_target),
        segmenter_factory=create_segmenter,
        transcribe=asr_client.transcribe_pcm,
    )

    def handle_sigterm(signum: int, stack_frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, handle_sigterm)
    try:
        transcription_server.serve_forever()
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return ExitCode.INTERRUPTED
    except OSError as serve_error:
        print(f"failed to serve: {serve_error}", file=sys.stderr)
        return ExitCode.INPUT_ERROR
    finally:
        transcription_server.shutdown()
        asr_client.close()
    return ExitCode.OK


def run_listen(args: argparse.Namespace) -> ExitCode:
    try:
        with connect_to_server(args.socket_path) as connection:
            connection.sendall(encode_client_message("subscribe"))
            with connection.makefile("rb") as reader:
                while True:
                    try:
                        line = reader.readline()
                    except TimeoutError:
                        continue
                    if not line:
                        return ExitCode.OK
                    print_listen_event(line, is_json=args.json)
    except OSError as connection_error:
        print(f"failed to connect to {args.socket_path}: {connection_error}", file=sys.stderr)
        return ExitCode.INPUT_ERROR
    except KeyboardInterrupt:
        return ExitCode.INTERRUPTED


def print_listen_event(line: bytes, *, is_json: bool) -> None:
    if is_json:
        sys.stdout.write(line.decode("utf-8", errors="replace"))
        sys.stdout.flush()
        return
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        print(line.decode("utf-8", errors="replace").strip(), file=sys.stderr)
        return
    event_type = event.get("type")
    if event_type == "transcription":
        print(event.get("text", ""), flush=True)
    elif event_type == "error":
        print(f"error: {event.get('message', '')}", file=sys.stderr, flush=True)
    elif event_type == "state":
        print(f"state: transcribing={event.get('is_transcribing')}", file=sys.stderr, flush=True)


def run_status(args: argparse.Namespace) -> ExitCode:
    try:
        with connect_to_server(args.socket_path) as connection:
            connection.sendall(encode_client_message("status"))
            with connection.makefile("rb") as reader:
                line = reader.readline()
    except TimeoutError:
        print(f"timed out waiting for {args.socket_path}", file=sys.stderr)
        return ExitCode.FAILURE
    except OSError as connection_error:
        print(f"failed to connect to {args.socket_path}: {connection_error}", file=sys.stderr)
        return ExitCode.INPUT_ERROR
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        print("invalid response from server", file=sys.stderr)
        return ExitCode.FAILURE
    print(
        f"transcribing: {payload.get('is_transcribing')}  "
        f"subscribers: {payload.get('subscriber_count')}  "
        f"socket: {payload.get('socket_path')}"
    )
    return ExitCode.OK


def main(argv: list[str]) -> ExitCode:
    argument_parser = build_daemon_argument_parser()
    args = argument_parser.parse_args(argv)
    if args.socket_path is None:
        args.socket_path = default_socket_path()
    if args.command == "serve":
        return run_serve(argument_parser, args)
    if args.command == "listen":
        return run_listen(args)
    return run_status(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
