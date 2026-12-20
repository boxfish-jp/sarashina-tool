import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { Server, Socket, createServer } from "node:net";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import {
  LiveAsrConnection,
  LiveAsrConnectionError,
  StatusEvent,
  parseServerEvent,
  resolveSocketPath,
} from "./live_asr_socket";

type TestServer = {
  socketPath: string;
  receivedMessages: string[];
  clientSockets: Socket[];
  sendToClient: (data: string | Buffer) => void;
  closeClient: () => void;
  stop: () => Promise<void>;
};

type RecordingConnection = {
  connection: LiveAsrConnection;
  transcriptions: string[];
  states: boolean[];
  errors: string[];
  statuses: StatusEvent[];
  closes: (LiveAsrConnectionError | null)[];
};

const waitFor = async (condition: () => boolean, timeoutMillis = 2000): Promise<void> => {
  const deadline = Date.now() + timeoutMillis;
  while (!condition()) {
    if (Date.now() > deadline) {
      throw new Error("condition was not met in time");
    }
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
};

const startTestServer = async (): Promise<TestServer> => {
  const directory = mkdtempSync(join(tmpdir(), "asr-sarashina-extension-test-"));
  const socketPath = join(directory, "test.sock");
  const receivedMessages: string[] = [];
  const clientSockets: Socket[] = [];
  const server: Server = createServer((socket) => {
    socket.setEncoding("utf8");
    clientSockets.push(socket);
    socket.on("data", (chunk: string) => {
      receivedMessages.push(...chunk.split("\n").filter((line) => line.length > 0));
    });
    socket.on("close", () => {
      const socketIndex = clientSockets.indexOf(socket);
      if (socketIndex >= 0) {
        clientSockets.splice(socketIndex, 1);
      }
    });
  });
  await new Promise<void>((resolve) => server.listen(socketPath, resolve));
  return {
    socketPath,
    receivedMessages,
    clientSockets,
    sendToClient: (data) => clientSockets[0]?.write(data),
    closeClient: () => clientSockets[0]?.destroy(),
    stop: async () => {
      for (const socket of [...clientSockets]) {
        socket.destroy();
      }
      await new Promise<void>((resolve) => server.close(() => resolve()));
      rmSync(directory, { recursive: true, force: true });
    },
  };
};

const createRecordingConnection = (): RecordingConnection => {
  const transcriptions: string[] = [];
  const states: boolean[] = [];
  const errors: string[] = [];
  const statuses: StatusEvent[] = [];
  const closes: (LiveAsrConnectionError | null)[] = [];
  const connection = new LiveAsrConnection({
    onTranscription: (event) => transcriptions.push(event.text),
    onState: (event) => states.push(event.is_transcribing),
    onError: (event) => errors.push(event.message),
    onStatus: (event) => statuses.push(event),
    onClose: (error) => closes.push(error),
  });
  return { connection, transcriptions, states, errors, statuses, closes };
};

const transcriptionLine = (text: string): string =>
  `${JSON.stringify({
    type: "transcription",
    text,
    finished_at: "2026-12-20T22:00:00+09:00",
    duration_seconds: 1.2,
  })}\n`;

let testServer: TestServer;

beforeEach(async () => {
  testServer = await startTestServer();
});

afterEach(async () => {
  await testServer.stop();
});

describe("parseServerEvent", () => {
  it("有効なイベントをパースする", () => {
    const event = parseServerEvent(JSON.stringify({ type: "state", is_transcribing: true }));
    expect(event).toEqual({ type: "state", is_transcribing: true });
  });

  it("不正な JSON・未知の type・不正な payload は null を返す", () => {
    expect(parseServerEvent("not json")).toBeNull();
    expect(parseServerEvent(JSON.stringify({ type: "unknown" }))).toBeNull();
    expect(parseServerEvent(JSON.stringify({ type: "state" }))).toBeNull();
    expect(
      parseServerEvent(
        JSON.stringify({ type: "transcription", text: 1, finished_at: "x", duration_seconds: 1 }),
      ),
    ).toBeNull();
  });
});

describe("LiveAsrConnection", () => {
  it("transcription 行を受信する", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    testServer.sendToClient(transcriptionLine("こんにちは"));
    await waitFor(() => recording.transcriptions.length === 1);
    expect(recording.transcriptions).toEqual(["こんにちは"]);
    recording.connection.close();
  });

  it("UTF-8 マルチバイトがチャンク境界で分割されても受信できる", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    const lineBytes = Buffer.from(transcriptionLine("こんにちは"), "utf8");
    const splitIndex = lineBytes.indexOf(Buffer.from("ん", "utf8")) + 1;
    testServer.sendToClient(lineBytes.subarray(0, splitIndex));
    await new Promise((resolve) => setTimeout(resolve, 20));
    testServer.sendToClient(lineBytes.subarray(splitIndex));
    await waitFor(() => recording.transcriptions.length === 1);
    expect(recording.transcriptions).toEqual(["こんにちは"]);
    recording.connection.close();
  });

  it("64KiB を超える行を破棄して次の行を受信する", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    testServer.sendToClient(`${"x".repeat(70000)}\n`);
    testServer.sendToClient(transcriptionLine("次の行"));
    await waitFor(() => recording.transcriptions.length === 1);
    expect(recording.transcriptions).toEqual(["次の行"]);
    recording.connection.close();
  });

  it("改行なしの最終行を close 時に処理する", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    testServer.sendToClient(
      JSON.stringify({
        type: "transcription",
        text: "最終行",
        finished_at: "2026-12-20T22:00:00+09:00",
        duration_seconds: 1.0,
      }),
    );
    testServer.closeClient();
    await waitFor(() => recording.closes.length === 1);
    expect(recording.transcriptions).toEqual(["最終行"]);
    expect(recording.closes[0]).toBeNull();
  });

  it("state と status イベントをハンドラへ渡す", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    testServer.sendToClient(`${JSON.stringify({ type: "state", is_transcribing: true })}\n`);
    testServer.sendToClient(
      `${JSON.stringify({
        type: "status",
        is_transcribing: true,
        subscriber_count: 2,
        socket_path: "/tmp/live.sock",
      })}\n`,
    );
    await waitFor(() => recording.states.length === 1 && recording.statuses.length === 1);
    expect(recording.states).toEqual([true]);
    expect(recording.statuses[0]?.subscriber_count).toBe(2);
    recording.connection.close();
  });

  it("close は冪等で unsubscribe を送ってから切断する", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    recording.connection.subscribe();
    await waitFor(() => testServer.receivedMessages.length === 1);
    recording.connection.close();
    recording.connection.close();
    await waitFor(() => testServer.clientSockets.length === 0);
    expect(testServer.receivedMessages).toEqual([
      JSON.stringify({ type: "subscribe" }),
      JSON.stringify({ type: "unsubscribe" }),
    ]);
  });

  it("二重 connect で古いソケットを残さない", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    await waitFor(() => testServer.clientSockets.length === 1);
    await recording.connection.connect(testServer.socketPath);
    await waitFor(() => testServer.clientSockets.length === 1);
    recording.connection.subscribe();
    await waitFor(() => testServer.receivedMessages.length === 1);
    recording.connection.close();
  });

  it("close 後に再接続して subscribe が届く", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    recording.connection.close();
    await waitFor(() => testServer.clientSockets.length === 0);
    await recording.connection.connect(testServer.socketPath);
    recording.connection.subscribe();
    await waitFor(() =>
      testServer.receivedMessages.includes(JSON.stringify({ type: "subscribe" })),
    );
    recording.connection.close();
  });

  it("close 後に届いたイベントを無視する", async () => {
    const recording = createRecordingConnection();
    await recording.connection.connect(testServer.socketPath);
    recording.connection.close();
    await waitFor(() => testServer.receivedMessages.length === 1);
    testServer.sendToClient(transcriptionLine("無視される"));
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(recording.transcriptions).toEqual([]);
  });

  it("存在しないソケットへの接続は構造化エラーになる", async () => {
    const recording = createRecordingConnection();
    const missingSocketPath = join(dirname(testServer.socketPath), "missing.sock");
    await expect(recording.connection.connect(missingSocketPath)).rejects.toMatchObject({
      code: "ENOENT",
      socketPath: missingSocketPath,
    });
  });
});

describe("resolveSocketPath", () => {
  const originalRuntimeDirectory = process.env.XDG_RUNTIME_DIR;

  afterEach(() => {
    if (originalRuntimeDirectory === undefined) {
      delete process.env.XDG_RUNTIME_DIR;
    } else {
      process.env.XDG_RUNTIME_DIR = originalRuntimeDirectory;
    }
  });

  it("指定値と空白のみの指定を解決する", () => {
    process.env.XDG_RUNTIME_DIR = "/run/user/1000";
    expect(resolveSocketPath("  ")).toBe("/run/user/1000/asr-sarashina.sock");
    expect(resolveSocketPath("/custom/live.sock")).toBe("/custom/live.sock");
  });

  it("XDG_RUNTIME_DIR が無い場合は uid 付きの tmp に倒す", () => {
    delete process.env.XDG_RUNTIME_DIR;
    const userId = typeof process.getuid === "function" ? process.getuid() : 0;
    expect(resolveSocketPath("")).toBe(`/tmp/asr-sarashina-${userId}.sock`);
  });
});
