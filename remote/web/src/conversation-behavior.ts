import type { RemoteTaskPayload } from "../../shared/src/types.js";

export function canSubmitComposer(state: {
  hasTarget: boolean;
  content: string;
  hasAttachments: boolean;
  runtimeReady: boolean;
  writingTask: boolean;
  hasActiveRun: boolean;
  hasUsableModel: boolean;
}): boolean {
  return state.hasTarget && (state.content.trim().length > 0 || state.hasAttachments)
    && state.runtimeReady && !state.writingTask && (state.hasActiveRun || state.hasUsableModel);
}

export function groupChatTree<T extends { id: string }>(
  chats: readonly T[], parentId: (chat: T) => string, isCollapsed: (chat: T) => boolean = () => false,
): Array<{ chat: T; nested: boolean; depth: number; hidden: boolean; hasChildren: boolean }> {
  const ids = new Set(chats.map((chat) => chat.id));
  const children = new Map<string, T[]>();
  const nestedIds = new Set<string>();
  for (const chat of chats) {
    const parent = parentId(chat);
    if (parent === chat.id || !ids.has(parent)) continue;
    const siblings = children.get(parent) ?? [];
    siblings.push(chat);
    children.set(parent, siblings);
    nestedIds.add(chat.id);
  }

  const rows: Array<{ chat: T; nested: boolean; depth: number; hidden: boolean; hasChildren: boolean }> = [];
  const visited = new Set<string>();
  function append(chat: T, depth: number, hidden: boolean): boolean {
    if (visited.has(chat.id)) return false;
    visited.add(chat.id);
    const row = { chat, nested: depth > 0, depth, hidden, hasChildren: false };
    rows.push(row);
    for (const child of children.get(chat.id) ?? []) {
      if (append(child, depth + 1, hidden || isCollapsed(chat))) row.hasChildren = true;
    }
    return true;
  }
  for (const chat of chats) if (!nestedIds.has(chat.id)) append(chat, 0, false);
  // Keep chats with a cyclic parent relationship selectable as well.
  for (const chat of chats) append(chat, 0, false);
  return rows;
}

export function retryComposerTarget(operation: string, payload: RemoteTaskPayload, activeRunId: string): {
  operation: "create_chat" | "send_message" | "steer_run"; payload: RemoteTaskPayload;
} {
  if (operation === "create_chat") return { operation, payload: { ...payload } };
  // The daemon can route an expired Run to the next send, but it must check
  // the original receipt first in case the first task only lost its reply.
  if (operation === "steer_run" && payload.requestId && payload.runId) return { operation, payload: { ...payload } };
  const { runId: _expiredRunId, ...instruction } = payload;
  return { operation: composerOperation(false, activeRunId),
    payload: { ...instruction, ...(activeRunId ? { runId: activeRunId } : {}) } };
}

export function titleFromFirstInstruction(content: string): string {
  const normalized = content.trim().split(/\s+/u).filter(Boolean).join(" ");
  if (!normalized) return "New Chat";
  return normalized.length > 80 ? `${normalized.slice(0, 77).trimEnd()}...` : normalized;
}

export function composerOperation(newChat: boolean, activeRunId: string): "create_chat" | "send_message" | "steer_run" {
  if (newChat) return "create_chat";
  return activeRunId ? "steer_run" : "send_message";
}

