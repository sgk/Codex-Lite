# Codex Lite はじめてのセットアップ

Windows 11（x64）で、配布ZIPから Codex Lite v0.7.0 を使い始める手順です。Codex Liteはチャット画面を提供するアプリで、実際に応答する **OpenAI Codex CLI** は別途インストールします。このガイドでは、Codexを利用できるChatGPTアカウントでログインします。APIキーやクラウド同期の設定は不要です。

## 1. ダウンロードして展開する

1. [GitHub Releases](https://github.com/sgk/Codex-Lite/releases/tag/v0.7.0) の **Assets** から `CodexLite-v0.7.0-win-x64.zip` をダウンロードします。`Source code` ではありません。
2. ZIPを右クリックして **すべて展開** を選び、今後も使う場所（例：`C:\Apps\Codex Lite`）に展開します。ZIPの中から直接起動したり、`CodexLite.exe` だけを取り出したりせず、同梱ファイルは同じフォルダーに残してください。
3. [Microsoftの .NET 8 ダウンロードページ](https://dotnet.microsoft.com/ja-jp/download/dotnet/8.0) から **.NET Desktop Runtime 8.0** の **Windows x64 インストーラー**を入れます。すでに入っていれば不要です。SDKは不要です。

## 2. Codexを準備する

Codex Liteは、現在のWindowsユーザーに**既定のWSLディストリビューションが登録済みならWSL**、未登録なら**Windows単体**で起動します。WSLはWindows上でLinuxを使う仕組みです。すでにUbuntuなどをWSLで日常的に使っている方は「WSLで使う」へ、このアプリのためにWSLを入れたくない方は「Windows単体で使う」へ進んでください。

### Windows単体で使う

1. [OpenAI公式のCodex CLIインストール手順](https://github.com/openai/codex#installing-and-running-codex-cli) の **Windows向けのスタンドアロンインストーラー** を使います。完了したらPowerShellを開き直し、`codex --version` で確認します。Pythonのインストールは不要です。
2. PowerShellで、`CodexLite.exe` がある展開先に移動します。次の `C:\Apps\Codex Lite` は実際の展開先に置き換えてください。下のコマンドは展開先の雛形を基に設定を作り、Codex Lite専用の保存先を使ってログインします。

   ```powershell
   Set-Location 'C:\Apps\Codex Lite'
   $codexExe = (Get-Command codex.exe -CommandType Application -ErrorAction Stop).Source
   $codexLiteLoginHome = Join-Path $env:LOCALAPPDATA 'CodexLiteWindows\codex-home'
   $settingsPath = Join-Path (Get-Location).Path 'windows-only-runtime.json'
   if (Test-Path -LiteralPath $settingsPath) { throw '設定済みです。既存の設定ファイルを確認してください。' }
   New-Item -ItemType Directory -Path $codexLiteLoginHome -Force | Out-Null
   $settings = Get-Content -LiteralPath 'windows-only-runtime.example.json' -Raw | ConvertFrom-Json
   $settings.executable = $codexExe
   $settings.codexHome = $codexLiteLoginHome
   [IO.File]::WriteAllText($settingsPath, ($settings | ConvertTo-Json))
   $env:CODEX_HOME = $codexLiteLoginHome
   & $codexExe login
   ```

   ブラウザが開いたら、使いたいChatGPTアカウントでログインを完了します。`CODEX_HOME` はこのPowerShellでの保存先指定です。設定JSONに書くのはパスだけで、パスワードやAPIキーは書きません。すでに設定済みでログインだけやり直す場合は、JSON内の `codexHome` を `$env:CODEX_HOME` に指定し、`executable` が指す `.exe` に `login` を渡します。
3. **WSLが未登録なら追加作業は不要です。** 既定のWSLが登録済みのPCで、あえてWindows単体で起動したい場合だけ、PowerShellで展開先に移動し、`New-Item -ItemType File -Path .\windows-only` を1回実行します。起動方式を固定するための空ファイルです。Windows単体とWSLではチャットDBとログインが別です。

### WSLで使う

1. WindowsのPowerShellで `wsl --status` を実行し、使いたいLinuxが既定になっているか確認します。WSLの導入や変更が必要な場合は [MicrosoftのWSL導入ガイド](https://learn.microsoft.com/ja-jp/windows/wsl/install) を参照してください。以降のコマンドは **WindowsのPowerShellではなく、既定のLinux（例：Ubuntu）のターミナル**で実行します。
2. Linux側に Python 3.11以上と `venv`、`pip` が必要です。Ubuntuでは `sudo apt update` の後、`sudo apt install python3 python3-venv python3-pip` で導入できます。`python3 --version` が3.11未満なら、対応するPythonを使えるディストリビューションを用意してください。
3. [OpenAI公式のLinux向けCodex CLIインストール手順](https://github.com/openai/codex#installing-and-running-codex-cli) に従って既定のLinux内で導入します。ターミナルを開き直し、`codex --version` で確認してから `codex login` を実行します。表示に従って、使いたいChatGPTアカウントでログインします。Windows側のCodexにログイン済みでも、WSL側のログインは別です。

## 3. 起動して最初のチャットを送る

1. エクスプローラーで展開先の **CodexLite.exe** を開きます。WSLでの初回は必要なPythonパッケージを準備するため、起動に時間がかかることがあります。
2. 作業用フォルダーを用意し、画面左上の **ディレクトリ登録** で登録します。Windows単体ではWindows上のフォルダー、WSLでは既定のLinuxでアクセスできるフォルダーを選びます。まずは重要なファイルを含まないフォルダーで試してください。
3. 左のプロジェクトツリーで登録したプロジェクトをクリックします。入力欄の **実行環境** が意図した側になっていることを確認し、**プロバイダ** は **OpenAIサブスク**、**モデル** は **既定** のまま始めます。
4. 「このフォルダーにあるファイルを、変更せずに教えてください。」と入力し、**送信** をクリックします。新しいチャットがプロジェクトの下に作られ、応答が表示されれば完了です。

## うまくいかないとき

| 症状 | 確認すること |
| --- | --- |
| 起動時に .NET のインストールを求められる | **.NET Desktop Runtime 8.0 / x64** が入っているか、ZIPをすべて展開したか。 |
| Windows単体でCodexが見つからない | `windows-only-runtime.json` が `CodexLite.exe` の隣にあるか、`executable` が実在する `.exe` を指すか、`codexHome` のフォルダーが存在するか。手で編集した場合はファイル名が `.json.txt` になっていないかも確認してください。 |
| サインインを求められる | 送信欄で選んだ側のCodexにログインしたか。Windows単体では、設定ファイルの `codexHome` を `CODEX_HOME` として指定してからログインします。 |
| WSLは登録済みなのに起動できない | Windows側で `wsl --status`、既定のLinux側で `python3 --version` と `codex --version` を確認してください。起動エラー時に別の履歴DBへ自動で切り替わることはありません。 |

既存の会話は、起動後に **履歴読み込み** から取り込みたい候補だけ選べます。クラウド同期は初期状態では無効です。必要な方は [クラウド同期の設定](../remote/README.md#windowsアプリからのremote接続) を参照してください（Windows単体モードでは利用できません）。
