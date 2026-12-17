import assert from "node:assert/strict";
import test from "node:test";
import { canSubmitComposer, groupChatTree, retryComposerTarget, webRunApproval } from "./conversation-behavior.js";

test("送信できる入力と実行設定がそろった場合だけ送信を有効にする", () => {
  const ready = {
    hasTarget: true, content: "指示", hasAttachments: false, runtimeReady: true,
    writingTask: false, hasActiveRun: false, hasUsableModel: true,
  };
  assert.equal(canSubmitComposer(ready), true);
  assert.equal(canSubmitComposer({ ...ready, content: " \n " }), false);
  assert.equal(canSubmitComposer({ ...ready, content: "", hasAttachments: true }), true);
  assert.equal(canSubmitComposer({ ...ready, hasTarget: false }), false);
  assert.equal(canSubmitComposer({ ...ready, runtimeReady: false }), false);
  assert.equal(canSubmitComposer({ ...ready, writingTask: true }), false);
  assert.equal(canSubmitComposer({ ...ready, hasUsableModel: false }), false);
  assert.equal(canSubmitComposer({ ...ready, hasUsableModel: false, hasActiveRun: true }), true);
});
test("ウェブでも現在の実行の承認だけを操作できる", () => {
  const desktop = { requestId: "a", reason: "確認", command: "git status", availableDecisions: ["decline"] };
  assert.deepEqual(webRunApproval("run", "waiting_for_approval", desktop), {
    runId: "run", requestId: "a", summary: "確認 / 対象コマンド: git status", canApprove: false, canDecline: true, canApproveAlways: false, savePatterns: [],
  });
  assert.equal(webRunApproval("run", "waiting_for_approval", { ...desktop, runId: "old" }), undefined);
  assert.equal(webRunApproval("run", "running", desktop), undefined);
  assert.equal(webRunApproval("run", "waiting_for_approval", { requestId: "web-task", runId: "run" })?.canApprove, true);
  assert.equal(webRunApproval("run", "waiting_for_approval", { ...desktop, availableDecisions: ["acceptAlways"] })?.canApproveAlways, false);
  assert.deepEqual(webRunApproval("run", "waiting_for_approval", { ...desktop, availableDecisions: ["acceptAlways"], savePatterns: ["git status *"] })?.savePatterns, ["git status *"]);
});

test("サブエージェントを明示された親の下に表示し、親が見えないチャットは選択可能にする", () => {
  const chats = [
    { id: "worker", parent: "parent" },
    { id: "orphan", parent: "another-project" },
    { id: "parent", parent: "" },
    { id: "worker-2", parent: "parent" },
    { id: "nested", parent: "worker" },
    { id: "self", parent: "self" },
  ];
  assert.deepEqual(groupChatTree(chats, (chat) => chat.parent).map(({ chat, nested }) => [chat.id, nested]), [
    ["orphan", false], ["parent", false], ["worker", true], ["nested", true], ["worker-2", true], ["self", false],
  ]);
});

test("親を折りたたむと孫まで隠し、再展開しても子自身の折りたたみは保つ", () => {
  const chats = [
    { id: "grandchild", parent: "child" }, { id: "other", parent: "" },
    { id: "parent", parent: "" }, { id: "child", parent: "parent" },
    { id: "orphan", parent: "absent" },
  ];
  const collapsed = new Set(["parent", "child"]);
  const rows = () => groupChatTree(chats, (chat) => chat.parent, (chat) => collapsed.has(chat.id));
  assert.deepEqual(rows().map(({ chat, depth, hidden, hasChildren }) => [chat.id, depth, hidden, hasChildren]), [
    ["other", 0, false, false], ["parent", 0, false, true], ["child", 1, true, true],
    ["grandchild", 2, true, false], ["orphan", 0, false, false],
  ]);
  collapsed.delete("parent");
  assert.deepEqual(rows().filter((row) => !row.hidden).map((row) => row.chat.id), ["other", "parent", "child", "orphan"]);
  collapsed.delete("child");
  assert.equal(rows().every((row) => !row.hidden), true);
});

