import test from "node:test";
import assert from "node:assert/strict";
import { catalogRecordCount, catalogRetryDecision, cloudCatalogSnapshot, diffCatalog, prioritizeCatalogChanges, type CatalogProject } from "../../agent/src/catalog-sync.js";

const first: CatalogProject[] = [
  {
    id: "project-1",
    name: "One",
    chats: [
      { id: "chat-1", title: "First", status: "idle", historyRevision: "r1" },
      { id: "chat-2", title: "Second", status: "idle", historyRevision: "r1" },
    ],
  },
  { id: "project-2", name: "Two", chats: [] },
];

test("サブエージェントの親の追加・解除だけでも差分同期する", () => {
  const cloud = cloudCatalogSnapshot([{ id: "project-1", name: "One", syncOrder: 0 }], [
    { id: "chat-1", projectId: "project-1", title: "First", status: "idle", syncOrder: 0 },
    { id: "chat-2", projectId: "project-1", title: "Second", status: "idle", syncOrder: 1, parentChatId: "chat-1" },
  ]);
  assert.equal(cloud[0].chats[1].parentChatId, "chat-1");
  const ungrouped = structuredClone(cloud);
  delete ungrouped[0].chats[1].parentChatId;
  assert.deepEqual(diffCatalog(cloud, ungrouped).changedChats.map(({ chat }) => chat.id), ["chat-2"]);
  assert.deepEqual(diffCatalog(ungrouped, cloud).changedChats.map(({ chat }) => chat.id), ["chat-2"]);
});

test("保存済みメッセージ版だけが変わった場合もチャットを同期する", () => {
  const cloud = cloudCatalogSnapshot([{ id: "project-1", name: "One", syncOrder: 0 }], [
    { id: "chat-1", projectId: "project-1", title: "First", status: "idle", syncOrder: 0, historyRevision: "r1", historyGeneration: "g1" },
  ]);
  const current = structuredClone(cloud);
  current[0].chats[0].latestMessageVersion = "";
  assert.equal(diffCatalog(cloud, current).changedChats.length, 1);
  assert.equal(current[0].chats[0].historyRevision, cloud[0].chats[0].historyRevision);
  const next = structuredClone(current);
  next[0].chats[0].latestMessageVersion = "2026-12-17T00:00:00.000Z\nmessage-1";
  assert.equal(diffCatalog(current, next).changedChats.length, 1);
  assert.equal(diffCatalog(next, next).changedChats.length, 0);
});

test("差分同期は変更されたレコードだけを抽出する", () => {
  const current = structuredClone(first);
  current[0].chats[0].historyRevision = "r2";
  const changes = diffCatalog(first, current);

  assert.equal(changes.changedProjects.length, 0);
  assert.deepEqual(changes.changedChats.map((item) => item.chat.id), ["chat-1"]);
  assert.equal(changes.unchangedRecords, 3);
  assert.equal(catalogRecordCount(current), 4);
});

test("並び順の変更は位置が変わったレコードだけを抽出する", () => {
  const current = [
    first[1],
    { ...first[0], chats: [...first[0].chats].reverse() },
  ];
  const changes = diffCatalog(first, current);

  assert.deepEqual(changes.changedProjects.map((item) => item.project.id), ["project-2", "project-1"]);
  assert.deepEqual(changes.changedChats.map((item) => item.chat.id), ["chat-2", "chat-1"]);
  assert.equal(changes.unchangedRecords, 0);
});

test("削除されたプロジェクトとチャットを差分として扱う", () => {
  const current = [{ ...first[0], chats: [first[0].chats[0]] }];
  const changes = diffCatalog(first, current);

  assert.deepEqual(changes.removedChats, [{ projectId: "project-1", chatId: "chat-2" }]);
  assert.deepEqual(changes.removedProjects, [{ projectId: "project-2", chatIds: [] }]);
});

test("デスクトップRunの開始と進行シーケンスを差分として扱う", () => {
  const running = structuredClone(first);
  running[0].chats[0].status = "running";
  running[0].chats[0].activeRunId = "run-1";
  running[0].chats[0].activeRunEventSequence = 4;
  assert.deepEqual(diffCatalog(first, running).changedChats.map((item) => item.chat.id), ["chat-1"]);

  const progressed = structuredClone(running);
  progressed[0].chats[0].activeRunEventSequence = 9;
  assert.deepEqual(diffCatalog(running, progressed).changedChats.map((item) => item.chat.id), ["chat-1"]);
});

