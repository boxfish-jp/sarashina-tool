#!/usr/bin/env python3
import argparse
import contextlib
import io
import json
import math
import os
import shutil
import signal
import struct
import subprocess
import sys
import wave
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from pathlib import Path

import requests
from dotenv import dotenv_values
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SAMPLE_RATE_HZ = 16000
CHANNEL_COUNT = 1
SAMPLE_WIDTH_BYTES = 2
FRAME_DURATION_MS = 20
FRAME_SAMPLE_COUNT = SAMPLE_RATE_HZ * FRAME_DURATION_MS // 1000
FRAME_PCM_BYTES = FRAME_SAMPLE_COUNT * SAMPLE_WIDTH_BYTES * CHANNEL_COUNT
MIN_UTTERANCE_PCM_BYTES = SAMPLE_RATE_HZ * SAMPLE_WIDTH_BYTES // 10
MAX_UTTERANCE_PCM_BYTES = SAMPLE_RATE_HZ * CHANNEL_COUNT * SAMPLE_WIDTH_BYTES * 60
MAX_KEYWORD_COUNT = 200
MAX_KEYWORD_LENGTH_CHARACTERS = 64
DEFAULT_THRESHOLD_RMS = 0.02
DEFAULT_SILENCE_TIMEOUT_MS = 800
DEFAULT_PRE_ROLL_MS = 300
DEFAULT_MIN_UTTERANCE_MS = 200
DEFAULT_MAX_UTTERANCE_SECONDS = 55.0
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_API_BASE_URL = "https://api.sarashina.ai"
DEFAULT_MODEL = "sarashina3.2-asr"
RETRY_AFTER_MAX_SECONDS = 30.0
DAEMON_COMMAND_NAMES = frozenset({"serve", "listen", "status"})


def calculate_frame_rms(frame_pcm: bytes) -> float:
    sample_count = len(frame_pcm) // SAMPLE_WIDTH_BYTES
    if sample_count == 0:
        return 0.0
    samples = struct.unpack(f"<{sample_count}h", frame_pcm[: sample_count * SAMPLE_WIDTH_BYTES])
    mean_square = sum((sample / 32768.0) ** 2 for sample in samples) / sample_count
    return math.sqrt(mean_square)


@dataclass(frozen=True)
class SegmenterSettings:
    threshold_rms: float = DEFAULT_THRESHOLD_RMS
    silence_timeout_ms: int = DEFAULT_SILENCE_TIMEOUT_MS
    pre_roll_ms: int = DEFAULT_PRE_ROLL_MS
    min_utterance_ms: int = DEFAULT_MIN_UTTERANCE_MS
    max_utterance_seconds: float = DEFAULT_MAX_UTTERANCE_SECONDS

    def __post_init__(self) -> None:
        if not math.isfinite(self.threshold_rms) or not 0.0 < self.threshold_rms <= 1.0:
            raise ValueError("threshold_rms must be greater than 0.0 and at most 1.0")
        if self.silence_timeout_ms <= 0:
            raise ValueError("silence_timeout_ms must be positive")
        if self.pre_roll_ms < 0:
            raise ValueError("pre_roll_ms must not be negative")
        if self.min_utterance_ms < 0:
            raise ValueError("min_utterance_ms must not be negative")
        if not math.isfinite(self.max_utterance_seconds) or self.max_utterance_seconds <= 0:
            raise ValueError("max_utterance_seconds must be positive")


@dataclass(frozen=True)
class Frame:
    pcm: bytes
    is_speech: bool


@dataclass
class ActiveUtterance:
    frames: list[Frame]

    @property
    def speech_frame_count(self) -> int:
        return sum(1 for frame in self.frames if frame.is_speech)

    @property
    def trailing_silence_frame_count(self) -> int:
        trailing_silence_frame_count = 0
        for frame in reversed(self.frames):
            if frame.is_speech:
                break
            trailing_silence_frame_count += 1
        return trailing_silence_frame_count

    def add_frame(self, frame: Frame) -> None:
        self.frames.append(frame)