test("親子関係に循環があっても折りたたんだ子をルートに再表示しない", () => {
  const cycle = [{ id: "first", parent: "second" }, { id: "second", parent: "first" }];
  assert.deepEqual(groupChatTree(cycle, (chat) => chat.parent, (chat) => chat.id === "first")
    .map(({ chat, hidden, hasChildren }) => [chat.id, hidden, hasChildren]), [
    ["first", false, true], ["second", true, false],
  ]);
});

test("終了後の再送は古いRunを外し同じチャットへ通常送信する", () => {
  const original = { projectId: "p", chatId: "c", runId: "old", content: "continue", attachments: [] };
  const retry = retryComposerTarget("steer_run", original, "");
  assert.equal(retry.operation, "send_message");
  assert.deepEqual(retry.payload, { projectId: "p", chatId: "c", content: "continue", attachments: [] });
  assert.equal(original.runId, "old");
  const active = retryComposerTarget("steer_run", original, "new");
  assert.equal(active.operation, "steer_run");
  assert.equal(active.payload.runId, "new");
  const tracked = { ...original, requestId: "receipt-1" };
  assert.deepEqual(retryComposerTarget("steer_run", tracked, "new"), { operation: "steer_run", payload: tracked });
  assert.equal(retryComposerTarget("create_chat", original, "new").operation, "create_chat");
});

test("同じミリ秒内でも送信と応答をデーモン時刻順に並べる", () => {
  const ordered = sortConversationTimeline([
    { createdAt: "2026-09-11T01:02:03.123456Z", sourceOrder: 0 },
    { createdAt: "2026-09-11T01:02:03.123123Z", sourceOrder: 1 },
    { createdAt: "2026-09-11T01:02:03.123Z", sourceOrder: 2 },
  ]);
  assert.deepEqual(ordered.map(item => item.sourceOrder), [2, 1, 0]);
});
import { activityCountLabel, approvalSummary, chatSelectionFromHash, chatSelectionHash, chatTreeIndicator, composerDraftContextKey, composerOperation, createdChatSelectionAction, deepSeekBalanceLabel, historyChunksAreComplete, historyUpdatePosition, isSupportedImageMimeType, loadComposerSendKey, normalizeComposerSendKey, parseHistoryChunk, permissionModeForSettings, permissionSettingsForMode, projectTreeIndicator, remainingChargeLabel, saveComposerSendKey, sidebarSwipeAction, shouldSubmitComposer, sortConversationTimeline, titleFromFirstInstruction } from "./conversation-behavior.js";

test("新規チャットのタイトルはデスクトップと同じく最初の指示から作る", () => {
  assert.equal(titleFromFirstInstruction("  最初の\n\n指示です  "), "最初の 指示です");
  const long = "あ".repeat(81);
  assert.equal(titleFromFirstInstruction(long), `${"あ".repeat(77)}...`);
});

test("実行中チャットへの送信は同じRunへの追加指示にする", () => {
  assert.equal(composerOperation(true, "run-1"), "create_chat");
  assert.equal(composerOperation(false, ""), "send_message");
  assert.equal(composerOperation(false, "run-1"), "steer_run");
});

test("履歴チャンクJSONは配列だけを復元する", () => {
  assert.deepEqual(parseHistoryChunk('[{"id":"one"}]'), [{ id: "one" }]);
  assert.deepEqual(parseHistoryChunk('{"id":"one"}'), []);
  assert.deepEqual(parseHistoryChunk('broken'), []);
});

test("チャット切替時と末尾閲覧中だけ履歴末尾へ追従する", () => {
  assert.equal(historyUpdatePosition(true, false), "end");
  assert.equal(historyUpdatePosition(false, true), "end");
  assert.equal(historyUpdatePosition(false, false, true), "end");
  assert.equal(historyUpdatePosition(false, false), "preserve");
});

