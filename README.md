# ASR Sarashina

PipeWire 経由でマイク入力を受け取り、1 発言ずつ音声認識して、結果テキストを `stdout` に出力します。常駐サーバとして起動し、複数のクライアントで結果を共有することもできます。

## 必要なもの

- Sarashina の API キー([取得ページ](https://chat.sarashina.ai/dashboard/api-keys))
- Linux + PipeWire(`pw-cat` を使います)
- Python 3.10 以上と `requests`・`python-dotenv`(`nix develop` 経由を推奨します。Nix 経由の場合は用意されるので不要です。system の Python を使う場合は `pip install requests python-dotenv` が必要です)

## 使い方

このリポジトリのフォルダで実行し、続くコマンドはそのシェル(`nix develop` で入ったシェル)内で実行してください。
Nix が無い環境では、system の Python 3.10 以上と PipeWire が必要です。

```bash
nix develop
```

キャッシュに書けない環境では、キャッシュの置き場を次のように指定してください(通常のターミナルでは不要です)。

```bash
NIX_CACHE_HOME=$PWD/.nix-cache nix develop
```

`nix develop` に入らずに直接実行することもできます。引数は `--` の後に渡します。

```bash
nix run .
nix run . -- --once
```

API キーは環境変数で設定します。

```bash
export SARASHINA_API_KEY=<your-api-key>
```

代わりに、実行するディレクトリ(このリポジトリのフォルダ)の `.env` に次の 1 行を書いても構いません(`KEY=value` 形式でも、`export KEY=value` 形式でも動きます)。

```text
export SARASHINA_API_KEY=<your-api-key>
```

起動すると、マイクの発言を聞き続けて、発言ごとに結果を `stdout` に出力します。送信・認識の間は次の発言を拾えません。

```bash
python3 live_asr.py
```

最初の 1 発言だけを処理して終了したい場合は `--once` を付けます。

```bash
python3 live_asr.py --once
```

`Ctrl-C` で終了します。結果だけをファイルに残したい場合は `stdout` をリダイレクトしてください。

```bash
python3 live_asr.py --once > result.txt
```

## 閾値の調整

音が拾えないときは `--threshold-rms` を下げ、無音を発言と誤認するときは上げてください。まず `--verbose` でフレームのレベルを見ると調整しやすくなります。

```bash
python3 live_asr.py --verbose --threshold-rms 0.05 --once
```

## 試運転

API を呼ばずに切り取りだけを確認する場合は `--dry-run` を使います。API キーは不要です。

```bash
python3 live_asr.py --dry-run --once
```

録音済みの WAV ファイルから入力する場合は `--input-wav` を使います。16kHz モノラル 16bit の WAV を指定してください(例: `sample.wav` の部分を、実際に使いたい WAV ファイルへのパスに置き換えてください)。

```bash
python3 live_asr.py --input-wav sample.wav --dry-run
```

## 常駐サーバ

1 つ起動しておくと、複数のプログラムが同時に文字起こしを受け取れます。購読しているクライアントが 1 つ以上ある間だけマイクを聞き、最後の購読者がいなくなると止まります(開始・停止の別コマンドはありません)。

```bash
nix run . -- serve
```

別の端末から購読すると、結果が表示されます。

```bash
nix run . -- listen
nix run . -- listen --json
```

`listen` は既定では認識テキストだけを `stdout` に、状態やエラーを `stderr` に出します。`--json` を付けるとイベントを JSON Lines のまま出力します。接続を切ると購読は解除されます。

状態を確認するには:

```bash
nix run . -- status
```

出力例:

```text
transcribing: True  subscribers: 1  socket: /run/user/1000/asr-sarashina.sock
```

ソケットは既定で `$XDG_RUNTIME_DIR/asr-sarashina.sock`(未設定なら `/tmp/asr-sarashina-<uid>.sock`)に作られ、所有者だけがアクセスできます。`--socket-path` で変更できます。同じソケットで 2 つ目のサーバを起動すると失敗します。

マイクを指定する場合:

```bash
nix run . -- serve --pw-cat-target "マイクのノード名"
```

ターゲットには `wpctl status` に表示される番号やノード名を指定します。キャプチャが終了した後は、再度 `subscribe` するか `listen` を繋ぎ直すと再開します。

### プロトコル

Unix ドメインソケット上の JSON Lines(1 行 1 メッセージ、1 行の上限は 64KiB)です。

クライアント → サーバ:

- `{"type": "subscribe"}` 購読を開始する(購読中はマイクが動きます)
- `{"type": "unsubscribe"}` 購読を終了する
- `{"type": "status"}` 状態を問い合わせる

サーバ → クライアント:

- `{"type": "transcription", "text": "...", "finished_at": "2026-12-19T18:30:00+09:00", "duration_seconds": 1.7}` 認識結果。`finished_at` は ISO8601(タイムゾーン付き)、`duration_seconds` は秒単位の長さ
- `{"type": "state", "is_transcribing": true}` キャプチャの開始・終了時と、購読したときに届く
- `{"type": "status", "is_transcribing": true, "subscriber_count": 2, "socket_path": "..."}`
- `{"type": "error", "message": "..."}`

### home-manager で常駐させる

外側の flake に input を追加します。

```nix
{
  inputs.asr-sarashina.url = "path:/path/to/asr-test";
}
```

`inputs` は home-manager のモジュール引数に標準では存在しないので、`extraSpecialArgs` などで渡します。

```nix
# 外側の flake.nix
{
  outputs = { home-manager, asr-sarashina, ... }: {
    homeConfigurations.example = home-manager.lib.homeManagerConfiguration {
      # pkgs = ...;
      modules = [ ./home.nix ];
      extraSpecialArgs = { inherit asr-sarashina; };
    };
  };
}
```

`imports` に追加すると、systemd のユーザーサービスとして常駐できます。

```nix
# home.nix
{ asr-sarashina, ... }:
{
  imports = [ asr-sarashina.homeModules.default ];
  services.asr-sarashina = {
    enable = true;
    pwCatTarget = "alsa_input.usb-Roland_TRI-CAPTURE-00.iec958-stereo";
    workingDirectory = "/path/to/asr-test";
  };
}
```

`workingDirectory` は `.env` を置くディレクトリを指定します。デーモン自身が API キーを読みます。`.env` は `chmod 600` にしてください。

`environmentFile` を使う場合、systemd は `export KEY=value` 形式を解釈しないので、`KEY=value` 形式のファイルを絶対パスで指定します。`./.env` のような Nix パスを渡すと全ユーザーが読める Nix ストアにコピーされるため、`/run/user/<uid>/asr-sarashina.env` などストア外に置いてください。`$HOME` は systemd では展開されません。

`socketPath` を変えた場合は、`listen` / `status` にも `--socket-path` を指定してください。

Vicinae 拡張も home-manager で登録できます。

```nix
services.asr-sarashina = {
  enable = true;
  vicinaeExtension.enable = true;
  # vicinaeExtension.directoryName = "asr-sarashina-0";
};
```

`home-manager switch` の後、`~/.local/share/vicinae/extensions/asr-sarashina-0` が Nix ストアへのリンクとして現れます。Vicinae が起動中なら再起動して読み込ませてください。`vici develop` の開発セッションは既定で `asr-sarashina` ディレクトリを使うため、衝突を避けて `directoryName` の既定値を `asr-sarashina-0` にしています。ソケットパスなどの拡張の設定は Vicinae の UI から行ってください。

`Install.WantedBy` により activation で自動起動するので、通常は次のとおりです。

```bash
home-manager switch
systemctl --user status asr-sarashina.service
journalctl --user -u asr-sarashina
asr-sarashina listen
asr-sarashina status
```

手動で起動する場合は `systemctl --user start asr-sarashina.service` です。

以前の `services.live-asr` / `live-asr.service` / `live-asr.sock` から移行する場合は、先に旧ユニットを停止・無効化してください（`systemctl --user disable --now live-asr.service`）。

CLI のオプションは `--help`、home-manager モジュールのオプションは home-manager のマニュアルで確認できます。

```bash
python3 live_asr.py --help
python3 live_asr.py serve --help
```

## Vicinae 拡張

`vicinae-extension/` に Vicinae 用の拡張があります。詳しくは [vicinae-extension/README.md](vicinae-extension/README.md) を参照してください。

```bash
nix build .#vicinae-extension
```
