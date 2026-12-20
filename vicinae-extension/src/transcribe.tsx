import { useEffect, useRef, useState } from "react";
import {
  Action,
  ActionPanel,
  Clipboard,
  Detail,
  Icon,
  Toast,
  closeMainWindow,
  getPreferenceValues,
  showToast,
} from "@vicinae/api";
import {
  LiveAsrConnection,
  LiveAsrConnectionError,
  StatusEvent,
  resolveSocketPath,
} from "./live_asr_socket";

type SubscriptionStatus = "connecting" | "subscribed" | "stopped" | "error";

const SUBSCRIPTION_STATUS_LABELS: Record<SubscriptionStatus, string> = {
  connecting: "接続中",
  subscribed: "購読中",
  stopped: "停止",
  error: "エラー",
};

const MAX_TRANSCRIPT_COUNT = 200;

const describeConnectionError = (error: LiveAsrConnectionError): string => {
  switch (error.code) {
    case "ENOENT":
      return `ソケット ${error.socketPath} が見つかりません。asr-sarashina serve を起動してください。`;
    case "ECONNREFUSED":
      return `ソケット ${error.socketPath} に接続できません。asr-sarashina serve が動いているか確認してください。`;
    case "EACCES":
      return `ソケット ${error.socketPath} へのアクセスが拒否されました。`;
    default:
      return `ソケット ${error.socketPath} への接続に失敗しました: ${error.message}`;
  }
};

const describeSubscription = (subscriptionStatus: SubscriptionStatus, isTranscribing: boolean): string => {
  if (subscriptionStatus === "subscribed") {
    return isTranscribing ? "聞き取り中" : "購読中（待機中）";
  }
  return SUBSCRIPTION_STATUS_LABELS[subscriptionStatus];
};