test("完成した作業と結論を時刻順に統合する", () => {
  const sorted = sortConversationTimeline([
    { id: "conclusion", createdAt: "2026-09-01T20:20:16Z", sourceOrder: 0 },
    { id: "work", createdAt: "2026-09-01T19:19:53Z", sourceOrder: 1 },
    { id: "unknown", sourceOrder: 2 },
  ]);
  assert.deepEqual(sorted.map((item) => item.id), ["work", "conclusion", "unknown"]);
});

test("今回作成したチャットは一覧へ到着した時点で選択する", () => {
  assert.equal(createdChatSelectionAction("running", "chat-1", false), "wait");
  assert.equal(createdChatSelectionAction("running", "chat-1", true), "select");
  assert.equal(createdChatSelectionAction("failed", "", false), "clear");
});

test("承認理由と対象コマンドを表示する", () => {
  assert.equal(approvalSummary("ファイルを変更します", "git status"), "ファイルを変更します / 対象コマンド: git status");
  assert.equal(approvalSummary("", ""), "この操作の承認が必要です。");
});

test("デスクトップと同じ承認レベルをRuntime設定へ変換する", () => {
  assert.deepEqual(permissionSettingsForMode("ask-for-approval"), { permissionProfile: ":workspace", approvalPolicy: "on-request", approvalsReviewer: "user" });
  assert.deepEqual(permissionSettingsForMode("approve-for-me"), { permissionProfile: ":workspace", approvalPolicy: "on-request", approvalsReviewer: "auto_review" });
  assert.deepEqual(permissionSettingsForMode("full-access"), { permissionProfile: ":danger-full-access", approvalPolicy: "never", approvalsReviewer: "user" });
  assert.equal(permissionModeForSettings(":workspace", "auto_review"), "approve-for-me");
  assert.equal(permissionModeForSettings(":danger-full-access", "user"), "full-access");
});

test("残りチャージ額は数値でも表示する", () => {
  assert.equal(remainingChargeLabel({ balance: 12.5, hasCredits: true }), "残り 12.5");
  assert.equal(remainingChargeLabel({ unlimited: true }), "無制限");
});

test("DeepSeek残高は通貨ごとの合計を表示する", () => {
  assert.equal(deepSeekBalanceLabel({ status: "ok", isAvailable: true, balanceInfos: [{ currency: "USD", totalBalance: "12.50" }, { currency: "CNY", totalBalance: "8.00" }] }), "USD 12.50 / CNY 8.00");
  assert.equal(deepSeekBalanceLabel({ status: "unavailable", isAvailable: false, balanceInfos: [] }), "取得不可");
  assert.equal(deepSeekBalanceLabel(undefined), "未設定");
});

test("チャット選択をハッシュURLへ往復変換する", () => {
  const selection = { deviceId: "自宅 PC", projectId: "project/a", chatId: "chat#1" };
  const hash = chatSelectionHash(selection);
  assert.equal(hash, "#/devices/%E8%87%AA%E5%AE%85%20PC/projects/project%2Fa/chats/chat%231");
  assert.deepEqual(chatSelectionFromHash(hash), selection);
  assert.equal(chatSelectionFromHash("#/invalid"), undefined);
});

test("Ctrl+Enterだけで送信しEnterとIME変換中は送信しない", () => {
  assert.equal(shouldSubmitComposer("Enter", true, false, false, false, false), true);
  assert.equal(shouldSubmitComposer("Enter", false, false, false, false, false), false);
  assert.equal(shouldSubmitComposer("Enter", true, true, false, false, false), false);
  assert.equal(shouldSubmitComposer("Enter", true, false, true, false, false), false);
  assert.equal(shouldSubmitComposer("Enter", true, false, false, true, false), false);
  assert.equal(shouldSubmitComposer("Enter", true, false, false, false, true), false);
});

