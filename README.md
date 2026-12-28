# Codex Lite

Codex Lite は、WSL と Windows ネイティブの Codex を利用できる軽量な Windows デスクトップクライアントです。Windows 側の WPF アプリと、WSL または Windows 上で動く Python デーモンで構成されています。

Codex Desktop を WSL と組み合わせた際に、PC 全体が重くなることがあったため、日常的なチャット、履歴閲覧、プロジェクト切り替えに必要な機能を小さな構成で提供する目的で作りました。Codex 自体を再実装するものではなく、Codex CLI の `app-server` を実行エンジンとして使用します。

主な機能は次のとおりです。

- 複数プロジェクトとチャットの管理、既存のCodex履歴の選択取り込み、会話内検索（Ctrl+F）
- 新規チャット、実行中の追加指示、停止、送信キーの設定、ファイル・画像の添付
- 作業状況、ツール実行、回答のストリーミング表示
- 履歴を要約して同じチャットに引き継ぐ機能と、アーカイブ済み履歴の復元・削除
- OpenAI／DeepSeekのモデル選択、OpenAIの5時間・週間の残量履歴とプロジェクト別トークン使用量、DeepSeekの残高表示
- プロジェクト内のファイルツリー、プレビュー、Explorer・VS Codeとの連携
- 一定間隔・毎時・毎日のオートメーション。いずれも曜日と時間帯を指定可能
- オプションのクラウド同期。Web PWAから同じPCのチャットを閲覧・操作可能

詳しい動作とデータの扱いは [Codex Lite仕様書](codex-lite-spec.md)、クラウド同期の導入・認証・公開手順は [Codex Lite Remote](remote/README.md) を参照してください。

## 必要な環境