export default function TranscribeCommand() {
  const [subscriptionStatus, setSubscriptionStatus] = useState<SubscriptionStatus>("connecting");
  const [isTranscribing, setIsTranscribing] = useState(false);
  const [transcripts, setTranscripts] = useState<string[]>([]);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const connectionRef = useRef<LiveAsrConnection | null>(null);
  const socketPath = resolveSocketPath(getPreferenceValues<Preferences>()["socket-path"] ?? "");

  const closeConnection = (): void => {
    const connection = connectionRef.current;
    connectionRef.current = null;
    connection?.close();
  };

  const startListening = (): void => {
    closeConnection();
    setSubscriptionStatus("connecting");
    setErrorMessage(null);
    const connection: LiveAsrConnection = new LiveAsrConnection({
      onTranscription: (event) => {
        if (connectionRef.current !== connection) {
          return;
        }
        setTranscripts((previousTranscripts) =>
          [...previousTranscripts, event.text].slice(-MAX_TRANSCRIPT_COUNT),
        );
      },
      onState: (event) => {
        if (connectionRef.current !== connection) {
          return;
        }
        setIsTranscribing(event.is_transcribing);
      },
      onError: (event) => {
        if (connectionRef.current !== connection) {
          return;
        }
        setErrorMessage(event.message);
        void showToast({
          title: "文字起こしサーバのエラー",
          message: event.message,
          style: Toast.Style.Failure,
        });
      },
      onStatus: (event: StatusEvent) => {
        if (connectionRef.current !== connection) {
          return;
        }
        void showToast({
          title: "サーバの状態",
          message: `購読者 ${event.subscriber_count} 人 / 文字起こし ${event.is_transcribing ? "実行中" : "停止中"}`,
        });
      },
      onClose: (error) => {
        if (connectionRef.current !== connection) {
          return;
        }
        connectionRef.current = null;
        setSubscriptionStatus(error === null ? "stopped" : "error");
        setIsTranscribing(false);
        if (error !== null) {
          setErrorMessage(describeConnectionError(error));
        }
      },
    });
    connectionRef.current = connection;
    connection
      .connect(socketPath)
      .then(() => {
        if (connectionRef.current !== connection) {
          return;
        }
        connection.subscribe();
        setSubscriptionStatus("subscribed");
      })
      .catch((error: unknown) => {
        if (connectionRef.current !== connection) {
          return;
        }
        connectionRef.current = null;
        setSubscriptionStatus("error");
        setErrorMessage(
          error instanceof LiveAsrConnectionError ? describeConnectionError(error) : String(error),
        );
      });
  };

  const stopListening = (): void => {
    closeConnection();
    setSubscriptionStatus("stopped");
    setIsTranscribing(false);
    setErrorMessage(null);
  };

  const resumeListening = (): void => {
    const connection = connectionRef.current;
    if (connection === null) {
      startListening();
      return;
    }
    connection.subscribe();
    setSubscriptionStatus("subscribed");
    setErrorMessage(null);
  };

  useEffect(() => {
    startListening();
    return () => closeConnection();
  }, []);

  const transcriptText = transcripts.join("");
  const transcriptSection =
    transcripts.length > 0 ? transcriptText : "_まだ文字起こしはありません。話しかけてください。_";
  const markdown = [
    `# ${describeSubscription(subscriptionStatus, isTranscribing)}`,
    errorMessage !== null ? `> ⚠️ ${errorMessage}` : "",
    transcriptSection,
  ]
    .filter((section) => section.length > 0)
    .join("\n\n");
  const canStop = subscriptionStatus === "subscribed" || subscriptionStatus === "connecting";

  const copyTranscriptAndClear = async (): Promise<boolean> => {
    try {
      await Clipboard.copy(transcriptText);
      setTranscripts([]);
      return true;
    } catch (copyError) {
      await showToast({
        title: "コピーに失敗しました",
        message: String(copyError),
        style: Toast.Style.Failure,
      });
      return false;
    }
  };

  const copyThenStopListening = async (): Promise<void> => {
    if (transcriptText.length > 0) {
      const isCopied = await copyTranscriptAndClear();
      if (!isCopied) {
        return;
      }
    }
    stopListening();
    await closeMainWindow();
  };

  const copyThenCloseWindow = async (): Promise<void> => {
    const isCopied = await copyTranscriptAndClear();
    if (isCopied) {
      await closeMainWindow();
    }
  };

  return (
    <Detail
      markdown={markdown}
      metadata={
        <Detail.Metadata>
          <Detail.Metadata.Label
            title="購読"
            text={SUBSCRIPTION_STATUS_LABELS[subscriptionStatus]}
          />
          <Detail.Metadata.Label
            title="サーバの文字起こし"
            text={isTranscribing ? "実行中" : "停止中"}
          />
          <Detail.Metadata.Label title="ソケット" text={socketPath} />
          <Detail.Metadata.Label title="発言数" text={String(transcripts.length)} />
        </Detail.Metadata>
      }
      actions={
        <ActionPanel>
          {canStop ? (
            <Action
              title="コピーして終了"
              icon={Icon.CopyClipboard}
              onAction={copyThenStopListening}
            />
          ) : (
            <Action title="再開" icon={Icon.Play} onAction={resumeListening} />
          )}
          {canStop ? (
            <Action
              title="止める"
              icon={Icon.Stop}
              shortcut={{ key: "enter", modifiers: ["shift"] }}
              onAction={stopListening}
            />
          ) : null}
          {subscriptionStatus === "subscribed" && !isTranscribing ? (
            <Action title="聞き取りを再開" icon={Icon.Play} onAction={resumeListening} />
          ) : null}
          {!canStop && transcriptText.length > 0 ? (
            <Action
              title="コピー"
              icon={Icon.CopyClipboard}
              shortcut={{ key: "enter", modifiers: ["shift"] }}
              onAction={copyThenCloseWindow}
            />
          ) : null}
          {transcripts.length > 0 ? (
            <Action title="クリア" icon={Icon.Trash} onAction={() => setTranscripts([])} />
          ) : null}
          <Action
            title="状態を確認"
            icon={Icon.Info}
            onAction={() => connectionRef.current?.requestStatus()}
          />
        </ActionPanel>
      }
    />
  );
}