test("Enter送信ではShift+Enterを改行に残しIME確定を送信しない", () => {
  assert.equal(shouldSubmitComposer("Enter", false, false, false, false, false, "enter"), true);
  assert.equal(shouldSubmitComposer("Enter", false, true, false, false, false, "enter"), false);
  assert.equal(shouldSubmitComposer("Enter", true, false, false, false, false, "enter"), false);
  assert.equal(shouldSubmitComposer("Enter", false, false, true, false, false, "enter"), false);
  assert.equal(shouldSubmitComposer("Enter", false, false, false, true, false, "enter"), false);
  assert.equal(shouldSubmitComposer("Enter", false, false, false, false, true, "enter"), false);
  assert.equal(shouldSubmitComposer("a", false, false, false, false, false, "enter"), false);
  assert.equal(normalizeComposerSendKey(null), "ctrl-enter");
  assert.throws(() => normalizeComposerSendKey("invalid"), /不正/);
  assert.equal(normalizeComposerSendKey("enter"), "enter");
});

test("送信キー設定はブラウザーに保存・復元しストレージエラーを隠さない", () => {
  const data = new Map<string, string>();
  const storage = {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => { data.set(key, value); },
  };
  assert.equal(loadComposerSendKey(storage), "ctrl-enter");
  saveComposerSendKey(storage, "enter");
  assert.equal(loadComposerSendKey(storage), "enter");
  saveComposerSendKey(storage, "ctrl-enter");
  assert.equal(loadComposerSendKey(storage), "ctrl-enter");
  assert.throws(() => loadComposerSendKey({ getItem: () => { throw new Error("read failed"); } }), /read failed/);
  assert.throws(() => saveComposerSendKey({ setItem: () => { throw new Error("write failed"); } }, "enter"), /write failed/);
  assert.equal(loadComposerSendKey(storage), "ctrl-enter");
});

test("画像添付で扱えるMIMEタイプだけを受け入れる", () => {
  assert.equal(isSupportedImageMimeType("image/png"), true);
  assert.equal(isSupportedImageMimeType("IMAGE/JPEG"), true);
  assert.equal(isSupportedImageMimeType("image/svg+xml"), false);
  assert.equal(isSupportedImageMimeType("text/plain"), false);
});

test("新規チャットと既存チャットの下書きを別の文脈として識別する", () => {
  assert.equal(composerDraftContextKey("pc", "project", ""), '["pc","project","@new-chat"]');
  assert.equal(composerDraftContextKey("pc", "project", "chat"), '["pc","project","chat"]');
  assert.equal(composerDraftContextKey("", "project", "chat"), "");
});

test("履歴チャンクは全ハッシュが揃った時だけ完成とみなす", () => {
  assert.equal(historyChunksAreComplete(["a", "b"], [{ index: 0, hash: "a" }, { index: 1, hash: "b" }]), true);
  assert.equal(historyChunksAreComplete(["a", "b"], [{ index: 0, hash: "new" }, { index: 1, hash: "b" }]), false);
  assert.equal(historyChunksAreComplete(["a", "b"], [{ index: 0, hash: "a" }]), false);
});

test("進行件数だけを表示する", () => {
  assert.equal(activityCountLabel(8), "進行 8件");
  assert.equal(activityCountLabel(0), "");
});

test("チャットツリーは実行中を未読より優先して表示する", () => {
  assert.equal(chatTreeIndicator("running", true), "running");
  assert.equal(chatTreeIndicator("waiting_for_approval", true), "running");
  assert.equal(chatTreeIndicator("", true), "unread");
  assert.equal(chatTreeIndicator("", false), "none");
  assert.equal(projectTreeIndicator(["unread", "running"]), "running");
  assert.equal(projectTreeIndicator(["none", "unread"]), "unread");
  assert.equal(projectTreeIndicator(["none"]), "none");
});

test("画面内の横スワイプでサイドバーを開閉する", () => {
  assert.equal(sidebarSwipeAction(180, 260, 20, false), "open");
  assert.equal(sidebarSwipeAction(260, 180, 20, true), "close");
  assert.equal(sidebarSwipeAction(180, 228, 0, false), "none");
  assert.equal(sidebarSwipeAction(180, 260, 60, false), "none");
  assert.equal(sidebarSwipeAction(180, 260, 0, true), "none");
});