- Windows 11
- Windows側の .NET 8 Desktop Runtime（配布ZIPに .NET は同梱しません）
- WSLで使う場合は、WSL 2、既定のディストリビューション、WSL側の Python 3.11 以上・`venv`・`pip`・Codex CLI
- Windows単体で使う場合は、Windows版Codex CLI。Windows x64版にはPythonを同梱しており、WSLは不要です。
- クラウド同期を使う場合はWSLが必要です。WSL上で `node` を実行できるようにしてください。
- ソースからビルドする場合は、Windows側の .NET SDKと、WSL側のNode.js・npm（対応バージョンは [Codex Lite Remote](remote/README.md#開発環境とテスト) を参照）

Codex CLI はあらかじめユーザー自身で導入してください。サブスク認証はユーザー自身で行い、Codex Liteはその認証情報を読み取ったり、ログインを代行したりしません。別途設定されたOpenAI APIキーのみ、専用app-serverの認証に使用します。

## OpenAI APIキーの併用

OpenAIサブスクを残したままAPIも使う場合は、WSLの `~/.config/codex-lite/openai.env` に `OPENAI_API_KEY=...` の1行を保存します。次の手順ではキーをシェルの履歴に書かず、エディターで入力します。

```bash
install -d -m 700 ~/.config/codex-lite
(umask 077; touch ~/.config/codex-lite/openai.env)
chmod 600 ~/.config/codex-lite/openai.env
${EDITOR:-nano} ~/.config/codex-lite/openai.env
```

再起動後、送信欄で「プロバイダ → OpenAI API」を選び、使用するモデルを選択します。同じチャット内で「OpenAIサブスク」へ戻せます。API利用はOpenAI Platform側の利用となり、サブスク枠とは別です。`codex login --with-api-key` で通常のCodex認証を置き換える必要はありません。キーをチャット、クラウド同期設定、リポジトリには入れないでください。サブスク上限や認証失敗時に自動で切り替わることはありません。

## OpenCodeでOpenAI APIを使う

WSLにOpenCode v2をインストールし、OpenCode内の `/connect` で OpenAI の **APIキー認証** を設定します。Codex Liteの送信欄で「プロバイダ → OpenCode / OpenAI API」を選び、モデルを選択してください。デスクトップとWebのどちらから送っても、デスクトップ側のWSLで実行します。

この選択ではCodexを経由せず、[OpenCodeのローカルAPI](https://opencode.ai/docs/build/api)を使います。Codex Liteの `openai.env` やCodexのサブスク認証とは別です。特典キーは、このOpenCode側にのみ設定してください。同じチャット内で切り替えられますが、引き継ぐのは会話本文で、前の実行環境やツールの状態は引き継ぎません。

OpenCodeでも、実行中の追加指示、Codex Liteのオートメーション、アプリ再起動後の自動再開を使えます。追加指示は次のモデル呼び出しに反映され、実行中のコマンドを中断するものではありません。再起動時は完了済み・停止済みの実行に「つづけて」を送りません。

SSHを使う操作のために、OpenCodeはWSLログインシェルの `SSH_AUTH_SOCK` を引き継ぎます。SSHエージェントへの鍵の登録はWSL側で行ってください。

承認欄の「OpenCode標準」では、通常のコマンドや編集はOpenCode自身の権限ルールに従います。手動送信もオートメーションも同じ設定を使います。「承認を求める」では保存済みの許可を除き、引き続き都度確認します。保存範囲が明確な要求では「このプロジェクトで常に許可」を選べます。表示されたルールはOpenCode側に保存され、[OpenCodeの保存済み権限](https://opencode.ai/docs/build/api#permission)から確認・削除できます。Codex Lite独自の拒否は維持しますが、シェルはWSLユーザー権限で動き、Codexのサンドボックスは適用されません。

プロジェクト画面でプロバイダに「OpenCode / OpenAI API」を選ぶと、認証設定、最終実行、直近5時間・1週間のトークン使用量と1時間刻みの累積推定費用（USD）を確認できます。対象はそのプロジェクトでCodex Liteが記録した応答のみです。「OpenAI APIのクレジットを確認」はAPI組織の公式ページを開きます。推定費用はクレジット残高や請求額ではありません。

## DeepSeek APIキーの設定

DeepSeekを使用する場合は、WSL側の次のファイルにAPIキーを保存します。Windows側の `.codex` や、このリポジトリ内には保存しません。

```text
~/.config/codex-lite/deepseek.env
```

WSLのシェルで保存先を作成し、任意のエディターでファイルを開きます。

```bash
install -d -m 700 ~/.config/codex-lite
${EDITOR:-nano} ~/.config/codex-lite/deepseek.env
```

ファイルには次の1行を記載します。値の前後に引用符や空白を付けず、DeepSeekで発行したAPIキーへ置き換えてください。

```env
DEEPSEEK_API_KEY=sk-...
```

保存後、所有者以外が読めない権限にします。

```bash
chmod 600 ~/.config/codex-lite/deepseek.env
```

Codex Liteを再起動すると、モデル選択肢に `deepseek-v4-flash`、`deepseek-v4-pro`、画像入力対応の `deepseek-v4-flash-vision-exp` が表示されます。同じAPIキー、接続先、DeepSeekアカウント残高を使用し、チャットごとに切り替えられます。有効なキーを設定していなければ候補に表示されません。APIキーの値は診断画面やログへ表示しません。

## ビルド方法

初回はWSLのリポジトリ直下で、ロックファイルに従ってRemote Agentのビルド依存をインストールします。クラウド同期を使わない場合も、Windows版のビルドにはAgentのバンドルが必要です。

```bash
npm --prefix remote ci
```

配置や起動をせずにビルドする場合は、次を実行します。

```bash
npm --prefix remote run build:agent
'/mnt/c/Program Files/dotnet/dotnet.exe' build windows/CodexLite.sln
```

開発中は次の補助ターゲットを使います。先にビルドを完了し、成功後の配置処理は独立したWindowsプロセスへ引き渡します。出力一式を実行用ディレクトリの隣へ準備してから、実行中のCodex Liteへ更新のための正常終了を通知し、実行用ディレクトリを短時間で入れ替えます。その後、デスクトップの `Codex Lite` ショートカットを実行用ディレクトリへ向け、最新ビルドを起動します。Codex Lite自身から実行した場合も、独立した配置プロセスとの名前付きパイプ経由で自分自身を正常終了します。

```bash
make debug-build
```

このプロジェクトで「デプロイ」は、上記のデスクトップ版と同梱コンポーネントの更新・再起動に加えて、公開中のウェブ版から差分があるときの [Firebase Hosting更新](remote/README.md#firebaseの準備人間によるログインが必要) までを指します。未公開のウェブ変更がなければHostingは更新しません。

ビルド成果物と実行用ファイルは次の別々のディレクトリを使います。

```text
ビルド成果物: windows/CodexLite/bin/Debug/net8.0-windows/
実行用:       Windowsデスクトップ/Codex Lite/current/
前の版:       Windowsデスクトップ/Codex Lite/previous/
2世代前:      Windowsデスクトップ/Codex Lite/previous2/
更新準備用:   Windowsデスクトップ/Codex Lite/next/
手動復旧手順: Windowsデスクトップ/Codex Lite/recovery.txt
```

通常版を動かしたまま試験版を別置きする場合は、Windows PowerShellで `scripts/install-native-trial.ps1` を実行します。Remote Agentのビルド成果物が必要ですが、試験版にはAgentもクラウド同期設定も入れません。デスクトップの `Codex Lite Native Trial` に新規配置するだけで、どちらのアプリも終了・起動しません。試験版は専用のWindows UI状態とWSLホームを使用し、通常版の会話やログイン設定を引き継ぎません。

既存の試験版だけを更新して起動する場合は、`scripts/install-native-trial.ps1 -Update -Restart` を実行します。ビルド成功後に試験版だけを正常終了し、配置を確認して再起動します。通常版は閉じません。`-Restart` を省略した場合は、試験版を手動で閉じてから更新します。既存の `windows-runtime.json` は上書きしません。

WSLをデーモンとして使う試験版でWindows実行を使う場合は、`CodexLite.exe` の隣に `windows-runtime.json` を置きます。Windowsのファイルも `/mnt/c/...` 形式で指定します。このJSONにはキーやトークンを書きません。

```json
{
  "executable": "/mnt/c/path/to/codex.exe",
  "codexHome": "/mnt/c/path/to/codex-lite-native-home",
  "openAiApiHome": "/mnt/c/path/to/codex-lite-native-api-home"
}
```

入力欄の「実行環境」でWSLとWindowsを切り替えられます。WSL内のプロジェクトをWindowsで実行する場合は、`\\wsl.localhost\<ディストリビューション名>\…` 経由で同じフォルダーを使います。Windows版Codexのモデルと思考レベルは、選んだプロバイダから取得します。

### 実行環境・プロバイダごとの認証設定

| プロバイダ | WSL実行 | Windows実行（試験版） |
|---|---|---|
| OpenAIサブスク | WSL用のCodexホームで `codex login` | `windows-runtime.json` の `codexHome` を `CODEX_HOME` にしてWindows版 `codex.exe login` |
| OpenAI API | WSL用ホームの `.config/codex-lite/openai.env` に `OPENAI_API_KEY` | `openAiApiHome` を `CODEX_HOME` にしてWindows版 `codex.exe login --with-api-key`。キーは標準入力から渡す |
| DeepSeek API | WSL用ホームの `.config/codex-lite/deepseek.env` に `DEEPSEEK_API_KEY` | 未実装 |
| OpenCode | WSL版OpenCodeの `/connect` で設定 | 未実装 |

`openAiApiHome` はOpenAI APIを使うときだけ指定します。サブスク用の `codexHome` と同じフォルダーや、その親・子フォルダーを指定しないでください。APIキーを設定するときは、Windows PowerShellで `CODEX_HOME` にWindows形式の専用ホームを指定し、キーを貼り付ける箇所は `Read-Host -AsSecureString` にします。

```powershell
$env:CODEX_HOME = 'C:\path\to\codex-lite-native-api-home'
$codex = 'C:\path\to\codex.exe'
$key = Read-Host 'OpenAI API key' -AsSecureString
[System.Net.NetworkCredential]::new('', $key).Password | & $codex login --with-api-key
Remove-Variable key
```

WSL・Windows間で認証情報は共有しません。認証できない場合も、別の環境・プロバイダへ切り替えません。

### WSLを使わないWindows単体版（x64試験版）

通常のWindows x64配布版は、起動時に現在のWindowsユーザーの既定WSLディストリビューションを確認します。登録があれば `wsl --status` を確認してWSL版を起動し、登録がなければ同梱PythonでWindows単体起動します。登録済みのWSLの異常はエラーとして表示し、別のDBに自動で切り替えません。起動方法を固定したい場合は、同じフォルダーの `windows-only` マーカーでWindows単体に、起動引数 `--wsl` でWSLに指定できます。

Windows PowerShellで `scripts/install-native-trial.ps1 -WindowsOnly` を実行すると、既存の試験版フォルダー内に `Windows Only` を作ります。更新は `-WindowsOnly -Update -Restart` です。通常配布版・試験版とも、Windows単体起動にはWSLやシステム側のPythonは不要です。通常と同じくWindows Desktop Runtime (.NET 8) と、Windows版Codexが必要です。Pythonとデーモンの依存パッケージは同梱済みです。

別PCに渡すZIPは `scripts/package-windows-only.ps1 -InstallationDirectory <Windows Onlyのパス> -Archive <出力ZIP>` で作成します。個別設定と認証情報は含みません。同梱Pythonには[公式のWindows向けNuGet配布](https://docs.python.org/3/using/windows.html#the-nuget-org-packages)を使います。

`windows-only-runtime.example.json` を `windows-only-runtime.json` として保存し、`executable`、`codexHome`、必要な場合は `openAiApiHome` を `C:\\...` のようなWindows絶対パスで指定します。サブスクとAPIの認証手順は上の表と同じです。Windows単体版のDB・ログ・画面設定は `%LOCALAPPDATA%\CodexLiteWindows` に置き、WSL版とは共有しません。クラウド同期とWSL実行はこの構成では利用できません。

WSL版Codexをnvmなどでインストールしていて試験版が見つけられない場合は、試験版の専用ホーム（`~/.local/share/codex-lite-native-trial/home`）内の `.config/codex-lite/config.toml` に `codex_path = "/絶対パス/bin/codex"` を設定します。通常のWSLホームから認証情報はコピーしません。

オートメーションごとに「チャットに従う」「WSL」「Windows」を選べます。定期実行と「今すぐ実行」の両方に適用し、指定しても手動送信の実行環境は変わりません。既存のオートメーションの指定は「チャットに従う」です。チャットの実行環境をまだ保存していない場合は、従来どおりWSLで実行します。

Windows側の履歴候補は、試験版の専用ホームに接続したWindows版Codexから取得します。履歴読み込みでは選んだプロジェクトだけを取り込みます。Windows側でも履歴サイズ、アーカイブ済み履歴の復元、履歴の引き継ぎ、同一プロジェクト内のサブエージェント管理を利用できます。

デプロイ時は実行用と退避2世代の計最大3世代をフォルダーごと保持し、最古の退避1世代だけを削除します。各世代には `daemon/`、`remote-agent/`、設定済みの場合は `cloud-sync.json` を含む一式と、準備時刻・クライアント版・SHA256の `deployment-info.json` を残します。自動ロールバックはせず、配置失敗はログへ明示して停止します。

実行用・退避・更新準備・復旧手順は、すべて既存の `Codex Lite` フォルダー内に置き、デスクトップ直下に新たな項目を増やしません。旧来の親直下にEXEがある配置は、新方式の初回デプロイ時に内側へ移行し、ショートカットを `current/CodexLite.exe` へ更新します。

手動で前の版に戻すときは、アプリと関連デーモンを終了してから、`Codex Lite` 内で `current` → `swap`、`previous` → `current`、`swap` → `previous` の順に名前を変更します。`swap` が既にある場合は上書きせず中止してください。2世代前に戻す場合は `previous` を `previous2` に読み替えます。既存ショートカットは変更不要です。退避先のEXEを直接起動したり複数版を同時起動したりしないでください。

同じ手順を `Codex Lite/recovery.txt` にも配置するため、アプリが壊れても参照できます。原本は [手動復旧手順](scripts/deployment-recovery.txt) です。切り替わるのはプログラム一式であり、共通のWSL会話DB・履歴・設定・Codex本体は巻き戻りません。新しいDB形式に非対応の旧版は利用できない場合があります。

ビルド時には `CodexLite.exe`、`CodexLite.dll` に加え、`run-daemon.sh`、`daemon/`、接続先を内蔵しない `remote-agent/` と `cloud-sync.example.json` が出力先へコピーされます。同期機能の提供可否・Firebase接続先・OAuth設定は、実行用フォルダー直下の `cloud-sync.json` で指定します。ファイルがなければ同期は無効、設定画面の同期オン／オフの初期値もオフです。通常の配布物に社内設定を自動同梱せず、具体的な設定を同梱する場合はビルドスクリプトの `-CloudSyncConfigFile` で明示指定します。通常の配置更新ではインストール済み `cloud-sync.json` を保持します。詳細と旧方式からの移行手順は [remote/README.md](remote/README.md) を参照してください。実行中プロセスを止めるのは、準備済みディレクトリを実行用ディレクトリへ切り替える間だけです。配置結果とエラーは `runtime/deploy-debug.log` で確認できます。

配布用ReleaseビルドとZIPは次のターゲットで作成します（WSL側の `zip` が必要です）。既定の出力は `artifacts/CodexLite-v0.7.0-win-x64.zip` です。

```bash
make release-zip VERSION=0.7.0
```

## 起動方法

通常は `make debug-build` が配置と起動まで行います。手動で起動する場合は、Windowsデスクトップの `Codex Lite/current` にある `CodexLite.exe` を使います。旧配置からの初回移行前は親直下のEXEを使います。

```powershell
$installDirectory = Join-Path ([Environment]::GetFolderPath("Desktop")) "Codex Lite/current"
Start-Process (Join-Path $installDirectory "CodexLite.exe")
```

デスクトップショートカットも同じ実行用ファイルを参照します。`windows/CodexLite/bin` 内のビルド成果物を直接起動しません。

起動すると、アプリが `wsl.exe` 経由で同梱の `run-daemon.sh` を実行します。初回は WSL の `$HOME/.local/share/codex-lite/daemon-venv` に仮想環境を作成し、必要なPythonパッケージを導入するため、少し時間がかかることがあります。デーモン依存は Python 3.11以上の複数バージョンで動かしやすいよう、Starlette と標準 uvicorn を中心にした軽量構成です。以後は `pyproject.toml` が変わったときだけ再導入します。

終了時は操作を無効にして「終了処理中」と表示し、デーモンが終了してからウィンドウを閉じます。複数のWindowsクライアントがデーモンを共有している場合は、最後のクライアントだけがデーモンの終了を待ちます。

## デーモンだけを起動する方法

開発や調査のためにデーモンを単独起動できます。

```bash
cd daemon
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
CODEX_LITE_PORT=0 python -m codex_lite_daemon.main
```

空きポートで起動すると、標準出力へ次の形式で待受情報を1行出力します。以後のstdout/stderrはWSLの `~/.local/share/codex-lite/daemon.log` へ保存します。現行10MiB・退避 `daemon.previous.log` 10MiBの1世代、合計20MiB以内でローテーションし、巨大な既存ログも起動時に末尾だけを退避して縮小します。正常なHTTPアクセスログは保存せず、4xx/5xx・警告・例外は保持します。

```json
{"event":"ready","host":"127.0.0.1","port":41237,"pid":12345}
```

Codexを呼ばずに動作確認する場合は、疑似実行モードを使用できます。

```bash
CODEX_LITE_RUNNER=fake CODEX_LITE_PORT=0 python -m codex_lite_daemon.main
```

## テスト

```bash
python3 -m venv daemon/.venv
daemon/.venv/bin/python -m pip install -e 'daemon[dev]'
(cd daemon && .venv/bin/python -m pytest)
```

Web・Remote Agent・Firestore Rulesのテストは [Codex Lite Remote](remote/README.md#開発環境とテスト) を参照してください。
