import assert from "node:assert/strict";
import test from "node:test";
import { isCountableProgressEvent, RunApprovalProjection, shouldRelayAcceptedRun } from "./progress-sync.js";

test("既に待っている承認を復元し、解決されたIDだけを消す", () => {
  const approval = (requestId: string) => ({ requestId, reason: "確認", command: "git status", availableDecisions: ["accept", "cancel"] });
  const projection = new RunApprovalProjection({ status: "running", eventSequence: 7, pendingApprovals: [approval("one")] });
  assert.deepEqual(projection.current, { requestId: "one", reason: "確認", command: "git status", availableDecisions: ["accept"] });
  assert.equal(projection.apply({ sequence: 6, event: "approval", data: approval("old") }), false);
  assert.equal(projection.apply({ sequence: 8, event: "approval", data: approval("two") }), true);
  assert.equal(projection.size, 2);
  assert.equal(projection.apply({ sequence: 9, event: "progress", data: { method: "approval/resolved", requestId: "one" } }), true);
  assert.equal(projection.current?.requestId, "two");
  assert.equal(projection.apply({ sequence: 10, event: "progress", data: { method: "serverRequest/resolved", requestId: "two" } }), true);
  assert.equal(projection.current, undefined);
  assert.equal(projection.apply({ sequence: 8, event: "approval", data: approval("two") }), false);
  assert.equal(projection.size, 0);
});

test("保存範囲のある常時許可だけをウェブへ渡す", () => {
  const projection = new RunApprovalProjection({ status: "running", pendingApprovals: [
    { requestId: "a", availableDecisions: ["accept", "acceptAlways"], savePatterns: ["git status *"] },
  ] });
  assert.deepEqual(projection.current?.availableDecisions, ["accept", "acceptAlways"]);
  assert.deepEqual(projection.current?.savePatterns, ["git status *"]);
  assert.equal(projection.apply({ sequence: 1, event: "progress", data: { method: "approval/resolved", requestId: "a" } }), true);
  assert.equal(projection.apply({ sequence: 2, event: "approval", data: { requestId: "b", availableDecisions: ["accept", "acceptAlways"] } }), true);
  assert.deepEqual(projection.current?.availableDecisions, ["accept"]);
});

test("終了境界の追加指示で新しいRunが始まればWebへ実行状態を中継する", () => {
  assert.equal(shouldRelayAcceptedRun("steer_run", "next", "finished"), true);
  assert.equal(shouldRelayAcceptedRun("steer_run", "active", "active"), false);
  assert.equal(shouldRelayAcceptedRun("send_message", "new", ""), true);
  assert.equal(shouldRelayAcceptedRun("create_chat", "new", ""), true);
  assert.equal(shouldRelayAcceptedRun("cancel_run", "old", "old"), false);
  assert.equal(shouldRelayAcceptedRun("steer_run", "", "old"), false);
});

test("deltaと思考は同期せず完了した作業だけを進行件数に数える", () => {
  assert.equal(isCountableProgressEvent({ sequence: 1, event: "progress", data: { method: "item/reasoning/summaryTextDelta" } }), false);
  assert.equal(isCountableProgressEvent({ sequence: 2, event: "progress", data: { method: "item/commandExecution/outputDelta" } }), false);
  assert.equal(isCountableProgressEvent({ sequence: 3, event: "progress", data: { method: "item/completed", details: '{"item":{"type":"reasoning"}}' } }), false);
  assert.equal(isCountableProgressEvent({ sequence: 4, event: "progress", data: { method: "item/completed", details: '{"item":{"type":"commandExecution"}}' } }), true);
  assert.equal(isCountableProgressEvent({ sequence: 5, event: "progress", data: { method: "item/started", details: '{"item":{"type":"commandExecution"}}' } }), false);
  assert.equal(isCountableProgressEvent({ sequence: 6, event: "progress", data: { method: "mcp_tool_call_end" } }), true);
});
