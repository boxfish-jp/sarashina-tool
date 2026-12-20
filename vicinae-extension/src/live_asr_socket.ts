import { Socket, createConnection } from "node:net";

const MAX_LINE_LENGTH = 64 * 1024;

export type TranscriptionEvent = {
  type: "transcription";
  text: string;
  finished_at: string;
  duration_seconds: number;
};

export type StateEvent = {
  type: "state";
  is_transcribing: boolean;
};

export type ErrorEvent = {
  type: "error";
  message: string;
};

export type StatusEvent = {
  type: "status";
  is_transcribing: boolean;
  subscriber_count: number;
  socket_path: string;
};

export type LiveAsrEvent = TranscriptionEvent | StateEvent | ErrorEvent | StatusEvent;

export class LiveAsrConnectionError extends Error {
  readonly code: string | null;
  readonly socketPath: string;

  constructor(code: string | null, socketPath: string, detail: string) {
    super(detail);
    this.name = "LiveAsrConnectionError";
    this.code = code;
    this.socketPath = socketPath;
  }
}

export type LiveAsrHandlers = {
  onTranscription: (event: TranscriptionEvent) => void;
  onState: (event: StateEvent) => void;
  onError: (event: ErrorEvent) => void;
  onStatus: (event: StatusEvent) => void;
  onClose: (error: LiveAsrConnectionError | null) => void;
};

type ClientMessage = { type: "subscribe" } | { type: "unsubscribe" } | { type: "status" };

type ConnectionState = { kind: "idle" } | { kind: "open"; socket: Socket } | { kind: "closed" };

type LineBuffer = { kind: "line"; text: string } | { kind: "discarding" };