class UtteranceSegmenter:
    def __init__(
        self,
        *,
        threshold_rms: float = DEFAULT_THRESHOLD_RMS,
        silence_timeout_ms: int = DEFAULT_SILENCE_TIMEOUT_MS,
        pre_roll_ms: int = DEFAULT_PRE_ROLL_MS,
        min_utterance_ms: int = DEFAULT_MIN_UTTERANCE_MS,
        max_utterance_seconds: float = DEFAULT_MAX_UTTERANCE_SECONDS,
    ) -> None:
        self._settings = SegmenterSettings(
            threshold_rms=threshold_rms,
            silence_timeout_ms=silence_timeout_ms,
            pre_roll_ms=pre_roll_ms,
            min_utterance_ms=min_utterance_ms,
            max_utterance_seconds=max_utterance_seconds,
        )
        self._pre_roll_frames: deque[Frame] = deque(maxlen=self._settings.pre_roll_ms // FRAME_DURATION_MS)
        self._utterance: ActiveUtterance | None = None

    @property
    def threshold_rms(self) -> float:
        return self._settings.threshold_rms

    def feed_frame(self, frame_pcm: bytes) -> bytes | None:
        if len(frame_pcm) != FRAME_PCM_BYTES:
            raise ValueError(f"frame must be exactly {FRAME_PCM_BYTES} bytes, got {len(frame_pcm)}")
        frame = Frame(pcm=frame_pcm, is_speech=calculate_frame_rms(frame_pcm) >= self._settings.threshold_rms)
        utterance = self._utterance
        if utterance is None:
            if not frame.is_speech:
                self._pre_roll_frames.append(frame)
                return None
            utterance = ActiveUtterance(frames=[*self._pre_roll_frames, frame])
            self._utterance = utterance
        else:
            utterance.add_frame(frame)
        if self._is_utterance_finished(utterance):
            return self._finish_utterance()
        return None

    def flush(self) -> bytes | None:
        if self._utterance is None:
            return None
        return self._finish_utterance()

    def _is_utterance_finished(self, utterance: ActiveUtterance) -> bool:
        return (
            len(utterance.frames) * FRAME_DURATION_MS >= self._settings.max_utterance_seconds * 1000
            or utterance.trailing_silence_frame_count * FRAME_DURATION_MS >= self._settings.silence_timeout_ms
        )

    def _finish_utterance(self) -> bytes | None:
        utterance = self._utterance
        self._utterance = None
        self._pre_roll_frames.clear()
        if utterance is None or utterance.speech_frame_count * FRAME_DURATION_MS < self._settings.min_utterance_ms:
            return None
        return b"".join(frame.pcm for frame in utterance.frames)


def build_wav_bytes(pcm_bytes: bytes) -> bytes:
    wav_buffer = io.BytesIO()
    with wave.open(wav_buffer, "wb") as wav_writer:
        wav_writer.setnchannels(CHANNEL_COUNT)
        wav_writer.setsampwidth(SAMPLE_WIDTH_BYTES)
        wav_writer.setframerate(SAMPLE_RATE_HZ)
        wav_writer.writeframes(pcm_bytes)
    return wav_buffer.getvalue()


class AsrApiError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Transcription:
    text: str

    @classmethod
    def parse(cls, payload: object) -> "Transcription":
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
            raise AsrApiError("ASR API response is missing the text field")
        return cls(text=payload["text"])


@dataclass(frozen=True)
class AsrClientSettings:
    api_key: str = field(repr=False)
    base_url: str = DEFAULT_API_BASE_URL
    model: str = DEFAULT_MODEL
    keywords: tuple[str, ...] | None = None
    biasing_threshold: float | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if self.max_retries < 0:
            raise ValueError("max_retries must not be negative")
        if self.biasing_threshold is not None and (
            not math.isfinite(self.biasing_threshold) or not 0.0 < self.biasing_threshold <= 1.0
        ):
            raise ValueError("biasing_threshold must be greater than 0.0 and at most 1.0")
        object.__setattr__(self, "base_url", self.base_url.rstrip("/"))
        if self.keywords is not None:
            normalized_keywords = tuple(self.keywords)
            self._validate_keywords(normalized_keywords)
            object.__setattr__(self, "keywords", normalized_keywords)

    def form_fields(self) -> dict[str, str]:
        form_fields = {"model": self.model, "response_format": "json"}
        if self.keywords is not None:
            form_fields["keywords"] = json.dumps(list(self.keywords), ensure_ascii=False)
            if self.biasing_threshold is not None:
                form_fields["biasing_threshold"] = json.dumps(self.biasing_threshold)
        return form_fields

    @staticmethod
    def _validate_keywords(keywords: tuple[str, ...]) -> None:
        if len(keywords) == 0:
            raise ValueError("keywords must not be empty")
        if len(keywords) > MAX_KEYWORD_COUNT:
            raise ValueError(f"keywords must contain at most {MAX_KEYWORD_COUNT} words")
        for keyword in keywords:
            if not 1 <= len(keyword) <= MAX_KEYWORD_LENGTH_CHARACTERS:
                raise ValueError(f"each keyword must be between 1 and {MAX_KEYWORD_LENGTH_CHARACTERS} characters")


class SarashinaAsrClient:
    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_API_BASE_URL,
        model: str = DEFAULT_MODEL,
        keywords: list[str] | None = None,
        biasing_threshold: float | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self._settings = AsrClientSettings(
            api_key=api_key,
            base_url=base_url,
            model=model,
            keywords=None if keywords is None else tuple(keywords),
            biasing_threshold=biasing_threshold,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
        )
        self._session = self._build_authenticated_session()

    def _build_authenticated_session(self) -> requests.Session:
        session = requests.Session()
        session.headers["Authorization"] = f"Bearer {self._settings.api_key}"
        retry = Retry(
            total=self._settings.max_retries,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            respect_retry_after_header=True,
            retry_after_max=RETRY_AFTER_MAX_SECONDS,
            allowed_methods={"POST"},
            raise_on_status=False,
        )
        http_adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", http_adapter)
        session.mount("https://", http_adapter)
        return session

    def transcribe_pcm(self, utterance_pcm: bytes) -> Transcription:
        if len(utterance_pcm) < MIN_UTTERANCE_PCM_BYTES:
            raise ValueError(f"utterance is shorter than 0.1 seconds: {len(utterance_pcm)} PCM bytes")
        if len(utterance_pcm) > MAX_UTTERANCE_PCM_BYTES:
            raise ValueError(f"utterance is longer than 60 seconds: {len(utterance_pcm)} PCM bytes")
        try:
            response = self._session.post(
                f"{self._settings.base_url}/v1/audio/transcriptions",
                files={"file": ("utterance.wav", build_wav_bytes(utterance_pcm), "audio/wav")},
                data=self._settings.form_fields(),
                timeout=self._settings.timeout_seconds,
            )
        except requests.RequestException as request_error:
            raise AsrApiError(f"request error: {self._redact_api_key(str(request_error))}") from None
        if not response.ok:
            raise AsrApiError(self._redact_api_key(self._error_message(response)), status_code=response.status_code)
        try:
            parsed_response = response.json()
        except ValueError as decode_error:
            raise AsrApiError("invalid JSON response from ASR API") from decode_error
        return Transcription.parse(parsed_response)

    def close(self) -> None:
        self._session.close()

    def _redact_api_key(self, text: str) -> str:
        api_key = self._settings.api_key
        if not api_key:
            return text
        escaped_api_key_forms = {
            api_key.encode("unicode_escape").decode("ascii"),
            repr(api_key)[1:-1],
        }
        redacted_text = text.replace(api_key, "***")
        for escaped_api_key in escaped_api_key_forms:
            redacted_text = redacted_text.replace(escaped_api_key, "***")
        return redacted_text

    @staticmethod
    def _error_message(response: requests.Response) -> str:
        try:
            parsed_body = response.json()
        except ValueError:
            parsed_body = None
        if isinstance(parsed_body, dict) and isinstance(parsed_body.get("message"), str):
            return parsed_body["message"]
        return response.text.strip() or f"HTTP {response.status_code}"


def resolve_api_key(
    *,
    environ: Mapping[str, str] | None = None,
    env_file_path: Path | None = None,
) -> str | None:
    source_environ = os.environ if environ is None else environ
    environ_api_key = source_environ.get("SARASHINA_API_KEY", "").strip()
    if environ_api_key:
        return environ_api_key
    source_env_file_path = Path(".env") if env_file_path is None else env_file_path
    env_file_api_key = (dotenv_values(source_env_file_path, interpolate=False).get("SARASHINA_API_KEY") or "").strip()
    return env_file_api_key or None


def iter_wav_frames(input_wav_path: Path) -> Iterator[bytes]:
    with wave.open(str(input_wav_path), "rb") as wav_reader:
        actual_channel_count = wav_reader.getnchannels()
        actual_sample_width_bytes = wav_reader.getsampwidth()
        actual_sample_rate_hz = wav_reader.getframerate()
        if (
            actual_channel_count != CHANNEL_COUNT
            or actual_sample_width_bytes != SAMPLE_WIDTH_BYTES
            or actual_sample_rate_hz != SAMPLE_RATE_HZ
        ):
            raise ValueError(
                "input WAV must be 16000 Hz mono 16-bit PCM, got "
                f"{actual_sample_rate_hz} Hz, {actual_channel_count} channel(s), "
                f"{actual_sample_width_bytes * 8}-bit samples"
            )
        while True:
            frame_pcm = wav_reader.readframes(FRAME_SAMPLE_COUNT)
            if len(frame_pcm) < FRAME_PCM_BYTES:
                return
            yield frame_pcm


def build_pw_cat_record_command(pw_cat_target: str | None) -> list[str]:
    pw_cat_command = [
        "pw-cat",
        "--record",
        "--raw",
        "--rate",
        str(SAMPLE_RATE_HZ),
        "--channels",
        str(CHANNEL_COUNT),
        "--format",
        f"s{SAMPLE_WIDTH_BYTES * 8}",
    ]
    if pw_cat_target is not None:
        pw_cat_command += ["--target", pw_cat_target]
    pw_cat_command.append("-")
    return pw_cat_command


def iter_pw_cat_frames(pw_cat_process: subprocess.Popen[bytes]) -> Iterator[bytes]:
    pw_cat_stdout = pw_cat_process.stdout
    if pw_cat_stdout is None:
        return
    while True:
        frame_pcm = pw_cat_stdout.read(FRAME_PCM_BYTES)
        if len(frame_pcm) < FRAME_PCM_BYTES:
            break
        yield frame_pcm
    try:
        return_code = pw_cat_process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        return
    if return_code != 0:
        raise OSError(f"pw-cat exited with status {return_code}")


def terminate_process_with_kill_fallback(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class ExitCode(IntEnum):
    OK = 0
    FAILURE = 1
    INPUT_ERROR = 2
    INTERRUPTED = 130


def run_frame_loop(
    frame_source: Iterable[bytes],
    segmenter: UtteranceSegmenter,
    utterance_handler: Callable[[bytes], bool],
    *,
    stop_after_first_utterance: bool,
    is_verbose: bool,
) -> ExitCode:
    has_handled_utterance = False
    has_failed_utterance = False
    for frame_pcm in frame_source:
        if is_verbose:
            print(f"frame rms={calculate_frame_rms(frame_pcm):.4f} threshold_rms={segmenter.threshold_rms:.4f}", file=sys.stderr)
        utterance_pcm = segmenter.feed_frame(frame_pcm)
        if utterance_pcm is None:
            continue
        has_handled_utterance = True
        is_successful = utterance_handler(utterance_pcm)
        if stop_after_first_utterance:
            return ExitCode.OK if is_successful else ExitCode.FAILURE
        if not is_successful:
            has_failed_utterance = True
    flushed_utterance_pcm = segmenter.flush()
    if flushed_utterance_pcm is not None:
        has_handled_utterance = True
        is_successful = utterance_handler(flushed_utterance_pcm)
        if stop_after_first_utterance:
            return ExitCode.OK if is_successful else ExitCode.FAILURE
        if not is_successful:
            has_failed_utterance = True
    if stop_after_first_utterance and not has_handled_utterance:
        print("no utterance detected", file=sys.stderr)
        return ExitCode.FAILURE
    return ExitCode.FAILURE if has_failed_utterance else ExitCode.OK


def parse_keywords(keywords_argument: str | None) -> list[str] | None:
    if keywords_argument is None:
        return None
    parsed_keywords = [keyword.strip() for keyword in keywords_argument.split(",") if keyword.strip()]
    return parsed_keywords or None


def save_utterance_wav(utterance_pcm: bytes, save_directory: Path) -> Path:
    save_directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    saved_wav_path = save_directory / f"utterance-{timestamp}.wav"
    saved_wav_path.write_bytes(build_wav_bytes(utterance_pcm))
    return saved_wav_path


def add_transcription_arguments(argument_parser: argparse.ArgumentParser) -> None:
    argument_parser.add_argument("--threshold-rms", type=float, default=DEFAULT_THRESHOLD_RMS, help="normalized RMS threshold for speech frames (0.0-1.0)")
    argument_parser.add_argument("--silence-ms", type=int, default=DEFAULT_SILENCE_TIMEOUT_MS, help="silence duration that ends an utterance, in milliseconds")
    argument_parser.add_argument("--pre-roll-ms", type=int, default=DEFAULT_PRE_ROLL_MS, help="pre-roll kept before speech onset, in milliseconds")
    argument_parser.add_argument("--min-utterance-ms", type=int, default=DEFAULT_MIN_UTTERANCE_MS, help="minimum speech duration for an utterance, in milliseconds")
    argument_parser.add_argument("--max-utterance-seconds", type=float, default=DEFAULT_MAX_UTTERANCE_SECONDS, help="maximum utterance duration in seconds")
    argument_parser.add_argument("--model", default=DEFAULT_MODEL, help="ASR model name")
    argument_parser.add_argument("--api-base-url", default=DEFAULT_API_BASE_URL, help="ASR API base URL")
    argument_parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="ASR API request timeout in seconds")
    argument_parser.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES, help="maximum retries for retryable ASR API errors")
    argument_parser.add_argument("--keywords", help="comma-separated keywords for biasing")
    argument_parser.add_argument("--biasing-threshold", type=float, help="biasing threshold, sent only together with --keywords")
    argument_parser.add_argument("--pw-cat-target", help="PipeWire target name or serial passed to pw-cat --target")


