# Codex Lite Remote

`remote/` は、ブラウザーから対象PCのCodex Liteを操作するためのWeb PWAとRemote Agentです。対象PCのAgentがFirebaseへ外向き接続するため、デーモンの公開やルーターのポート開放は不要です。動作の詳細は [Codex Lite仕様書](../codex-lite-spec.md#55-クラウド同期とweb操作) を参照してください。

## 含まれるもの

- `web/`: Firebase Authenticationでログインする操作用Web PWA
- `agent/`: Firestoreを監視し、localhostのdaemon専用APIへ許可済み操作だけを渡すRemote Agent
- `shared/`: WebとAgentで共用する型
- `firestore.rules`・`firestore.indexes.json`・`firebase.json`: Firestoreのアクセス制御・インデックスとHostingの配置設定

Webでは会話の閲覧、新規チャット、メッセージ送信・追加指示、停止、承認・拒否、モデル等の実行設定の変更ができます。添付は最大4件・合計600 KiBで、添付データはWebから送信するタスク文書を経由します。任意コマンドAPI、PC上のファイル取得、オートメーションの編集は提供しません。

Firestoreでは、端末ごとの `tasks` が操作要求・結果、`chats` が会話一覧と実行状態、`historyChunks` が表示用履歴を保持します。Webは最初に最新30件を表示しますが、同期する表示用履歴を30件に制限してはいません。履歴には確定した指示・作業内容・結論を含め、内部reasoningやツール実行の詳細、ローカル表示用の画像本体は保存しません。Codexのprivate DB、元のJSONLファイルや認証情報を同期する機能はありません。

## 開発環境とテスト

WSLでNode.js 22.12以上の22系（またはリポジトリのロックファイルでViteが対応するNode.js）とnpmを用意します。Firestore RulesテストにはFirebase Emulatorを実行できるJava環境も必要です。

```bash
cd remote
npm ci
npm test
npm run test:rules
npm run build
```

Rulesテストはエミュレーターに接続します。これらのコマンドで本番のFirebaseプロジェクトへの書き込みや公開は行いません。

Windows側の設定読み込み・接続先別のオン設定・サービスコードの構文、およびWindowsからWSL子プロセスをEOFで停止する経路は、独立したテストハーネスでも確認できます。Windows PowerShellでリポジトリ直下から実行します。Windowsクライアント本体のビルド・配置・起動は行いません。

```powershell
dotnet run --project scripts/tests/CloudSync.Tests/CloudSync.Tests.csproj -- (Get-Location).Path
```

このハーネスのWSL子プロセステストは `Ubuntu-24.04` と `/usr/bin/node` のある検証環境を対象にします。実際の認証やFirestoreへの読み書きは行いません。

## Firebaseの準備（人間によるログインが必要）

1. Firebase Consoleでプロジェクトを作成する。
2. Webアプリを登録する。
3. AuthenticationでGoogleプロバイダを有効化する。
4. Firestore Databaseを作成する。初期Rulesは後のCLI配置で置き換える。
5. Webアプリ設定を `web/public/firebase-config.json` として保存する。雛形は同じ場所の `firebase-config.example.json`。
6. 必要なら `agent-defaults.json` のheartbeat間隔を調整する。端末IDと表示名はビルド設定へ入れず、各PCの初回起動時にWSL側の `~/.local/share/codex-lite/remote-device.json` へ生成し、以後はこのファイルだけを使う。
7. Firestoreの `system/access` 文書を作成し、許可するメールアドレスやドメインを小文字の文字列配列 `entries` へ設定する。ログイン中のメールアドレス全体またはドメインが一致し、Googleでメール確認済みの利用者だけがアクセスできます。この文書はクライアントから読み書きできないため、Firebase Consoleで管理します。WebとWindowsは同じFirebase利用者でログインします。
8. Firebase CLIで本人がログインし、WebをビルドしてRules・indexesとともに配置する。必要に応じて `.firebaserc.example` を `.firebaserc` へコピーし、プロジェクトの既定値を設定できます。

```bash
# リポジトリ直下から実行
source activate.sh
cd remote
npm ci
npm run build
firebase_project='your-project-id'
npx --yes firebase-tools@15.27.0 login
npx --yes firebase-tools@15.27.0 deploy --only firestore:rules,firestore:indexes,hosting --project "$firebase_project"
```

`your-project-id` は `web/public/firebase-config.json` とデスクトップの `cloud-sync.json` に指定したプロジェクトに置き換えます。公開前にWebのビルド結果 `web/dist/firebase-config.json` も同じ接続先を指していることを確認してください。Webだけの更新は `--only hosting` を指定し、Rulesとindexesは変更するときだけ配置します。

`activate.sh` は GCP の設定を `.gcloud/`、Firebase CLI の認証・設定を `.firebase-cli-config/` に分離します。別プロジェクトへ切り替えるときは、現在のシェルを終了してから対象プロジェクトの `activate.sh` を source してください。認証情報の内容をリポジトリへ保存したり、ログへ出力したりしません。

Firebaseへのログインやプロジェクト作成はCodex Liteが代行しません。

## WindowsアプリからのRemote接続

Google Cloud ConsoleでOAuthクライアントを作成するときは、アプリケーションの種類を「デスクトップアプリ」にします。WindowsアプリはクライアントIDからGoogle標準の `com.googleusercontent.apps.<クライアントID本体>:/oauth2redirect` を生成して使います。

クラウド同期機能の提供可否・接続先・OAuth設定は、実行ファイルと同じフォルダーの `cloud-sync.json` で指定します。開発配置ではデスクトップの `Codex Lite/current/cloud-sync.json` です。雛形は [cloud-sync.example.json](../cloud-sync.example.json) です。ファイルを編集したらアプリを再起動してください。

- `enabled`: 同期機能を提供する場合だけ `true`。ファイルがない場合や `false` の場合は同期機能を無効化します。
- `firebase`: 接続先の `projectId`、`apiKey`、`appId`。`authDomain` も同じFirebaseプロジェクトの設定を指定できます。Firestoreデータベースは `(default)` を使用します。
- `oauth`: デスクトップ用Google OAuthの `clientId` と `clientSecret`。

有効化したファイルの形式・必須項目が不正な場合は同期を停止し、設定画面に原因を表示します。旧 `remote-oauth.json`、同梱Agentの `firebase-config.json`、開発リポジトリや `.env` を代わりに読みません。

設定画面には「クラウド同期をオンにする」と「Google認証」を表示します。初期値は同期オフです。認証だけを行っても同期を勝手にオンにしません。オフにするとAgentを停止し、自動再接続・認証の自動更新も停止します。停止時には親プロセスから標準入力を閉じ、WSL側のNode.jsも終了させます。

オン／オフは既存のUI状態ファイルへ保存し、同じ接続先なら起動後も維持します。Refresh TokenはWindows Credential Managerへ接続先（FirebaseプロジェクトID・アプリID・OAuthクライアントID）別に保存します。接続先を変更した場合は同期オフから始め、以前の接続先の認証を流用しません。旧版の接続先を区別しない保存トークンも流用しないため、初回移行時は再認証が必要です。

認証後、アプリが同梱された `remote-agent/index.js` をWSLのNode.jsで起動します。GoogleアクセストークンとFirebase接続設定は標準入力で渡し、コマンドラインへ含めません。AgentへOAuthクライアントシークレットは渡しません。

### 配布と既存環境の移行

通常のビルド・配布ZIPにはAgentと無効状態の設定雛形だけを同梱し、特定の接続先やOAuth設定を自動で組み込みません。ビルド処理は `.env` やWeb UI用 `web/public/firebase-config.json` を読みません。社外配布版に社内設定が混入しないよう、具体的な設定の同梱には `scripts/build-debug.ps1` または `scripts/build-release.ps1` の `-CloudSyncConfigFile` で管理者が明示指定する必要があります。同梱せず、導入後に管理者が実行用フォルダーへファイルを設置することもできます。

通常のデスクトップ配置更新では、実行用フォルダーの既存 `cloud-sync.json` を保持します。明示指定して同梱した設定がある場合は、その設定で置き換えます。公開用ZIPの作成はインストール済み設定を取り込みません。

旧版から移行するときは、管理者が旧Firebase設定とOAuth設定を新しい `cloud-sync.json` の各項目へ移し、`enabled` を `true` にします。これは自動移行しません。ファイルを設置して再起動した後、設定画面でGoogle認証し、同期をオンにしてください。同期先のFirestore Rules・許可リストとGoogle認証の設定、同じFirebaseプロジェクトに接続するWeb UIも別途必要です。デスクトップの設定だけではWeb UIの接続先は変わりません。

旧来の `Codex Lite/CodexLite.exe` がまだ親直下にある配置に限り、管理者は [移行スクリプト](../scripts/migrate-cloud-sync-config.ps1) で旧 `.env` とWeb用Firebase設定から設定ファイルを作成できます。スクリプトは設定値を出力せず、既存ファイルを上書きしません。`current` へ移行済みの場合は、スクリプトを使わず、実行ファイルと同じフォルダーに設定を置きます。通常のビルド・起動ではこのスクリプトを使いません。

### OAuthクライアントシークレットの配布と復旧

クライアントシークレットの用途は、WindowsアプリでのGoogle認証コードの交換とトークン更新です。Remote Agentは取得したGoogleアクセストークンでFirebase Authenticationへログインし、Firestoreを通じてWeb UIと同期します。シークレット自体をWeb UIへ渡したり、Firestoreの同期先を決めたりするためのものではありません。

具体的な `cloud-sync.json` はGitへ登録しません。ただし、そのファイルを明示指定して同梱した配布ZIPをGitHub Releaseへ公開すると、ダウンロードした人は設定値を取得できます。「Gitに含まれない」ことは「配布物にも含まれない」ことを意味しません。旧方式で作成した `remote-oauth.json` 入りのリリースも同様です。

必ず「デスクトップアプリ」用のOAuthクライアントを使います。Googleもインストール型アプリはクライアントシークレットを秘密に保てないことを前提にしています。この設定は、ユーザー個別のRefresh Tokenやサーバー用秘密鍵とは区別します。それらを配布物へ同梱してはいけません。すべてのアプリ・認証方式でシークレットの同梱が必要という意味でもありません。

紛失時は、対象OAuthクライアントを管理するGCP権限があれば、同じクライアントIDに新しいシークレットを発行して復旧できます。OAuthクライアントそのものを削除・再作成する操作とは区別してください。

1. Google Cloud Consoleの「Google Auth Platform → クライアント」で、対象のデスクトップ用OAuthクライアントに新しいシークレットを追加します。値は安全に保存し、会話やログへ貼り付けません。
2. 実行用フォルダーの `cloud-sync.json` の `oauth.clientSecret` を更新します。同じOAuthクライアントならクライアントIDは維持します。
3. アプリを再起動します。新方式では設定ファイルの変更だけなら再ビルドは不要です。設定を同梱して配布している場合は、配布物と各インストール先の設定も更新します。GCP側で再発行しただけでは、既存のインストール先の設定は更新されません。
4. 新版でログインとトークン更新・クラウド同期を確認します。旧シークレットが有効な通常の移行では、旧版から新版へ移行してから旧シークレットを無効化・削除します。無効化後、旧設定のアプリは認証・トークン更新ができなくなります。

シークレットを紛失・更新しても、それ自体でFirestoreの同期データが削除されることはありません。保存済みRefresh Tokenが無効な場合は再認証が必要です。

参考: [Googleのデスクトップアプリ向けOAuth仕様](https://developers.google.com/identity/protocols/oauth2/native-app)、[OAuth設定とシークレットのローテーション](https://support.google.com/googleapi/answer/6158849?hl=en)。

## Remote Agentの起動

対象PCのWSLでソースから手動起動する場合は、Remote AgentはGoogle認証専用です。アクセストークンを `CODEX_LITE_REMOTE_GOOGLE_ACCESS_TOKEN`、Firebase接続設定のJSONを `CODEX_LITE_REMOTE_FIREBASE_CONFIG` で実行時に渡します。`start:agent` は配布時と同じAgentバンドルを生成してから起動します。標準入力が閉じるとAgentは終了します。通常はWindowsアプリの設定画面から同梱版を起動してください。

```bash
cd remote
npm run start:agent
```

Agentは既に動いているdaemonを `~/.local/share/codex-lite/daemon-endpoint.json` から発見します。動いていなければ、このリポジトリの `scripts/run-daemon.sh` からdaemonを遅延起動します。いずれの場合も接続先は `127.0.0.1` だけです。

`CODEX_LITE_REMOTE_GOOGLE_ACCESS_TOKEN` はシェル履歴、サービス定義、ログへ保存しないでください。Windowsアプリで取得したrefresh tokenはWindows Credential Managerに保存し、次回接続時とアクセストークンの有効期限前に更新します。

## 現在の制約

- 通信はHTTPSで保護され、アクセスはFirebase AuthenticationとFirestore Rulesで制御されます。アプリ独自のエンドツーエンド暗号化はありません。同期を有効にした表示用履歴とWebからの指示・添付はFirestoreに保存されます。
- 端末専用の資格情報の発行・個別失効や、別の利用者との端末共有は提供しません。
- 履歴更新後に不要になった履歴チャンクはAgentが削除します。タスク文書の保持期限や自動削除は、このリポジトリでは設定していません。