export const resolveSocketPath = (socketPathPreference: string): string => {
  const trimmedPreference = socketPathPreference.trim();
  if (trimmedPreference.length > 0) {
    return trimmedPreference;
  }
  const runtimeDirectory = (process.env.XDG_RUNTIME_DIR ?? "").trim();
  if (runtimeDirectory.length > 0) {
    return `${runtimeDirectory}/asr-sarashina.sock`;
  }
  const userId = typeof process.getuid === "function" ? process.getuid() : 0;
  return `/tmp/asr-sarashina-${userId}.sock`;
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null;

export const parseServerEvent = (line: string): LiveAsrEvent | null => {
  let parsedLine: unknown;
  try {
    parsedLine = JSON.parse(line);
  } catch {
    return null;
  }
  if (!isRecord(parsedLine)) {
    return null;
  }
  switch (parsedLine.type) {
    case "transcription":
      if (
        typeof parsedLine.text === "string" &&
        typeof parsedLine.finished_at === "string" &&
        typeof parsedLine.duration_seconds === "number"
      ) {
        return {
          type: "transcription",
          text: parsedLine.text,
          finished_at: parsedLine.finished_at,
          duration_seconds: parsedLine.duration_seconds,
        };
      }
      return null;
    case "state":
      if (typeof parsedLine.is_transcribing === "boolean") {
        return { type: "state", is_transcribing: parsedLine.is_transcribing };
      }
      return null;
    case "error":
      if (typeof parsedLine.message === "string") {
        return { type: "error", message: parsedLine.message };
      }
      return null;
    case "status":
      if (
        typeof parsedLine.is_transcribing === "boolean" &&
        typeof parsedLine.subscriber_count === "number" &&
        typeof parsedLine.socket_path === "string"
      ) {
        return {
          type: "status",
          is_transcribing: parsedLine.is_transcribing,
          subscriber_count: parsedLine.subscriber_count,
          socket_path: parsedLine.socket_path,
        };
      }
      return null;
    default:
      return null;
  }
};

export class LiveAsrConnection {
  private _connectionState: ConnectionState = { kind: "idle" };
  private _lineBuffer: LineBuffer = { kind: "line", text: "" };
  private readonly _handlers: LiveAsrHandlers;

  constructor(handlers: LiveAsrHandlers) {
    this._handlers = handlers;
  }

  connect = (socketPath: string): Promise<void> => {
    this._teardown();
    this._lineBuffer = { kind: "line", text: "" };
    const socket = createConnection({ path: socketPath });
    this._connectionState = { kind: "open", socket };
    socket.setEncoding("utf8");
    return new Promise((resolve, reject) => {
      let hasConnected = false;
      socket.once("connect", () => {
        hasConnected = true;
        resolve();
      });
      socket.on("error", (error: NodeJS.ErrnoException) => {
        if (!this._isCurrentSocket(socket)) {
          return;
        }
        const connectionError = new LiveAsrConnectionError(
          error.code ?? null,
          socketPath,
          error.message,
        );
        if (hasConnected) {
          this._handleClose(socket, connectionError);
        } else {
          this._connectionState = { kind: "closed" };
          socket.destroy();
          reject(connectionError);
        }
      });
      socket.on("data", (chunk: string) => this._consumeChunk(socket, chunk));
      socket.on("close", () => this._handleClose(socket, null));
    });
  };

  subscribe = (): void => this._send({ type: "subscribe" });

  unsubscribe = (): void => this._send({ type: "unsubscribe" });

  requestStatus = (): void => this._send({ type: "status" });

  close = (): void => {
    const connectionState = this._connectionState;
    if (connectionState.kind !== "open") {
      return;
    }
    this._send({ type: "unsubscribe" });
    this._connectionState = { kind: "closed" };
    connectionState.socket.end();
  };

  private _isCurrentSocket = (socket: Socket): boolean =>
    this._connectionState.kind === "open" && this._connectionState.socket === socket;

  private _teardown = (): void => {
    const connectionState = this._connectionState;
    if (connectionState.kind !== "open") {
      return;
    }
    this._connectionState = { kind: "closed" };
    connectionState.socket.destroy();
  };

  private _send = (message: ClientMessage): void => {
    const connectionState = this._connectionState;
    if (connectionState.kind !== "open") {
      return;
    }
    connectionState.socket.write(`${JSON.stringify(message)}\n`);
  };

  private _handleClose = (socket: Socket, error: LiveAsrConnectionError | null): void => {
    if (!this._isCurrentSocket(socket)) {
      return;
    }
    this._connectionState = { kind: "closed" };
    this._flushLineBuffer();
    this._handlers.onClose(error);
  };

  private _flushLineBuffer = (): void => {
    const lineBuffer = this._lineBuffer;
    this._lineBuffer = { kind: "line", text: "" };
    if (lineBuffer.kind === "line") {
      const trimmedLine = lineBuffer.text.trim();
      if (trimmedLine.length > 0) {
        this._dispatchLine(trimmedLine);
      }
    }
  };

  private _consumeChunk = (socket: Socket, chunk: string): void => {
    if (!this._isCurrentSocket(socket)) {
      return;
    }
    let remainingText = this._lineBuffer.kind === "discarding" ? "" : this._lineBuffer.text;
    let isDiscarding = this._lineBuffer.kind === "discarding";
    remainingText += chunk;
    let newlineIndex = remainingText.indexOf("\n");
    while (newlineIndex >= 0) {
      const line = remainingText.slice(0, newlineIndex);
      remainingText = remainingText.slice(newlineIndex + 1);
      if (isDiscarding) {
        isDiscarding = false;
      } else if (line.length <= MAX_LINE_LENGTH) {
        const trimmedLine = line.trim();
        if (trimmedLine.length > 0) {
          this._dispatchLine(trimmedLine);
        }
      }
      newlineIndex = remainingText.indexOf("\n");
    }
    this._lineBuffer =
      isDiscarding || remainingText.length > MAX_LINE_LENGTH
        ? { kind: "discarding" }
        : { kind: "line", text: remainingText };
  };

  private _dispatchLine = (line: string): void => {
    const event = parseServerEvent(line);
    if (event === null) {
      return;
    }
    switch (event.type) {
      case "transcription":
        this._handlers.onTranscription(event);
        return;
      case "state":
        this._handlers.onState(event);
        return;
      case "error":
        this._handlers.onError(event);
        return;
      case "status":
        this._handlers.onStatus(event);
        return;
    }
  };
}