def validate_transcription_arguments(argument_parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if not math.isfinite(args.max_utterance_seconds) or args.max_utterance_seconds > 60.0:
        argument_parser.error("--max-utterance-seconds must be at most 60.0 seconds (the ASR API limit)")
    if args.timeout_seconds <= 0:
        argument_parser.error("--timeout-seconds must be positive")
    if args.max_retries < 0:
        argument_parser.error("--max-retries must not be negative")
    if args.biasing_threshold is not None and not 0.0 < args.biasing_threshold <= 1.0:
        argument_parser.error("--biasing-threshold must be greater than 0.0 and at most 1.0")


def build_argument_parser() -> argparse.ArgumentParser:
    argument_parser = argparse.ArgumentParser(description="Live speech recognition via PipeWire and the Sarashina ASR API")
    argument_parser.add_argument("--once", action="store_true", help="process the first utterance and exit")
    add_transcription_arguments(argument_parser)
    argument_parser.add_argument("--save-dir", type=Path, help="directory for saving segmented utterance WAV files")
    argument_parser.add_argument("--input-wav", type=Path, help="read PCM from a WAV file instead of the microphone")
    argument_parser.add_argument("--dry-run", action="store_true", help="segment utterances without calling the ASR API")
    argument_parser.add_argument("--verbose", action="store_true", help="print per-frame RMS levels to stderr")
    return argument_parser


def main(argv: list[str] | None = None) -> ExitCode:
    arguments = sys.argv[1:] if argv is None else list(argv)
    if arguments and arguments[0] in DAEMON_COMMAND_NAMES:
        from live_asr_daemon import main as run_daemon_main

        return run_daemon_main(arguments)
    argument_parser = build_argument_parser()
    args = argument_parser.parse_args(arguments)
    validate_transcription_arguments(argument_parser, args)
    try:
        segmenter = UtteranceSegmenter(
            threshold_rms=args.threshold_rms,
            silence_timeout_ms=args.silence_ms,
            pre_roll_ms=args.pre_roll_ms,
            min_utterance_ms=args.min_utterance_ms,
            max_utterance_seconds=args.max_utterance_seconds,
        )
    except ValueError as segmenter_error:
        argument_parser.error(str(segmenter_error))

    api_client: SarashinaAsrClient | None = None

    def handle_utterance(utterance_pcm: bytes) -> bool:
        if args.save_dir is not None:
            try:
                saved_wav_path = save_utterance_wav(utterance_pcm, args.save_dir)
                print(f"saved utterance WAV: {saved_wav_path}", file=sys.stderr)
            except OSError as save_error:
                print(f"failed to save utterance WAV: {save_error}", file=sys.stderr)
        if args.dry_run:
            duration_seconds = len(utterance_pcm) / (SAMPLE_RATE_HZ * SAMPLE_WIDTH_BYTES)
            print(f"utterance detected: {len(utterance_pcm)} bytes ({duration_seconds:.2f}s)", file=sys.stderr)
            return True
        if api_client is None:
            return False
        try:
            transcription = api_client.transcribe_pcm(utterance_pcm)
        except AsrApiError as api_error:
            status_prefix = f"HTTP {api_error.status_code}: " if api_error.status_code is not None else ""
            print(f"ASR API error: {status_prefix}{api_error}", file=sys.stderr)
            return False
        except ValueError as transcribe_error:
            print(f"failed to transcribe utterance: {transcribe_error}", file=sys.stderr)
            return False
        print(transcription.text, flush=True)
        return True

    pw_cat_process_holder: list[subprocess.Popen[bytes]] = []

    def handle_sigterm(signum: int, stack_frame: object) -> None:
        if pw_cat_process_holder:
            with contextlib.suppress(OSError):
                terminate_process_with_kill_fallback(pw_cat_process_holder[0])
        raise KeyboardInterrupt

    pw_cat_process: subprocess.Popen[bytes] | None = None
    frame_source: Iterator[bytes]
    try:
        if not args.dry_run:
            api_key = resolve_api_key()
            if not api_key:
                print(
                    "SARASHINA_API_KEY is not set. Set the SARASHINA_API_KEY environment variable "
                    "or add it to a .env file in the current directory.",
                    file=sys.stderr,
                )
                return ExitCode.INPUT_ERROR
            try:
                api_client = SarashinaAsrClient(
                    api_key,
                    base_url=args.api_base_url,
                    model=args.model,
                    keywords=parse_keywords(args.keywords),
                    biasing_threshold=args.biasing_threshold,
                    timeout_seconds=args.timeout_seconds,
                    max_retries=args.max_retries,
                )
            except ValueError as keyword_error:
                argument_parser.error(str(keyword_error))
        signal.signal(signal.SIGTERM, handle_sigterm)
        if args.input_wav is not None:
            frame_source = iter_wav_frames(args.input_wav)
        else:
            if shutil.which("pw-cat") is None:
                print(
                    "pw-cat was not found in PATH. Install PipeWire (which provides pw-cat) "
                    "or use --input-wav to read audio from a file instead.",
                    file=sys.stderr,
                )
                return ExitCode.INPUT_ERROR
            try:
                pw_cat_process = subprocess.Popen(
                    build_pw_cat_record_command(args.pw_cat_target),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                )
            except OSError as spawn_error:
                print(f"failed to start pw-cat: {spawn_error}", file=sys.stderr)
                return ExitCode.INPUT_ERROR
            pw_cat_process_holder.append(pw_cat_process)
            frame_source = iter_pw_cat_frames(pw_cat_process)
        with contextlib.closing(frame_source):
            return run_frame_loop(
                frame_source,
                segmenter,
                handle_utterance,
                stop_after_first_utterance=args.once,
                is_verbose=args.verbose,
            )
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return ExitCode.INTERRUPTED
    except (OSError, ValueError, wave.Error) as input_error:
        print(f"failed to read input audio: {input_error}", file=sys.stderr)
        return ExitCode.INPUT_ERROR
    finally:
        if pw_cat_process is not None:
            with contextlib.suppress(OSError):
                terminate_process_with_kill_fallback(pw_cat_process)
        if api_client is not None:
            api_client.close()


if __name__ == "__main__":
    sys.exit(main())
