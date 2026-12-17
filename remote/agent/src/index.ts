import { initializeApp } from "firebase/app";
import { mkdir, rm, writeFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import path from "node:path";
import { getAuth, GoogleAuthProvider, signInWithCredential } from "firebase/auth";
import {
  collection,
  deleteDoc,
  deleteField,
  getDocs,
  doc,
  getFirestore,
  limit,
  onSnapshot,
  query,
  runTransaction,
  serverTimestamp,
  setDoc,
  Timestamp,
  updateDoc,
  where,
  writeBatch,
  type DocumentData,
  type DocumentReference,
} from "firebase/firestore";
import type { RemoteOperation, RemoteTaskPayload } from "../../shared/src/types.js";
import { catalogRetryDecision, cloudCatalogSnapshot, diffCatalog, prioritizeCatalogChanges, type CatalogProject } from "./catalog-sync.js";
import { loadAgentConfig } from "./config.js";
import { firebaseGoogleAccessToken } from "./credentials.js";
import { LocalDaemon } from "./daemon.js";
import { isCountableProgressEvent, RunApprovalProjection, shouldRelayAcceptedRun } from "./progress-sync.js";
import { historyChunks } from "./history-chunks.js";
import { ConnectionHealth } from "./connection-health.js";
import { watchParentInput } from "./parent-lifetime.js";
import { SingleFlight } from "./single-flight.js";

interface QueuedTask {
  operation: RemoteOperation;
  payload?: RemoteTaskPayload;
  status: string;
}

// The desktop owns this process. Its stdin remains open after the initial
// configuration frame. EOF stops cloud work immediately, including pending login.
watchParentInput();

const config = await loadAgentConfig();
const app = initializeApp(config.firebase);
const auth = getAuth(app);
const login = await signInWithCredential(auth, GoogleAuthProvider.credential(null, firebaseGoogleAccessToken()));
const uid = login.user.uid;
const db = getFirestore(app);
const daemon = new LocalDaemon(config);
const catalogSync = new SingleFlight();
let lastCatalogSnapshot: CatalogProject[] | undefined;
let lastCatalogRevision = -1;
let lastRevisionCheckErrorAt = 0;
let catalogWatchStopped = false;
let catalogSyncFailures = 0;
let heartbeatRunning = false;
const connectionHealth = new ConnectionHealth();
const relayedRunIds = new Set<string>();
type RunRelay = { taskRef?: DocumentReference<DocumentData>; completion: Promise<void> };
const runRelays = new Map<string, RunRelay>();
const liveRelayByChat = new Map<string, RunRelay>();
const ACTIVE_RUN_PROGRESS_INTERVAL_MS = 30_000;
await daemon.connect();
const deviceId = config.deviceId;
const deviceRef = doc(db, "users", uid, "devices", deviceId);
try {
  await reconcileInterruptedTasks();
} catch (error) {
  reportBackgroundError(error);
}
try {
  await setDoc(deviceRef, {
    displayName: config.displayName,
    remoteEnabled: true,
    status: "online",
    clientVersion: "0.5.0",
    heartbeatSeconds: config.heartbeatSeconds,
    lastSeenAt: serverTimestamp(),
    updatedAt: serverTimestamp(),
  }, { merge: true });
} catch (error) {
  reportBackgroundError(error);
}
const processingTasks = new Set<string>();
const queuedTasks = query(collection(deviceRef, "tasks"), where("status", "==", "queued"));
const unsubscribe = onSnapshot(queuedTasks, { includeMetadataChanges: true }, (snapshot) => {
  if (!snapshot.metadata.fromCache) reportTransportConfirmed("listen");
  for (const change of snapshot.docChanges()) {
    if (change.type !== "added" && change.type !== "modified") continue;
    if (processingTasks.has(change.doc.id)) continue;
    processingTasks.add(change.doc.id);
    void processTask(change.doc.ref, change.doc.data() as QueuedTask)
      .catch(reportBackgroundError)
      .finally(() => processingTasks.delete(change.doc.id));
  }
}, (error) => {
  connectionHealth.listenerError();
  reportSyncProgress({ state: "listener_failed", phase: "listen", error: safeErrorMessage(error) });
  reportBackgroundError(error);
});
const heartbeat = setInterval(() => void heartbeatNow(), config.heartbeatSeconds * 1000);
try {
  await syncCatalog();
} catch (error) {
  catalogSyncFailures = 1;
  reportBackgroundError(error);
}
void watchCatalogRevision();

console.log(`Codex Lite Remote Agent: online (${config.displayName})`);
console.log("ペイロード暗号化: 初期版では無効（HTTPS + Firestore Rulesのみ）");

for (const signal of ["SIGINT", "SIGTERM"] as const) {
  process.on(signal, () => void shutdown());
}

async function reconcileInterruptedTasks(): Promise<void> {
  const interrupted = await getDocs(query(
    collection(deviceRef, "tasks"),
    where("status", "in", ["claimed", "running", "waiting_for_approval"]),
  ));
  for (let offset = 0; offset < interrupted.docs.length; offset += 450) {
    const batch = writeBatch(db);
    for (const task of interrupted.docs.slice(offset, offset + 450)) {
      if (task.data().operation === "get_artifact") {
        batch.delete(task.ref);
        continue;
      }
      batch.update(task.ref, {
        status: "connection_lost",
        errorCode: "agent_restarted",
        error: { message: "Remote Agentの再起動により実行状態を終了しました。" },
        completedAt: serverTimestamp(),
        updatedAt: serverTimestamp(),
      });
    }
    await batch.commit();
  }
}

async function processTask(taskRef: DocumentReference<DocumentData>, initial: QueuedTask): Promise<void> {
  const claimed = await runTransaction(db, async (transaction) => {
    const snapshot = await transaction.get(taskRef);
    if (!snapshot.exists() || snapshot.data().status !== "queued") return false;
    if (initial.operation === "get_artifact") {
      const expiresAt = snapshot.data().expiresAt?.toMillis?.();
      if (typeof expiresAt !== "number" || expiresAt <= Date.now()) {
        transaction.delete(taskRef);
        return false;
      }
    }
    transaction.update(taskRef, {
      status: "claimed",
      claimedByDeviceId: deviceId,
      claimedAt: serverTimestamp(),
      updatedAt: serverTimestamp(),
    });
    return true;
  });
  if (!claimed) return;

  const taskId = taskRef.id;
  let cleanup = async (): Promise<void> => {};
  try {
    const payload = await taskPayload(taskId, initial);
    const prepared = await prepareTaskPayload(taskId, payload);
    cleanup = prepared.cleanup;
    await updateDoc(taskRef, { status: "running", startedAt: serverTimestamp(), updatedAt: serverTimestamp() });
    if (initial.operation === "get_artifact") {
      const result = await daemon.execute(taskId, initial.operation, prepared.payload);
      await finishArtifactTask(taskRef, { status: "completed", result });
      return;
    }
    const result = initial.operation === "get_runtime"
      ? await daemon.runtime(textField(prepared.payload, "projectId"), textField(prepared.payload, "chatId") || undefined)
      : initial.operation === "update_runtime"
        ? await daemon.updateRuntime(
          textField(prepared.payload, "projectId"),
          textField(prepared.payload, "chatId") || undefined,
          textField(prepared.payload, "model"),
          textField(prepared.payload, "reasoningEffort"),
          textField(prepared.payload, "permissionProfile"),
          textField(prepared.payload, "approvalPolicy"),
          textField(prepared.payload, "approvalsReviewer"),
        )
        : await daemon.execute(taskId, initial.operation, prepared.payload);
    const runId = textField(result, "runId") || textField(result, "id");
    const relaysCreatedRun = shouldRelayAcceptedRun(initial.operation, runId, textField(prepared.payload, "runId"));
    if (relaysCreatedRun) relayedRunIds.add(runId);
    const publicResult = initial.operation === "get_runtime" || initial.operation === "update_runtime" ? result : {
      ...(runId ? { runId } : {}),
      ...(textField(result, "messageId") ? { messageId: textField(result, "messageId"), createdAt: textField(result, "createdAt") } : {}),
      ...(isObject(result.chat) ? { chat: { id: textField(result.chat, "id"), title: textField(result.chat, "title") } } : {}),
    };
    try {
      await updateDoc(taskRef, {
        result: publicResult,
        ...(runId ? { runId } : {}),
        updatedAt: serverTimestamp(),
      });
    } catch (error) {
      if (relaysCreatedRun) relayedRunIds.delete(runId);
      throw error;
    }
    if (relaysCreatedRun) {
      const projectId = textField(prepared.payload, "projectId");
      const chatId = textField(prepared.payload, "chatId") || (isObject(result.chat) ? textField(result.chat, "id") : "");
      if (!projectId || !chatId) throw new Error("実行中の会話をクラウドへ関連付けられませんでした。");
      try { await trackRun(taskRef, projectId, chatId, runId); }
      finally { relayedRunIds.delete(runId); }
    } else {
      await updateDoc(taskRef, { status: "completed", completedAt: serverTimestamp(), updatedAt: serverTimestamp() });
    }
    await syncCatalog();
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    const errorFields: Record<string, unknown> = {
      status: "failed",
      errorCode: "remote_task_failed",
      completedAt: serverTimestamp(),
      updatedAt: serverTimestamp(),
    };
    errorFields.error = { message: detail.slice(0, 2000) };
    if (initial.operation === "get_artifact") await finishArtifactTask(taskRef, errorFields);
    else await updateDoc(taskRef, errorFields);
  } finally {
    try { await cleanup(); }
    catch (error) { reportBackgroundError(error); }
  }
}

async function finishArtifactTask(taskRef: DocumentReference<DocumentData>, fields: Record<string, unknown>): Promise<void> {
  await runTransaction(db, async (transaction) => {
    const task = await transaction.get(taskRef);
    if (!task.exists() || task.data().status !== "running") return;
    const expiry = task.data().expiresAt;
    if (!(expiry instanceof Timestamp) || expiry.toMillis() <= Date.now()) {
      transaction.delete(taskRef);
      return;
    }
    transaction.update(taskRef, { ...fields, completedAt: serverTimestamp(), updatedAt: serverTimestamp() });
  });
}

async function prepareTaskPayload(taskId: string, payload: RemoteTaskPayload): Promise<{
  payload: Record<string, unknown>;
  cleanup: () => Promise<void>;
}> {
  if (!payload.attachments?.length) return { payload: payload as Record<string, unknown>, cleanup: async () => {} };
  if (payload.attachments.length > 4) throw new Error("添付ファイルは4件までです。");
  const directory = path.join(config.attachmentRoot, taskId);
  await mkdir(directory, { recursive: true });
  try {
    const attachments: Array<Record<string, string>> = [];
    const extensions: Record<string, string> = { "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp" };
    let totalSize = 0;
    for (const [index, attachment] of payload.attachments.entries()) {
      const kind = attachment.kind === "image" ? "image" : "file";
      const imageExtension = extensions[attachment.mimeType];
      if (kind === "image" && !imageExtension) throw new Error("対応していない画像形式です。");
      const suppliedExtension = path.extname(attachment.name).toLowerCase();
      const extension = imageExtension || (/^\.[a-z0-9]{1,16}$/.test(suppliedExtension) ? suppliedExtension : "");
      const bytes = Buffer.from(attachment.dataBase64, "base64");
      totalSize += bytes.length;
      if (!bytes.length || bytes.length > 600_000 || totalSize > 600_000) throw new Error("添付ファイルの合計は600 KiB以下にしてください。");
      const filePath = path.join(directory, `attachment-${index + 1}${extension}`);
      await writeFile(filePath, bytes, { mode: 0o600 });
      const cleanName = path.basename(attachment.name).replace(/[\u0000-\u001f\u007f]/g, "").slice(0, 200) || `attachment-${index + 1}${extension}`;
      attachments.push({ path: filePath, name: cleanName, kind, sha256: createHash("sha256").update(bytes).digest("hex") });
    }
    const { attachments: _wireAttachments, ...rest } = payload;
    return {
      payload: { ...rest, attachments },
      cleanup: async () => { await rm(directory, { recursive: true, force: true }); },
    };
  } catch (error) {
    await rm(directory, { recursive: true, force: true });
    throw error;
  }
}

async function taskPayload(_taskId: string, task: QueuedTask): Promise<RemoteTaskPayload> {
  if (!task.payload || !isObject(task.payload)) throw new Error("タスク本文がありません。");
  return task.payload;
}

function trackRun(taskRef: DocumentReference<DocumentData> | undefined, projectId: string, chatId: string, runId: string, afterSequence = 0): Promise<void> {
  const existing = runRelays.get(runId);
  if (existing) {
    if (taskRef) existing.taskRef = taskRef;
    return existing.completion;
  }
  const relay: RunRelay = { taskRef, completion: Promise.resolve() };
  runRelays.set(runId, relay);
  relay.completion = relayRun(relay, projectId, chatId, runId, afterSequence).finally(() => {
    runRelays.delete(runId);
    if (liveRelayByChat.get(chatId) === relay) liveRelayByChat.delete(chatId);
  });
  return relay.completion;
}

async function relayRun(relay: RunRelay, projectId: string, chatId: string, runId: string, afterSequence: number): Promise<void> {
  const chatRef = doc(deviceRef, "chats", chatId);
  const run = await daemon.runState(runId);
  const initialStatus = textField(run, "status");
  if (["succeeded", "failed", "cancelled"].includes(initialStatus)) {
    if (relay.taskRef) await updateDoc(relay.taskRef, { status: initialStatus === "succeeded" ? "completed" : initialStatus, approval: deleteField(), completedAt: serverTimestamp(), updatedAt: serverTimestamp() });
    return; // Never replace a newer chat's active state to replay an already finished task.
  }
  liveRelayByChat.set(chatId, relay);
  const ownsChat = () => liveRelayByChat.get(chatId) === relay;
  const approvals = new RunApprovalProjection(run);
  const startedAt = textField(run, "startedAt") || new Date().toISOString();
  let terminalStatus = "connection_lost";
  let activityCount = 0;
  let workActivityCount = 0;
  const projectedStatus = () => approvals.size ? "waiting_for_approval" : "running";
  let lastSequence = afterSequence;
  let lastProgressWriteAt = Date.now();
  let progressChanged = false;
  const activeRun = (lastActivityAt: string) => ({
    id: runId, status: projectedStatus(), startedAt, activityCount, workActivityCount, lastSequence, lastActivityAt,
    ...(approvals.current ? { approval: approvals.current, approvalCount: approvals.size } : {}),
  });
  await setDoc(chatRef, {
    projectId,
    chatId,
    activeRun: activeRun(startedAt),
    lastRunProgress: deleteField(),
  }, { mergeFields: ["projectId", "chatId", "activeRun", "lastRunProgress"] });
  const writeApprovalState = async (lastActivityAt: string) => {
    const batch = writeBatch(db);
    const taskRef = relay.taskRef;
    if (taskRef) batch.update(taskRef, { status: projectedStatus(), approval: approvals.current ?? deleteField(), updatedAt: serverTimestamp() });
    const publishChat = ownsChat();
    if (publishChat) batch.update(chatRef, { activeRun: activeRun(lastActivityAt) });
    if (taskRef || publishChat) await batch.commit();
    lastProgressWriteAt = Date.now();
    progressChanged = false;
  };
  if (approvals.size && relay.taskRef) {
    await updateDoc(relay.taskRef, { status: projectedStatus(), approval: approvals.current, updatedAt: serverTimestamp() });
  }
  const flushRunProgress = async (lastActivityAt = new Date().toISOString()) => {
    const now = Date.now();
    if (!ownsChat() || !progressChanged || now - lastProgressWriteAt < ACTIVE_RUN_PROGRESS_INTERVAL_MS) return;
    await updateDoc(chatRef, { activeRun: activeRun(lastActivityAt) });
    progressChanged = false;
    lastProgressWriteAt = now;
  };
  for await (const event of daemon.events(runId, afterSequence)) {
    lastSequence = Math.max(lastSequence, event.sequence);
    if (approvals.apply(event)) {
      await writeApprovalState(event.observedAt || new Date().toISOString());
      continue;
    }
    if (event.event === "progress") {
      if (isCountableProgressEvent(event)) {
        activityCount += 1;
        workActivityCount += 1;
        progressChanged = true;
      }
      await flushRunProgress(event.observedAt || new Date().toISOString());
      continue;
    }
    if (event.event === "done") {
      const status = isObject(event.data) ? textField(event.data, "status") : "";
      terminalStatus = status === "cancelled" ? "cancelled" : status === "failed" ? "failed" : "completed";
    } else if (event.event === "error") {
      terminalStatus = "failed";
    }
  }
  const taskRef = relay.taskRef;
  await Promise.all([
    ...(taskRef ? [updateDoc(taskRef, { status: terminalStatus, approval: deleteField(), completedAt: serverTimestamp(), updatedAt: serverTimestamp() })] : []),
    ...(ownsChat() ? [updateDoc(chatRef, {
      activeRun: deleteField(),
      lastRunStatus: terminalStatus,
      lastRun: { id: runId, status: terminalStatus, startedAt, completedAt: new Date().toISOString(), activityCount, workActivityCount, lastSequence },
      lastRunProgress: deleteField(),
    })] : []),
  ]);
}

function reconcileDesktopRunWatchers(projects: CatalogProject[]): void {
  for (const project of projects) {
    for (const chat of project.chats) {
      const runId = chat.activeRunId || "";
      if (!runId || relayedRunIds.has(runId) || runRelays.has(runId)) continue;
      void trackRun(undefined, project.id, chat.id, runId, chat.activeRunEventSequence ?? 0).catch(reportBackgroundError);
    }
  }
}

function syncCatalog(): Promise<void> {
  return catalogSync.run(syncCatalogOnce);
}

async function syncCatalogOnce(): Promise<void> {
  connectionHealth.catalogStarted();
  let phase = "reading";
  reportSyncProgress({ state: "syncing", phase: "reading" });
  try {
    phase = "catalog";
    const catalog = await withTimeout(daemon.catalog(), 120_000, "ローカル会話一覧の取得がタイムアウトしました。");
    // Live run state and Web commands must not wait behind a potentially large
    // first-time history migration.
    reconcileDesktopRunWatchers(catalog.projects);
    const chatsTotal = catalog.projects.reduce((total, project) => total + project.chats.length, 0);
    const previousCatalog = lastCatalogSnapshot ?? await loadCloudCatalogSnapshot();
    const changes = diffCatalog(previousCatalog, catalog.projects);
    const hasChanges = changes.changedProjects.length > 0
      || changes.changedChats.length > 0
      || changes.removedProjects.length > 0
      || changes.removedChats.length > 0;
    if (!hasChanges) {
      connectionHealth.catalogCompleted();
      reportSyncProgress({
        state: "completed",
        phase: "writing",
        projectsTotal: catalog.projects.length,
        projectsCompleted: catalog.projects.length,
        chatsTotal,
        chatsCompleted: chatsTotal,
        recordsTotal: 0,
        recordsWritten: 0,
        recordsSkipped: changes.unchangedRecords,
      });
      lastCatalogRevision = catalog.revision;
      reconcileDesktopRunWatchers(catalog.projects);
      return;
    }
    const prioritizedChanges = prioritizeCatalogChanges(
      changes,
      catalog.projects,
      catalog.selectedProjectId,
      catalog.selectedChatId,
    );
    phase = "stale";
    // Firestore getDocs cannot be cancelled. Do not wrap these reads in a
    // Promise.race timeout: a timed-out read would continue in the background
    // and overlap the next retry.
    const staleReferences = await staleReferencesFromChanges(changes);
    let recordsTotal = prioritizedChanges.length + staleReferences.length;
    let recordsWritten = 0;
    for (let offset = 0; offset < staleReferences.length; offset += 450) {
      const batch = writeBatch(db);
      for (const reference of staleReferences.slice(offset, offset + 450)) batch.delete(reference);
      await batch.commit();
      recordsWritten += Math.min(450, staleReferences.length - offset);
    }

    const previousChats = new Map(
      previousCatalog.flatMap((project) =>
        project.chats.map((chat) => [`${project.id}\n${chat.id}`, chat] as const)),
    );
    const writes: Array<{ reference: DocumentReference<DocumentData>; data: Record<string, unknown> }> = [];
    phase = "history";
    for (const change of prioritizedChanges) {
      if (change.kind === "project") {
        const projectRef = doc(deviceRef, "projects", change.project.id);
        writes.push({ reference: projectRef, data: { displayName: change.project.name, syncOrder: change.syncOrder } });
        continue;
      }
      const previousChat = previousChats.get(`${change.projectId}\n${change.chat.id}`);
      const data: Record<string, unknown> = {
        projectId: change.projectId,
        chatId: change.chat.id,
        parentChatId: change.chat.parentChatId || deleteField(),
        title: change.chat.title,
        status: change.chat.status,
        syncOrder: change.syncOrder,
        lastUpdatedAt: change.chat.updatedAt || null,
        historyRevision: change.chat.historyRevision || "",
        storedMessageVersion: change.chat.latestMessageVersion ?? deleteField(),
        hasAutomation: change.chat.hasAutomation === true,
        hasEnabledAutomation: change.chat.hasEnabledAutomation === true,
        history: deleteField(),
        messages: deleteField(),
        ...(change.chat.activeRunId ? {} : { activeRun: deleteField() }),
      };
      if (!previousChat || previousChat.historyRevision !== change.chat.historyRevision) {
        const history = await withTimeout(
          daemon.chatHistory(change.projectId, change.chat.id),
          120_000,
          `会話履歴の取得がタイムアウトしました（${change.chat.id}）。`,
        );
        const historySync = await syncHistoryChunks(
          change.chat.id,
          history,
          previousChat?.historyGeneration ? previousChat.historyChunkHashes : undefined,
        );
        recordsTotal += historySync.writes;
        recordsWritten += historySync.writes;
        data.historyItemCount = history.length;
        data.historyChunkHashes = historySync.hashes;
        data.historyChunkIds = historySync.chunkIds;
        data.historyGeneration = historySync.generation;
        data.historySyncedAt = serverTimestamp();
        await setDoc(doc(deviceRef, "chats", change.chat.id), data, { merge: true });
        recordsWritten += 1;
        await deleteStaleHistoryChunks(change.chat.id, new Set(historySync.chunkIds));
        continue;
      }
      writes.push({
        reference: doc(deviceRef, "chats", change.chat.id),
        data,
      });
    }
    phase = "writing";
    reportSyncProgress({
      state: "syncing",
      phase: "writing",
      projectsTotal: catalog.projects.length,
      projectsCompleted: catalog.projects.length,
      chatsTotal,
      chatsCompleted: chatsTotal,
      recordsTotal,
      recordsWritten,
      recordsSkipped: changes.unchangedRecords,
    });
    for (let offset = 0; offset < writes.length; offset += 450) {
      const batch = writeBatch(db);
      for (const write of writes.slice(offset, offset + 450)) batch.set(write.reference, write.data, { merge: true });
      await batch.commit();
      recordsWritten += Math.min(450, writes.length - offset);
      reportSyncProgress({
        state: "syncing",
        phase: "writing",
        projectsTotal: catalog.projects.length,
        projectsCompleted: catalog.projects.length,
        chatsTotal,
        chatsCompleted: chatsTotal,
        recordsTotal,
        recordsWritten,
        recordsSkipped: changes.unchangedRecords,
      });
    }
    connectionHealth.catalogCompleted();
    reportSyncProgress({
      state: "completed",
      phase: "writing",
      projectsTotal: catalog.projects.length,
      projectsCompleted: catalog.projects.length,
      chatsTotal,
      chatsCompleted: chatsTotal,
      recordsTotal,
      recordsWritten,
      recordsSkipped: changes.unchangedRecords,
    });
    lastCatalogSnapshot = catalog.projects;
    lastCatalogRevision = catalog.revision;
    reconcileDesktopRunWatchers(catalog.projects);
  } catch (error) {
    connectionHealth.catalogFailed();
    reportSyncProgress({ state: "failed", phase, error: safeErrorMessage(error) });
    throw error;
  }
}

async function watchCatalogRevision(): Promise<void> {
  while (!catalogWatchStopped) {
    let observedRevision = lastCatalogRevision;
    try {
      observedRevision = await daemon.waitCatalogRevision(lastCatalogRevision);
      if (!catalogWatchStopped && observedRevision !== lastCatalogRevision) await syncCatalog();
      catalogSyncFailures = 0;
    } catch (error) {
      catalogSyncFailures += 1;
      if (Date.now() - lastRevisionCheckErrorAt >= 30_000) {
        lastRevisionCheckErrorAt = Date.now();
        reportBackgroundError(error);
      }
      const retry = catalogRetryDecision(catalogSyncFailures, observedRevision, lastCatalogRevision);
      if (retry.stopRevision !== undefined) {
        // Do not retry the same failed catalog revision forever. A later local
        // change produces a new revision and permits a fresh bounded attempt.
        lastCatalogRevision = retry.stopRevision;
        catalogSyncFailures = 0;
        continue;
      }
      await new Promise((resolve) => setTimeout(resolve, retry.backoffMs));
    }
  }
}

async function withTimeout<T>(operation: Promise<T>, timeoutMs: number, message: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      operation,
      new Promise<T>((_, reject) => {
        timer = setTimeout(() => reject(new Error(message)), timeoutMs);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function loadCloudCatalogSnapshot(): Promise<CatalogProject[]> {
  const [existingProjects, existingChats] = await Promise.all([
    getDocs(collection(deviceRef, "projects")),
    getDocs(collection(deviceRef, "chats")),
  ]);
  return cloudCatalogSnapshot(
    existingProjects.docs.map((project) => ({
      id: project.id,
      name: textField(project.data(), "displayName"),
      syncOrder: numberField(project.data(), "syncOrder"),
    })),
    existingChats.docs.map((chat) => ({
      id: textField(chat.data(), "chatId") || chat.id,
      parentChatId: textField(chat.data(), "parentChatId") || undefined,
      projectId: textField(chat.data(), "projectId"),
      title: textField(chat.data(), "title"),
      status: textField(chat.data(), "status"),
      syncOrder: numberField(chat.data(), "syncOrder"),
      updatedAt: textField(chat.data(), "lastUpdatedAt") || undefined,
      historyRevision: textField(chat.data(), "historyRevision") || undefined,
      latestMessageVersion: typeof chat.data().storedMessageVersion === "string" ? chat.data().storedMessageVersion : undefined,
      hasAutomation: chat.data().hasAutomation === true,
      hasEnabledAutomation: chat.data().hasEnabledAutomation === true,
      historyChunkHashes: stringArrayField(chat.data(), "historyChunkHashes"),
      historyGeneration: textField(chat.data(), "historyGeneration") || undefined,
      activeRunId: isObject(chat.data().activeRun) ? textField(chat.data().activeRun, "id") || undefined : undefined,
    })),
  );
}

async function staleReferencesFromChanges(changes: ReturnType<typeof diffCatalog>): Promise<DocumentReference<DocumentData>[]> {
  const stale = new Map<string, DocumentReference<DocumentData>>();
  for (const project of changes.removedProjects) {
    const projectRef = doc(deviceRef, "projects", project.projectId);
    for (const chatId of project.chatIds) {
      const chatRef = doc(deviceRef, "chats", chatId);
      stale.set(chatRef.path, chatRef);
    }
    stale.set(projectRef.path, projectRef);
  }
  for (const chat of changes.removedChats) {
    const chatRef = doc(deviceRef, "chats", chat.chatId);
    stale.set(chatRef.path, chatRef);
  }
  const removedChatIds = new Set([
    ...changes.removedProjects.flatMap((project) => project.chatIds),
    ...changes.removedChats.map((chat) => chat.chatId),
  ]);
  for (const chatId of removedChatIds) {
    const chunks = await getDocs(query(collection(deviceRef, "historyChunks"), where("chatId", "==", chatId)));
    for (const chunk of chunks.docs) stale.set(chunk.ref.path, chunk.ref);
  }
  return [...stale.values()];
}

async function syncHistoryChunks(
  chatId: string,
  history: import("./catalog-sync.js").CatalogHistoryItem[],
  previousHashes: string[] | undefined,
): Promise<{ writes: number; hashes: string[]; generation: string; chunkIds: string[] }> {
  const chunksRef = collection(deviceRef, "historyChunks");
  const writes: Array<{ reference: DocumentReference<DocumentData>; data?: Record<string, unknown> }> = [];
  const chunks = historyChunks(chatId, history);
  for (const chunk of chunks) {
    if (previousHashes?.[chunk.index] === chunk.hash) continue;
    writes.push({
      reference: doc(chunksRef, chunk.id),
      data: { chatId, index: chunk.index, hash: chunk.hash, payload: chunk.payload },
    });
  }
  // Keep each large history document in its own commit. Live activeRun
  // updates then wait behind at most one history document, not a multi-MiB
  // commit containing many documents.
  for (let offset = 0; offset < writes.length; offset += 1) {
    const batch = writeBatch(db);
    for (const write of writes.slice(offset, offset + 1)) {
      if (write.data) batch.set(write.reference, write.data);
      else batch.delete(write.reference);
    }
    await batch.commit();
  }
  return {
    writes: writes.length,
    hashes: chunks.map((chunk) => chunk.hash),
    generation: chunks[0]?.generation ?? "empty",
    chunkIds: chunks.map((chunk) => chunk.id),
  };
}

async function deleteStaleHistoryChunks(chatId: string, currentChunkIds: Set<string>): Promise<void> {
  try {
    const snapshot = await getDocs(query(collection(deviceRef, "historyChunks"), where("chatId", "==", chatId)));
    const stale = snapshot.docs.filter((chunk) => !currentChunkIds.has(chunk.id));
    for (let offset = 0; offset < stale.length; offset += 450) {
      const batch = writeBatch(db);
      for (const chunk of stale.slice(offset, offset + 450)) batch.delete(chunk.ref);
      await batch.commit();
    }
  } catch (error) {
    reportBackgroundError(error);
  }
}

function reportSyncProgress(progress: Record<string, unknown>): void {
  console.log(`REMOTE_SYNC ${JSON.stringify(progress)}`);
}

async function heartbeatNow(): Promise<void> {
  if (heartbeatRunning) return;
  heartbeatRunning = true;
  try {
    await setDoc(deviceRef, { status: "online", lastSeenAt: serverTimestamp(), updatedAt: serverTimestamp() }, { merge: true });
    reportTransportConfirmed("heartbeat");
    await removeExpiredArtifactTasks();
  } catch (error) {
    reportBackgroundError(error);
  } finally {
    heartbeatRunning = false;
  }
}

async function removeExpiredArtifactTasks(): Promise<void> {
  const expired = await getDocs(query(collection(deviceRef, "tasks"), where("expiresAt", "<=", Timestamp.now()), limit(100)));
  await Promise.all(expired.docs.map((task) => deleteDoc(task.ref)));
}

async function shutdown(): Promise<void> {
  clearInterval(heartbeat);
  catalogWatchStopped = true;
  unsubscribe();
  try {
    await setDoc(deviceRef, { status: "offline", lastSeenAt: serverTimestamp(), updatedAt: serverTimestamp() }, { merge: true });
  } finally {
    process.exit(0);
  }
}

function reportTransportConfirmed(phase: "listen" | "heartbeat"): void {
  const progress = connectionHealth.confirmed(phase);
  if (progress) reportSyncProgress(progress);
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function textField(value: unknown, name: string): string {
  return isObject(value) && typeof value[name] === "string" ? value[name] as string : "";
}

function numberField(value: unknown, name: string): number {
  return isObject(value) && typeof value[name] === "number" ? value[name] as number : Number.MAX_SAFE_INTEGER;
}

function stringArrayField(value: unknown, name: string): string[] | undefined {
  if (!isObject(value)) return undefined;
  const field = value[name];
  if (!Array.isArray(field)) return undefined;
  const strings = field.filter((item): item is string => typeof item === "string");
  return strings.length === field.length ? strings : undefined;
}

function reportBackgroundError(error: unknown): void {
  console.error(`REMOTE_BACKGROUND_ERROR ${error instanceof Error ? error.message : String(error)}`);
}

function safeErrorMessage(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error);
  return message
    .replace(/Bearer\s+[^\s]+/gi, "Bearer [redacted]")
    .replace(/(token|apikey|api_key|authorization|cookie)[=:：]\s*[^\s,]+/gi, "$1=[redacted]")
    .slice(0, 240);
}
