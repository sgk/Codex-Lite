import assert from "node:assert/strict";
import test from "node:test";
import { messageReadState } from "./unread.js";

test("デーモンの新しいメッセージIDだけが未読を増やす", () => {
  const first = "2026-10-25T01:00:00.000Z\nwork-1";
  const initial = messageReadState(undefined, first, false);
  assert.equal(initial.unread, false);
  assert.deepEqual(messageReadState(initial, first, false), initial);
  assert.equal(messageReadState(initial, "2026-10-25T01:02:00.000Z\nwork-1", false).unread, false);
  const next = "2026-10-25T01:01:00.000Z\nanswer";
  assert.equal(messageReadState(initial, next, false).unread, true);
  assert.equal(messageReadState(initial, next, true).unread, false);
  assert.equal(messageReadState({ version: "", unread: false }, first, false).unread, true);
});

test("過去履歴の再取り込み・欠落・再配信で既読基準を巻き戻さない", () => {
  const version = "2026-10-25T01:00:00.000Z\nwork-1";
  const read = { version, unread: false };
  assert.deepEqual(messageReadState(read, "", false), read);
  assert.deepEqual(messageReadState(read, "2026-10-24T01:00:00.000Z\nold", false), read);
  assert.deepEqual(messageReadState(read, version, false), read);
  assert.equal(messageReadState({ version, unread: true }, version, true).unread, false);
});