export function parseHistoryChunk(value: string): unknown[] {
  try {
    const parsed = JSON.parse(value);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

export function historyChunksAreComplete(expectedHashes: string[], actualChunks: Array<{ index: number; hash: string }>): boolean {
  if (expectedHashes.length !== actualChunks.length) return false;
  const ordered = [...actualChunks].sort((left, right) => left.index - right.index);
  return ordered.every((chunk, index) => chunk.index === index && chunk.hash === expectedHashes[index]);
}

export function historyUpdatePosition(selectionChanged: boolean, wasNearEnd: boolean, endFollowPending = false): "end" | "preserve" {
  return selectionChanged || wasNearEnd || endFollowPending ? "end" : "preserve";
}

export function sortConversationTimeline<T extends { createdAt?: string; sourceOrder: number }>(items: T[]): T[] {
  return [...items].sort((left, right) => {
    const leftTime = Date.parse(left.createdAt || "");
    const rightTime = Date.parse(right.createdAt || "");
    const normalizedLeft = Number.isFinite(leftTime) ? leftTime : Number.MAX_SAFE_INTEGER;
    const normalizedRight = Number.isFinite(rightTime) ? rightTime : Number.MAX_SAFE_INTEGER;
    // Date.parse discards digits finer than milliseconds. Keep daemon ordering
    // when an instruction and its response occur within the same millisecond.
    const fraction = (value?: string): string =>
      (value?.match(/\.(\d+)(?:Z|[+-]\d{2}:\d{2})$/)?.[1] ?? "").padEnd(7, "0");
    return normalizedLeft - normalizedRight
      || fraction(left.createdAt).localeCompare(fraction(right.createdAt))
      || left.sourceOrder - right.sourceOrder;
  });
}

export function createdChatSelectionAction(
  status: string,
  chatId: string,
  chatAvailable: boolean,
): "wait" | "select" | "clear" {
  if (["failed", "cancelled", "connection_lost"].includes(status)) return "clear";
  return chatId && chatAvailable ? "select" : "wait";
}

export function approvalSummary(reason: string, command: string): string {
  const details = [reason.trim(), command.trim() ? `対象コマンド: ${command.trim()}` : ""].filter(Boolean);
  return details.length ? details.join(" / ") : "この操作の承認が必要です。";
}

export function webRunApproval(runId: string, status: string, value: unknown) {
  if (!runId || status !== "waiting_for_approval" || typeof value !== "object" || value === null || Array.isArray(value)) return undefined;
  const approval = value as Record<string, unknown>;
  if (typeof approval.requestId !== "string" || !approval.requestId || (approval.runId !== undefined && approval.runId !== runId)) return undefined;
  const allows = (decision: string) => !Array.isArray(approval.availableDecisions) || approval.availableDecisions.includes(decision);
  const savePatterns = Array.isArray(approval.savePatterns) ? approval.savePatterns.filter((value): value is string => typeof value === "string" && value.length > 0) : [];
  const canApproveAlways = savePatterns.length > 0 && Array.isArray(approval.availableDecisions) && approval.availableDecisions.includes("acceptAlways");
  return {
    runId, requestId: approval.requestId,
    summary: approvalSummary(typeof approval.reason === "string" ? approval.reason : "", typeof approval.command === "string" ? approval.command : ""),
    canApprove: allows("accept"), canDecline: allows("decline"), canApproveAlways,
    savePatterns: canApproveAlways ? savePatterns : [],
  };
}

export function permissionModeForSettings(permissionProfile: string, approvalsReviewer: string): "ask-for-approval" | "approve-for-me" | "full-access" {
  if (permissionProfile === ":danger-full-access") return "full-access";
  return approvalsReviewer === "auto_review" ? "approve-for-me" : "ask-for-approval";
}

export function permissionSettingsForMode(mode: string): { permissionProfile: string; approvalPolicy: string; approvalsReviewer: string } {
  if (mode === "approve-for-me") return { permissionProfile: ":workspace", approvalPolicy: "on-request", approvalsReviewer: "auto_review" };
  if (mode === "full-access") return { permissionProfile: ":danger-full-access", approvalPolicy: "never", approvalsReviewer: "user" };
  return { permissionProfile: ":workspace", approvalPolicy: "on-request", approvalsReviewer: "user" };
}

export function remainingChargeLabel(credits: Record<string, unknown> | undefined): string {
  if (!credits) return "未取得";
  if (credits.unlimited === true) return "無制限";
  const balance = typeof credits.balance === "string" || typeof credits.balance === "number" ? String(credits.balance) : "";
  if (balance) return `残り ${balance}`;
  return credits.hasCredits === true ? "利用可能" : "なし";
}

export function deepSeekBalanceLabel(balance: Record<string, unknown> | undefined): string {
  if (!balance) return "未設定";
  if (balance.status !== "ok") return "取得不可";
  const infos = Array.isArray(balance.balanceInfos) ? balance.balanceInfos.filter(isRecord) : [];
  if (!infos.length) return balance.isAvailable === true ? "残高情報なし" : "利用不可";
  const labels = infos.map((info) => {
    const currency = typeof info.currency === "string" ? info.currency.trim() : "";
    const total = typeof info.totalBalance === "string" || typeof info.totalBalance === "number" ? String(info.totalBalance) : "";
    return [currency, total].filter(Boolean).join(" ");
  }).filter(Boolean);
  return labels.length ? labels.join(" / ") : "残高情報なし";
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export interface ChatSelection {
  deviceId: string;
  projectId: string;
  chatId: string;
}

export function chatSelectionHash(selection: ChatSelection): string {
  return `#/devices/${encodeURIComponent(selection.deviceId)}/projects/${encodeURIComponent(selection.projectId)}/chats/${encodeURIComponent(selection.chatId)}`;
}

export function chatSelectionFromHash(hash: string): ChatSelection | undefined {
  const match = hash.match(/^#\/devices\/([^/]+)\/projects\/([^/]+)\/chats\/([^/]+)$/);
  if (!match) return undefined;
  try {
    const deviceId = decodeURIComponent(match[1]);
    const projectId = decodeURIComponent(match[2]);
    const chatId = decodeURIComponent(match[3]);
    return deviceId && projectId && chatId ? { deviceId, projectId, chatId } : undefined;
  } catch { return undefined; }
}

export type ComposerSendKey = "ctrl-enter" | "enter";
export const COMPOSER_SEND_KEY_STORAGE_KEY = "codex-lite.composer-send-key";

export function normalizeComposerSendKey(value: string | null): ComposerSendKey {
  if (value === null || value === "ctrl-enter") return "ctrl-enter";
  if (value === "enter") return "enter";
  throw new Error("送信キー設定の値が不正です。設定画面で選び直してください。");
}

export function loadComposerSendKey(storage: Pick<Storage, "getItem">): ComposerSendKey {
  return normalizeComposerSendKey(storage.getItem(COMPOSER_SEND_KEY_STORAGE_KEY));
}

export function saveComposerSendKey(storage: Pick<Storage, "setItem">, mode: ComposerSendKey): void {
  storage.setItem(COMPOSER_SEND_KEY_STORAGE_KEY, mode);
}

export function shouldSubmitComposer(
  key: string,
  ctrlKey: boolean,
  shiftKey: boolean,
  altKey: boolean,
  metaKey: boolean,
  isComposing: boolean,
  mode: ComposerSendKey = "ctrl-enter",
): boolean {
  return key === "Enter" && !shiftKey && !altKey && !metaKey && !isComposing
    && (mode === "enter" ? !ctrlKey : ctrlKey);
}

export function composerDraftContextKey(deviceId: string, projectId: string, chatId: string): string {
  return deviceId && projectId ? JSON.stringify([deviceId, projectId, chatId || "@new-chat"]) : "";
}

export function isSupportedImageMimeType(type: string): boolean {
  return ["image/png", "image/jpeg", "image/gif", "image/webp"].includes(type.toLowerCase());
}

export function activityCountLabel(activityCount: number): string {
  const count = Math.max(0, Math.trunc(activityCount));
  return count ? `進行 ${count}件` : "";
}

export function chatTreeIndicator(activeRunStatus: string, unread: boolean): "running" | "unread" | "none" {
  const activeStatuses = ["queued", "claimed", "running", "waiting_for_approval"];
  if (activeStatuses.includes(activeRunStatus)) return "running";
  return unread ? "unread" : "none";
}

export function projectTreeIndicator(children: Array<"running" | "unread" | "none">): "running" | "unread" | "none" {
  if (children.includes("running")) return "running";
  if (children.includes("unread")) return "unread";
  return "none";
}

export function sidebarSwipeAction(startX: number, currentX: number, verticalDistance: number, sidebarOpen: boolean): "open" | "close" | "none" {
  if (Math.abs(verticalDistance) > 48) return "none";
  const horizontalDistance = currentX - startX;
  if (!sidebarOpen && horizontalDistance >= 64) return "open";
  if (sidebarOpen && horizontalDistance <= -64) return "close";
  return "none";
}