test("オートメーション設定と有効状態をチャット差分として扱う", () => {
  const current = structuredClone(first);
  current[0].chats[0].hasAutomation = true;

  assert.deepEqual(diffCatalog(first, current).changedChats.map((item) => item.chat.id), ["chat-1"]);

  const enabled = structuredClone(current);
  enabled[0].chats[0].hasEnabledAutomation = true;
  assert.deepEqual(diffCatalog(current, enabled).changedChats.map((item) => item.chat.id), ["chat-1"]);
});

test("選択中は転送だけを優先し表示順の値を変更しない", () => {
  const changes = diffCatalog(undefined, first);
  const prioritized = prioritizeCatalogChanges(changes, first, "project-1", "chat-2");

  assert.deepEqual(
    prioritized.map((record) => record.kind === "project" ? record.project.id : record.chat.id),
    ["project-1", "chat-2", "chat-1", "project-2"],
  );
  assert.equal(prioritized[0].syncOrder, 0);
  assert.equal(prioritized[1].syncOrder, 1);
});

test("同じカタログ版の同期失敗は待機を増やして3回で止める", () => {
  assert.deepEqual(catalogRetryDecision(1, 10, 9), { backoffMs: 30_000 });
  assert.deepEqual(catalogRetryDecision(2, 10, 9), { backoffMs: 60_000 });
  assert.deepEqual(catalogRetryDecision(3, 10, 9), { stopRevision: 10, backoffMs: 0 });
  assert.deepEqual(catalogRetryDecision(3, 10, 10), { backoffMs: 120_000 });
});

test("起動時は軽量なクラウドカタログを前回同期状態として復元する", () => {
  const restored = cloudCatalogSnapshot(
    [
      { id: "project-2", name: "Two", syncOrder: 1 },
      { id: "project-1", name: "One", syncOrder: 0 },
    ],
    [
      { id: "chat-2", projectId: "project-1", title: "Second", status: "idle", historyRevision: "r1", historyGeneration: "g2", syncOrder: 1 },
      { id: "chat-1", projectId: "project-1", title: "First", status: "idle", historyRevision: "r1", historyGeneration: "g1", syncOrder: 0 },
    ],
  );
  assert.equal(restored[0].chats[0].historyRevision, "r1");
  assert.equal(restored[0].chats[0].historyGeneration, "g1");
  assert.equal(restored[0].chats[1].historyGeneration, "g2");
  assert.equal(restored[1].id, "project-2");
});

test("世代のない旧履歴は同じ履歴改訂でも再同期対象にする", () => {
  const cloud = cloudCatalogSnapshot(
    [{ id: "project-1", name: "One", syncOrder: 0 }],
    [{ id: "chat-1", projectId: "project-1", title: "First", status: "idle", historyRevision: "r1", syncOrder: 0 }],
  );
  const local: CatalogProject[] = [{
    id: "project-1",
    name: "One",
    chats: [{ id: "chat-1", title: "First", status: "idle", historyRevision: "r1" }],
  }];

  assert.deepEqual(diffCatalog(cloud, local).changedChats.map((item) => item.chat.id), ["chat-1"]);
});

test("起動時にクラウドのオートメーション設定状態を復元する", () => {
  const snapshot = cloudCatalogSnapshot(
    [{ id: "project-1", name: "One", syncOrder: 0 }],
    [{ id: "chat-1", projectId: "project-1", title: "First", status: "idle", historyRevision: "r1", syncOrder: 0, hasAutomation: true, hasEnabledAutomation: true }],
  );

  assert.equal(snapshot[0].chats[0].hasAutomation, true);
  assert.equal(snapshot[0].chats[0].hasEnabledAutomation, true);
});

test("起動時にクラウドへ残った実行中投影を差分削除対象にする", () => {
  const cloud = cloudCatalogSnapshot(
    [{ id: "project-1", name: "One", syncOrder: 0 }],
    [{ id: "chat-1", projectId: "project-1", title: "First", status: "running", activeRunId: "stale-run", historyRevision: "r1", syncOrder: 0 }],
  );
  const local: CatalogProject[] = [{
    id: "project-1",
    name: "One",
    chats: [{ id: "chat-1", title: "First", status: "idle", historyRevision: "r1" }],
  }];

  const changes = diffCatalog(cloud, local);
  assert.deepEqual(changes.changedChats.map((item) => item.chat.id), ["chat-1"]);
});
