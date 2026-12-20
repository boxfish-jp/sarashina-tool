# ASR Sarashina（Vicinae 拡張）

常駐している文字起こしサーバ（`asr-sarashina serve`）に接続し、話した内容をリアルタイムに表示する Vicinae 拡張です。

## 動作の流れ

1. コマンド「文字起こしを開始」を選ぶと、サーバへの購読（`subscribe`）が始まります
2. 「聞き取り中」の間、話した内容が画面に追記されます
3. 「止める」を押すと購読を終了します（以降の文字起こしは届きません）
4. 「コピー」でクリップボードへコピー、「再開」で再度購読、「クリア」で表示を消せます

購読している間だけサーバ側のマイクが動きます。サーバが起動していない場合はエラーが表示され、「再開」で接続し直せます。

サーバ側のキャプチャが終了すると「購読中（待機中）」と表示されます。購読は維持されたままなので、「聞き取りを再開」でキャプチャを再開できます。

## 必要なもの

- Vicinae
- 文字起こしサーバ: リポジトリのルートで `asr-sarashina serve` を起動しておく（または home-manager の systemd ユーザーサービス）
- Node.js 20 以上（開発・ビルド時のみ）

UI の表示・操作は実際の Vicinae 上では未検証です（ビルドと型チェックのみ確認済み）。

## 設定

拡張の設定（Preferences）の「ソケットパス」で接続先を指定できます。空の場合は `$XDG_RUNTIME_DIR/asr-sarashina.sock`（未設定時は `/tmp/asr-sarashina-<uid>.sock`）を使います。サーバを別のパスで起動した場合はここに合わせてください。

## 開発

リポジトリのルートで:

```bash
nix develop .#vicinae    # または Node.js 20 以上を用意
cd vicinae-extension
npm install
npm run dev              # Vicinae を起動した状態で実行する
```

型チェックとテスト:

```bash
npm run typecheck
npm test
```

## ビルドとインストール

npm でビルドする場合（`vicinae-extension` 内で実行）:

```bash
npm run build
```

Nix でビルドする場合（リポジトリのルートで実行。`result` はルートにできます）:

```bash
nix build .#vicinae-extension
```

どちらの成果物も `transcribe.js` / `package.json` / `assets/` という同じレイアウトです（npm は `vicinae-extension/dist/`、Nix はリポジトリのルートの `result`）。Vicinae の拡張ディレクトリへ配置してください:

```bash
mkdir -p ~/.local/share/vicinae/extensions/asr-sarashina
cp -r vicinae-extension/dist/* ~/.local/share/vicinae/extensions/asr-sarashina/
# または
cp -r result/* ~/.local/share/vicinae/extensions/asr-sarashina/
```

`nix build --no-link --print-out-paths` を使えば `result` シンボリックリンクを作らずに出力パスを取得できます。
