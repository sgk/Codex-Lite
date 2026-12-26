import "./style.css";
import { parseCsvPreview } from "./csv-preview.js";
import { cumulativeCostChart, usageChart } from "./usage-chart.js";
import { initializeApp } from "firebase/app";
import { getAuth, GoogleAuthProvider, onAuthStateChanged, signInWithPopup, signOut, type User } from "firebase/auth";
import {
  collection,
  deleteDoc,
  doc,
  documentId,
  getFirestore,
  getDocs,
  onSnapshot,
  query,
  serverTimestamp,
  setDoc,
  Timestamp,
  where,
  type DocumentData,
  type QueryDocumentSnapshot,
  type Unsubscribe,
} from "firebase/firestore";
import type { FirebasePublicConfig, RemoteAttachment, RemoteOperation, RemoteTaskPayload } from "../../shared/src/types.js";
import { isUnselectedModel, modelName, modelSelection, providerForModel } from "../../shared/src/model-provider.js";
import { activityCountLabel, chatSelectionFromHash, chatSelectionHash, chatTreeIndicator, composerDraftContextKey, composerOperation, createdChatSelectionAction, deepSeekBalanceLabel, historyChunksAreComplete, historyUpdatePosition, isSupportedImageMimeType, loadComposerSendKey, normalizeComposerSendKey, parseHistoryChunk, permissionModeForSettings, permissionSettingsForMode, projectTreeIndicator, remainingChargeLabel, saveComposerSendKey, sidebarSwipeAction, shouldSubmitComposer, sortConversationTimeline, titleFromFirstInstruction, webRunApproval, type ChatSelection, type ComposerSendKey } from "./conversation-behavior.js";
import { messageReadState } from "../../shared/src/unread.js";
import { renderMarkdown } from "./markdown.js";
import { canSubmitComposer, groupChatTree, retryComposerTarget } from "./conversation-behavior.js";

const buildInfoElements = document.querySelectorAll<HTMLElement>("#build-info, #settings-build-info");
if (buildInfoElements.length) {
  const builtAt = new Date(__CODEX_LITE_BUILD_DATE__);
  const formattedDate = new Intl.DateTimeFormat("ja-JP", {
    dateStyle: "short",
    timeStyle: "short",
  }).format(builtAt);
  for (const buildInfo of buildInfoElements) {
    buildInfo.textContent = `${__CODEX_LITE_REVISION__}\n${formattedDate}`;
    buildInfo.title = `revision ${__CODEX_LITE_REVISION__} / build ${__CODEX_LITE_BUILD_DATE__}`;
  }
}

if ("serviceWorker" in navigator) {
  void navigator.serviceWorker.register("/sw.js", { updateViaCache: "none" }).then((registration) => {
    const checkForUpdate = (): void => { if (navigator.onLine) void registration.update(); };
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") checkForUpdate();
    });
    window.addEventListener("online", checkForUpdate);
    checkForUpdate();
  });
}

const firebaseConfig = await loadFirebaseConfig().catch((error) => {
  const loading = document.getElementById("startup-loading");
  if (loading) loading.textContent = error instanceof Error ? error.message : String(error);
  throw error;
});
const firebaseApp = initializeApp(firebaseConfig);
const auth = getAuth(firebaseApp);
const db = getFirestore(firebaseApp);
const elements = {
  startupLoading: byId<HTMLElement>("startup-loading"), historyLoading: byId<HTMLElement>("history-loading"), runtimeLoading: byId<HTMLElement>("runtime-loading"),
  login: byId<HTMLElement>("login"), app: byId<HTMLElement>("app"), logout: byId<HTMLButtonElement>("logout"),
  googleLogin: byId<HTMLButtonElement>("google-login"),
  device: byId<HTMLSelectElement>("device"), project: byId<HTMLSelectElement>("project"), chat: byId<HTMLSelectElement>("chat"),
  newChat: byId<HTMLInputElement>("new-chat"),
  content: byId<HTMLTextAreaElement>("content"), send: byId<HTMLButtonElement>("send"),
  webSettings: byId<HTMLButtonElement>("web-settings"), settingsDialog: byId<HTMLDialogElement>("settings-dialog"),
  settingsClose: byId<HTMLButtonElement>("settings-close"), sendKey: byId<HTMLSelectElement>("composer-send-key"), settingsError: byId<HTMLElement>("settings-error"),
  approvalLevel: byId<HTMLSelectElement>("approval-level"), provider: byId<HTMLSelectElement>("provider"), model: byId<HTMLSelectElement>("model"), reasoning: byId<HTMLSelectElement>("reasoning"), attachFile: byId<HTMLButtonElement>("attach-file"), fileInput: byId<HTMLInputElement>("file-input"), attachments: byId<HTMLElement>("attachments"), composer: byId<HTMLElement>("composer"),
  conversationBody: byId<HTMLElement>("conversation-body"), history: byId<HTMLElement>("history"), sendQueue: byId<HTMLElement>("send-queue"), error: byId<HTMLElement>("error"), runProgress: byId<HTMLElement>("run-progress"), runProgressText: byId<HTMLElement>("run-progress-text"), cancelRun: byId<HTMLButtonElement>("cancel-run"), approvalActions: byId<HTMLElement>("approval-actions"), approvalSummary: byId<HTMLElement>("approval-summary"),
  usagePanel: byId<HTMLElement>("usage-panel"), usageRefresh: byId<HTMLButtonElement>("usage-refresh"), usageProvider: byId<HTMLElement>("usage-provider"), usageFiveText: byId<HTMLElement>("usage-five-text"), usageWeekText: byId<HTMLElement>("usage-week-text"), usageCredits: byId<HTMLElement>("usage-credits"), usageFiveBar: byId<HTMLElement>("usage-five-bar"), usageWeekBar: byId<HTMLElement>("usage-week-bar"), usageFiveStart: byId<HTMLElement>("usage-five-start"), usageFiveEnd: byId<HTMLElement>("usage-five-end"), usageWeekStart: byId<HTMLElement>("usage-week-start"), usageWeekEnd: byId<HTMLElement>("usage-week-end"),
  usageFiveTokens: byId<HTMLElement>("usage-five-tokens"), usageWeekTokens: byId<HTMLElement>("usage-week-tokens"), usageFiveProjects: byId<HTMLOListElement>("usage-five-projects"), usageWeekProjects: byId<HTMLOListElement>("usage-week-projects"),
  openCodeUsage: byId<HTMLElement>("opencode-usage"), openCodeUsageStatus: byId<HTMLElement>("opencode-usage-status"), openCodeUsageLastRun: byId<HTMLElement>("opencode-usage-last-run"),
  openCodeFiveTotal: byId<HTMLElement>("opencode-five-total"), openCodeFiveChart: byId<HTMLElement>("opencode-five-chart"), openCodeWeeklyTotal: byId<HTMLElement>("opencode-weekly-total"), openCodeWeeklyChart: byId<HTMLElement>("opencode-weekly-chart"),
  sidebar: document.querySelector<HTMLElement>(".sidebar")!, treeMenu: byId<HTMLButtonElement>("tree-menu"), sidebarBackdrop: byId<HTMLButtonElement>("sidebar-backdrop"),
  projectTree: byId<HTMLElement>("project-tree"), treeEmpty: byId<HTMLElement>("tree-empty"), breadcrumb: byId<HTMLElement>("breadcrumb"), conversationTitle: byId<HTMLElement>("conversation-title"), conversationStatus: byId<HTMLElement>("conversation-status"),
  approve: byId<HTMLButtonElement>("approve"), approveAlways: byId<HTMLButtonElement>("approve-always"), decline: byId<HTMLButtonElement>("decline"),
};

let user: User | null = null;
let deviceUnsubscribe: Unsubscribe | undefined;
let taskUnsubscribe: Unsubscribe | undefined;
let tasks: Array<QueryDocumentSnapshot<DocumentData>> = [];
let devices: Array<QueryDocumentSnapshot<DocumentData>> = [];
const projectUnsubscribes = new Map<string, Unsubscribe>();
const chatUnsubscribes = new Map<string, Unsubscribe>();
let projectsByDevice = new Map<string, Array<QueryDocumentSnapshot<DocumentData>>>();
let chatsByDeviceProject = new Map<string, Array<QueryDocumentSnapshot<DocumentData>>>();
const expandedDeviceIds = new Set<string>();
const expandedProjectIds = new Set<string>();
const collapsedSubagentParents = new Set<string>();
let treeRenderFrame: number | undefined;
let subscribedDeviceId = "";
let renderedDeviceSignature = "";
let renderedTreeSignature = "";
let renderedConversationSignature = "";
let renderedConversationSelection = "";
let selectedHistoryKey = "";
let selectedHistoryChat = "";
let selectedHistorySignature = "";
let selectedHistoryEntries: HistoryEntry[] = [];
const HISTORY_PAGE_SIZE = 30;
let visibleHistoryCount = HISTORY_PAGE_SIZE;
let oldestRenderedHistoryId: unknown;
let historyLoadVersion = 0;
let historyScrollVersion = 0;
let activeApproval: ReturnType<typeof webRunApproval>;
const pendingApprovalDecisions = new Set<string>();
const acknowledgedApprovalDecisions = new Set<string>();
let pendingCreatedChat: { taskId: string; deviceId: string; projectId: string; optimisticId: string } | undefined;
let pendingCancelRunId = "";
let pendingCancelTaskId = "";
interface OptimisticInstruction {
  id: string;
  taskId?: string;
  deviceId: string;
  projectId: string;
  chatId?: string;
  content: string;
  attachmentCount: number;
  createdAt: string;
  baselineCount: number;
  state: "queued" | "sending" | "accepted" | "failed";
  operation: RemoteOperation;
  payload: RemoteTaskPayload;
}
let optimisticInstructions: OptimisticInstruction[] = [];
let pendingAttachments: Array<RemoteAttachment & { previewUrl?: string }> = [];
let writingComposerTask = false;
let composerFileDragDepth = 0;
let runtimeKey = "";
let runtimeReadyKey = "";
let runtimeApplying = false;
let runtimeSaving = false;
let runtimeModels: string[] = [];
let reasoningByModel: Record<string, string[]> = {};
let sidebarSwipe: { touchId: number; startX: number; startY: number; sidebarOpen: boolean } | undefined;
interface WorkspaceSelection { deviceId: string; projectId: string; chatId: string }
let restoredSelection: WorkspaceSelection | undefined;
const chatReadStates = new Map<string, { version: string; unread: boolean }>();
let composerDraftContext = "";
let composerDrafts = new Map<string, { content: string; updatedAt: number }>();
let historyFollowingEnd = true;
let historyFollowFrame: number | undefined;
let composerSendKey: ComposerSendKey | null = null;
try {
  composerSendKey = loadComposerSendKey(localStorage);
} catch (error) {
  elements.settingsError.textContent = `送信キー設定を読み込めません: ${error instanceof Error ? error.message : String(error)}`;
  elements.error.textContent = elements.settingsError.textContent;
}
elements.sendKey.value = composerSendKey ?? "";
function updateComposerSendKeyHint(): void {
  elements.send.title = composerSendKey === "enter" ? "Enterで送信・Shift+Enterで改行"
    : composerSendKey === "ctrl-enter" ? "Ctrl+Enterで送信・Enterで改行" : "送信キー設定を確認してください。";
}
updateComposerSendKeyHint();
elements.webSettings.addEventListener("click", () => elements.settingsDialog.showModal());
elements.settingsClose.addEventListener("click", () => elements.settingsDialog.close());
elements.sendKey.addEventListener("change", () => {
  const next = normalizeComposerSendKey(elements.sendKey.value);
  try {
    saveComposerSendKey(localStorage, next);
    composerSendKey = next;
    if (elements.error.textContent === elements.settingsError.textContent) elements.error.textContent = "";
    elements.settingsError.textContent = "";
    updateComposerSendKeyHint();
  } catch (error) {
    elements.sendKey.value = composerSendKey ?? "";
    elements.settingsError.textContent = `送信キー設定を保存できません: ${error instanceof Error ? error.message : String(error)}`;
  }
});

function updateVisualViewportHeight(): void {
  const height = window.visualViewport?.height ?? window.innerHeight;
  document.documentElement.style.setProperty("--visual-viewport-height", `${Math.round(height)}px`);
}

updateVisualViewportHeight();
window.visualViewport?.addEventListener("resize", updateVisualViewportHeight);

elements.googleLogin.addEventListener("click", () => void loginWithGoogle());
elements.logout.addEventListener("click", () => void signOut(auth));
elements.device.addEventListener("change", subscribeDeviceContents);
elements.send.addEventListener("click", () => void sendInstruction());
elements.content.addEventListener("keydown", (event) => {
  if (composerSendKey === null || elements.send.disabled) return;
  if (!shouldSubmitComposer(
    event.key,
    event.ctrlKey,
    event.shiftKey,
    event.altKey,
    event.metaKey,
    event.isComposing || event.keyCode === 229,
    composerSendKey,
  )) return;
  event.preventDefault();
  void sendInstruction();
});
elements.content.addEventListener("input", () => {
  updateComposerSendButton();
  saveCurrentComposerDraft();
});
elements.content.addEventListener("paste", (event) => {
  const files = clipboardImageFiles(event.clipboardData);
  if (!files.length) return;
  event.preventDefault();
  void addFiles(files);
});
const stopHistoryEndFollowing = (): void => {
  historyFollowingEnd = false;
  historyScrollVersion += 1;
};
elements.conversationBody.addEventListener("wheel", stopHistoryEndFollowing, { passive: true });
elements.conversationBody.addEventListener("touchstart", stopHistoryEndFollowing, { passive: true });
elements.conversationBody.addEventListener("pointerdown", stopHistoryEndFollowing, { passive: true });
elements.conversationBody.addEventListener("scroll", () => {
  if (isConversationHistoryNearEnd()) historyFollowingEnd = true;
}, { passive: true });
document.addEventListener("keydown", (event) => {
  if (!["ArrowUp", "PageUp", "PageDown", "Home", "End"].includes(event.key)) return;
  if (event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement || event.target instanceof HTMLSelectElement) return;
  stopHistoryEndFollowing();
});
new ResizeObserver(() => scheduleHistoryEndFollow()).observe(elements.history);
const showOlderHistory = byId<HTMLButtonElement>("show-older-history");
showOlderHistory.addEventListener("click", () => {
  const { conversationBody: body, history } = elements;
  const previousStart = Math.max(0, selectedHistoryEntries.length - visibleHistoryCount);
  const anchorSelector = `[data-history-index="${previousStart}"]`;
  const previousTop = history.querySelector(anchorSelector)?.getBoundingClientRect().top;
  stopHistoryEndFollowing();
  visibleHistoryCount += HISTORY_PAGE_SIZE;
  renderConversationHistory();
  const anchor = history.querySelector(anchorSelector);
  if (previousTop !== undefined && anchor) body.scrollTop += anchor.getBoundingClientRect().top - previousTop;
});
elements.cancelRun.addEventListener("click", () => void cancelActiveRun());
elements.usageRefresh.addEventListener("click", () => void refreshRuntime(true));
elements.model.addEventListener("change", () => void runtimeSettingChanged());
elements.reasoning.addEventListener("change", () => void runtimeSettingChanged());
elements.approvalLevel.addEventListener("change", () => void runtimeSettingChanged());
elements.provider.addEventListener("change", () => {
  if (!canEditRuntimeSettings()) return;
  applyOpenCodeUsage(undefined, "取得中…");
  setProviderModels(elements.model.value);
  updateReasoningOptions("");
  void runtimeSettingChanged();
});
elements.attachFile.addEventListener("click", () => elements.fileInput.click());
elements.fileInput.addEventListener("change", () => void addSelectedFiles());
elements.composer.addEventListener("dragenter", (event) => {
  if (!hasDraggedFiles(event.dataTransfer)) return;
  event.preventDefault();
  composerFileDragDepth += 1;
  elements.composer.classList.add("file-drag-active");
});
elements.composer.addEventListener("dragover", (event) => {
  if (!hasDraggedFiles(event.dataTransfer)) return;
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
});
elements.composer.addEventListener("dragleave", () => {
  composerFileDragDepth = Math.max(0, composerFileDragDepth - 1);
  if (!composerFileDragDepth) elements.composer.classList.remove("file-drag-active");
});
elements.composer.addEventListener("drop", (event) => {
  if (!hasDraggedFiles(event.dataTransfer)) return;
  event.preventDefault();
  composerFileDragDepth = 0;
  elements.composer.classList.remove("file-drag-active");
  void addFiles([...(event.dataTransfer?.files ?? [])]);
});
elements.approve.addEventListener("click", () => void resolveApproval("accept"));
elements.approveAlways.addEventListener("click", () => void resolveApproval("acceptAlways"));
elements.decline.addEventListener("click", () => void resolveApproval("decline"));
elements.treeMenu.addEventListener("click", () => setMobileSidebarOpen(!elements.sidebar.classList.contains("mobile-open")));
elements.sidebarBackdrop.addEventListener("click", () => setMobileSidebarOpen(false));
document.addEventListener("touchstart", (event) => {
  if (!mobileLayout() || event.touches.length !== 1) return;
  const touch = event.touches[0];
  sidebarSwipe = {
    touchId: touch.identifier,
    startX: touch.clientX,
    startY: touch.clientY,
    sidebarOpen: elements.sidebar.classList.contains("mobile-open"),
  };
}, { capture: true, passive: true });
document.addEventListener("touchmove", (event) => {
  if (!sidebarSwipe) return;
  const touch = [...event.touches].find((item) => item.identifier === sidebarSwipe?.touchId);
  if (!touch) return;
  const horizontalDistance = touch.clientX - sidebarSwipe.startX;
  const verticalDistance = touch.clientY - sidebarSwipe.startY;
  const action = sidebarSwipeAction(sidebarSwipe.startX, touch.clientX, verticalDistance, sidebarSwipe.sidebarOpen);
  if (action !== "none") {
    event.preventDefault();
    sidebarSwipe = undefined;
    setMobileSidebarOpen(action === "open");
  } else if (Math.abs(verticalDistance) > 48
    || (!sidebarSwipe.sidebarOpen && horizontalDistance < -10)
    || (sidebarSwipe.sidebarOpen && horizontalDistance > 10)) {
    sidebarSwipe = undefined;
  }
}, { capture: true, passive: false });
const endSidebarSwipe = (): void => { sidebarSwipe = undefined; };
document.addEventListener("touchend", endSidebarSwipe, { capture: true, passive: true });
document.addEventListener("touchcancel", endSidebarSwipe, { capture: true, passive: true });
document.addEventListener("keydown", (event) => { if (event.key === "Escape") setMobileSidebarOpen(false); });
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" || !elements.device.value || !elements.chat.value) return;
  markChatRead(elements.device.value, elements.chat.value);
  scheduleTreeRender();
});
window.addEventListener("resize", () => {
  updateVisualViewportHeight();
  if (!mobileLayout()) setMobileSidebarOpen(false);
});
window.addEventListener("hashchange", () => {
  const selection = chatSelectionFromHash(location.hash);
  if (selection) beginRestoreSelection(selection);
});
setInterval(renderDevices, 15_000);

onAuthStateChanged(auth, (current) => {
  user = current;
  loadComposerDrafts(current?.uid);
  loadChatReadStates(current?.uid);
  restoredSelection = current ? chatSelectionFromHash(location.hash) ?? loadStoredSelection(current.uid) : undefined;
  elements.login.hidden = Boolean(current);
  elements.startupLoading.hidden = !current;
  elements.app.hidden = !current;
  elements.logout.hidden = !current;
  clearError();
  stopSubscriptions();
  loadSubagentCollapse(current?.uid);
  if (current) subscribeDevices();
});

async function loginWithGoogle(): Promise<void> {
  clearError();
  elements.googleLogin.disabled = true;
  try {
    await signInWithPopup(auth, new GoogleAuthProvider());
  } catch (error) {
    showError(error);
  } finally {
    elements.googleLogin.disabled = false;
  }
}

function subscribeDevices(): void {
  if (!user) return;
  deviceUnsubscribe = onSnapshot(collection(db, "users", user.uid, "devices"), (snapshot) => {
    elements.startupLoading.hidden = true;
    devices = snapshot.docs;
    const previousDeviceId = elements.device.value;
    renderDevices();
    reconcileDeviceSubscriptions();
    if (elements.device.value !== subscribedDeviceId || elements.device.value !== previousDeviceId) {
      subscribeDeviceContents();
    }
  }, (error) => {
    elements.startupLoading.hidden = true;
    showError(error);
  });
}

function renderDevices(): void {
  const selected = elements.device.value || restoredSelection?.deviceId || "";
  replaceOptions(elements.device, devices.map((item) => ({ value: item.id, label: deviceLabel(item) })), selected, true);
  const current = devices.find((item) => item.id === elements.device.value);
  if (current && (selected === "" || selected !== elements.device.value)) expandedDeviceIds.add(current.id);
  const signature = devices.map((item) => `${item.id}:${deviceLabel(item)}`).join("|");
  if (signature !== renderedDeviceSignature) {
    renderedDeviceSignature = signature;
    renderTree();
    renderConversationHeader();
  }
}

function deviceLabel(item: QueryDocumentSnapshot<DocumentData>): string {
  return `${text(item.data().displayName) || item.id} — ${deviceOnline(item) ? "online" : "offline"}`;
}

function deviceOnline(item: QueryDocumentSnapshot<DocumentData>): boolean {
  const data = item.data();
  const lastSeen = timestamp(data.lastSeenAt);
  const heartbeat = typeof data.heartbeatSeconds === "number" ? data.heartbeatSeconds : 30;
  return text(data.status) === "online" && Date.now() - lastSeen <= Math.max(60, heartbeat * 3) * 1000;
}

function subscribeDeviceContents(): void {
  taskUnsubscribe?.();
  renderedTreeSignature = "";
  renderedConversationSignature = "";
  activeApproval = undefined;
  pendingCreatedChat = undefined;
  subscribedDeviceId = elements.device.value;
  elements.project.value = "";
  elements.chat.value = "";
  elements.newChat.checked = true;
  elements.history.innerHTML = '<p class="muted">左のツリーからチャットを選択してください。</p>';
  renderTree();
  renderConversationHeader();
  if (!user || !elements.device.value) return;
  reconcileDeviceSubscriptions();
  const deviceRef = doc(db, "users", user.uid, "devices", elements.device.value);
  taskUnsubscribe = onSnapshot(query(collection(deviceRef, "tasks"), where("operation", "!=", "get_artifact")), (snapshot) => {
    tasks = [...snapshot.docs].sort((a, b) => timestamp(b.data().createdAt) - timestamp(a.data().createdAt)).slice(0, 30);
    reconcilePendingCancel();
    reconcileOptimisticTaskStatus();
    reconcileCreatedChatSelection();
    renderedConversationSignature = "";
    renderConversationHeader();
  }, showError);
  subscribeDeviceProjects(elements.device.value, deviceRef);
  syncSelectedDeviceControls();
}

function reconcileDeviceSubscriptions(): void {
  if (!user) return;
  const deviceIds = new Set(devices.map((device) => device.id));
  for (const [deviceId, unsubscribe] of projectUnsubscribes) {
    if (deviceIds.has(deviceId)) continue;
    unsubscribe();
    projectUnsubscribes.delete(deviceId);
    chatUnsubscribes.get(deviceId)?.();
    chatUnsubscribes.delete(deviceId);
    for (const key of [...chatsByDeviceProject.keys()]) if (key.startsWith(`${deviceId}/`)) chatsByDeviceProject.delete(key);
    projectsByDevice.delete(deviceId);
  }
  for (const device of devices) {
    if (!projectUnsubscribes.has(device.id)) {
      subscribeDeviceProjects(device.id, doc(db, "users", user.uid, "devices", device.id));
    }
    if (!chatUnsubscribes.has(device.id)) subscribeDeviceChats(device.id, doc(db, "users", user.uid, "devices", device.id));
  }
}

function subscribeDeviceProjects(deviceId: string, deviceRef: ReturnType<typeof doc>): void {
  if (projectUnsubscribes.has(deviceId)) return;
  const unsubscribe = onSnapshot(collection(deviceRef, "projects"), (snapshot) => {
    const previousProjectId = elements.project.value || (restoredSelection?.deviceId === deviceId ? restoredSelection.projectId : "");
    const nextProjects = sortBySyncOrder(snapshot.docs.filter((item) => !isArchived(item.data())));
    projectsByDevice.set(deviceId, nextProjects);
    if (deviceId === elements.device.value) {
      replaceOptions(elements.project, nextProjects.map((item) => ({ value: item.id, label: text(item.data().displayName) || item.id })), previousProjectId, true);
    }
    if (deviceId === elements.device.value && elements.project.value !== previousProjectId) {
      elements.chat.value = "";
      elements.newChat.checked = Boolean(elements.project.value);
    }
    if (deviceId === elements.device.value && elements.project.value && elements.project.value !== previousProjectId) {
      expandedProjectIds.add(treeProjectKey(deviceId, elements.project.value));
    }
    renderTree();
    renderConversationHeader();
    tryRestoreSelection();
    if (deviceId === elements.device.value && elements.project.value && elements.project.value !== previousProjectId) {
      void refreshRuntime();
    }
  }, showError);
  projectUnsubscribes.set(deviceId, unsubscribe);
}

function subscribeDeviceChats(deviceId: string, deviceRef: ReturnType<typeof doc>): void {
  if (chatUnsubscribes.has(deviceId)) return;
  const unsubscribe = onSnapshot(collection(deviceRef, "chats"), (snapshot) => {
    updateChatReadStates(deviceId, snapshot.docs.filter((item) => !isArchived(item.data())));
    for (const key of [...chatsByDeviceProject.keys()]) if (key.startsWith(`${deviceId}/`)) chatsByDeviceProject.delete(key);
    const grouped = new Map<string, Array<QueryDocumentSnapshot<DocumentData>>>();
    for (const chat of snapshot.docs.filter((item) => !isArchived(item.data()))) {
      const projectId = text(chat.data().projectId);
      if (!projectId) continue;
      const chats = grouped.get(projectId) ?? [];
      chats.push(chat);
      grouped.set(projectId, chats);
    }
    for (const [projectId, chats] of grouped) chatsByDeviceProject.set(treeProjectKey(deviceId, projectId), sortBySyncOrder(chats));
    reconcileOptimisticHistory(deviceId);
    reconcileCreatedChatSelection();
    if (deviceId === elements.device.value) {
      reconcilePendingCancel();
      syncHiddenChatOptions(elements.project.value);
      const selected = selectedChats(elements.project.value);
      if (elements.chat.value && !selected.some((item) => item.id === elements.chat.value)) {
        elements.chat.value = "";
        elements.newChat.checked = Boolean(elements.project.value);
      }
      renderConversationHeader();
      renderRunProgress();
    }
    tryRestoreSelection();
    scheduleTreeRender();
  }, showError);
  chatUnsubscribes.set(deviceId, unsubscribe);
}

function renderTree(): void {
  const signature = treeSignature();
  if (signature === renderedTreeSignature) return;
  renderedTreeSignature = signature;
  elements.projectTree.replaceChildren();
  elements.treeEmpty.hidden = devices.length > 0;
  for (const device of devices) {
    const deviceGroup = div("tree-node device-node");
    const deviceRow = div("tree-row");
    const deviceExpanded = expandedDeviceIds.has(device.id);
    const deviceToggle = treeToggle(deviceExpanded, deviceExpanded ? "PCを閉じる" : "PCを開く");
    deviceToggle.addEventListener("click", (event) => {
      event.stopPropagation();
      toggleExpanded(expandedDeviceIds, device.id);
    });
    const deviceButton = treeButton("▣", text(device.data().displayName) || device.id, "pc", device.id === elements.device.value);
    const online = deviceOnline(device);
    const deviceStatus = document.createElement("span");
    deviceStatus.className = `status-dot tree-device-status${online ? " online" : ""}`;
    deviceStatus.title = online ? "オンライン" : "オフライン";
    deviceStatus.setAttribute("aria-label", deviceStatus.title);
    deviceButton.append(deviceStatus);
    deviceButton.addEventListener("click", () => selectDevice(device.id));
    deviceRow.append(deviceToggle, deviceButton);
    deviceGroup.append(deviceRow);
    if (deviceExpanded) {
      const deviceChildren = div("tree-children");
      for (const project of projectsByDevice.get(device.id) ?? []) {
        const projectGroup = div("tree-node project-node");
        const projectRow = div("tree-row");
        const projectKey = treeProjectKey(device.id, project.id);
        const projectExpanded = expandedProjectIds.has(projectKey);
        const projectChats = chatsByDeviceProject.get(projectKey) ?? [];
        const projectToggle = projectChats.length > 0
          ? treeToggle(projectExpanded, projectExpanded ? "プロジェクトを閉じる" : "プロジェクトを開く")
          : treeSpacer();
        if (projectChats.length > 0) {
          projectToggle.addEventListener("click", (event) => {
            event.stopPropagation();
            toggleExpanded(expandedProjectIds, projectKey);
          });
        }
        const projectButton = treeButton("▰", text(project.data().displayName) || project.id, "project", device.id === elements.device.value && project.id === elements.project.value);
        if (!projectExpanded) {
          const childIndicators = projectChats.map((chat) => chatIndicatorForDocument(device.id, chat));
          appendTreeIndicator(projectButton, projectTreeIndicator(childIndicators), true);
        }
        projectButton.addEventListener("click", () => selectProject(device.id, project.id));
        projectRow.append(projectToggle, projectButton);
        projectGroup.append(projectRow);
        if (projectExpanded) {
          const projectChildren = div("tree-children");
          const collapseKey = (chatId: string) => JSON.stringify([device.id, project.id, chatId]);
          for (const { chat, depth, hidden, hasChildren } of groupChatTree(
            projectChats, (chat) => text(chat.data().parentChatId), (chat) => collapsedSubagentParents.has(collapseKey(chat.id)),
          )) {
            if (hidden) continue;
            const chatRow = div("tree-row chat-row");
            chatRow.style.paddingInlineStart = `${Math.min(depth, 6) * 18}px`;
            const key = collapseKey(chat.id);
            const expanded = !collapsedSubagentParents.has(key);
            const toggle = hasChildren
              ? treeToggle(expanded, expanded ? "サブエージェントを折りたたむ" : "サブエージェントを展開する")
              : treeSpacer();
            if (hasChildren) {
              toggle.dataset.subagentToggle = key;
              toggle.addEventListener("click", (event) => {
                event.stopPropagation();
                const restoreFocus = document.activeElement === toggle;
                if (collapsedSubagentParents.has(key)) collapsedSubagentParents.delete(key);
                else collapsedSubagentParents.add(key);
                saveSubagentCollapse();
                renderTree();
                if (restoreFocus)
                  elements.projectTree.querySelector<HTMLButtonElement>(`[data-subagent-toggle="${CSS.escape(key)}"]`)?.focus();
              });
            }
            const chatButton = treeButton("●", text(chat.data().title) || "New Chat", "chat", device.id === elements.device.value && project.id === elements.project.value && chat.id === elements.chat.value);
            if (chat.data().hasAutomation === true) appendAutomationIndicator(chatButton, chat.data().hasEnabledAutomation === true);
            appendTreeIndicator(chatButton, chatIndicatorForDocument(device.id, chat), false);
            chatButton.addEventListener("click", () => selectChat(device.id, project.id, chat.id));
            chatRow.append(toggle, chatButton);
            projectChildren.append(chatRow);
          }
          projectGroup.append(projectChildren);
        }
        deviceChildren.append(projectGroup);
      }
      deviceGroup.append(deviceChildren);
    }
    elements.projectTree.append(deviceGroup);
  }
}

function treeSignature(): string {
  const devicesSignature = devices.map((device) => `${device.id}:${deviceLabel(device)}`).join("|");
  const projectsSignature = devices.map((device) => (projectsByDevice.get(device.id) ?? []).map((project) => {
    const key = treeProjectKey(device.id, project.id);
    const chats = chatsByDeviceProject.get(key) ?? [];
    return `${key}:${text(project.data().displayName)}:${expandedProjectIds.has(key)}:${chats.map((chat) => {
      const activeRunStatus = isObject(chat.data().activeRun) ? text(chat.data().activeRun.status) : "";
      const unread = chatReadStates.get(chatReadKey(device.id, chat.id))?.unread === true;
      return `${chat.id}:${text(chat.data().parentChatId)}:${text(chat.data().title)}:${chat.data().hasAutomation === true}:${chat.data().hasEnabledAutomation === true}:${chatTreeIndicator(activeRunStatus, unread)}`;
    }).join(",")}`;
  }).join("|")).join("|");
  return `${elements.device.value}:${elements.project.value}:${elements.chat.value}:${[...expandedDeviceIds].join(",")}:${JSON.stringify([...collapsedSubagentParents])}:${devicesSignature}:${projectsSignature}`;
}

function treeButton(icon: string, label: string, kind: "pc" | "project" | "chat", selected: boolean): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `tree-label ${kind}${selected ? " selected" : ""}`;
  const iconNode = document.createElement("span"); iconNode.className = "tree-icon"; iconNode.textContent = icon;
  const textNode = document.createElement("span"); textNode.className = "tree-text"; textNode.textContent = label; textNode.title = label;
  button.append(iconNode, textNode);
  return button;
}

function chatIndicatorForDocument(deviceId: string, chat: QueryDocumentSnapshot<DocumentData>): "running" | "unread" | "none" {
  const activeRunStatus = isObject(chat.data().activeRun) ? text(chat.data().activeRun.status) : "";
  return chatTreeIndicator(activeRunStatus, chatReadStates.get(chatReadKey(deviceId, chat.id))?.unread === true);
}

function appendAutomationIndicator(button: HTMLButtonElement, hasEnabledAutomation: boolean): void {
  const indicator = document.createElement("span");
  indicator.className = `tree-automation-indicator${hasEnabledAutomation ? "" : " all-disabled"}`;
  indicator.textContent = "◷";
  indicator.title = hasEnabledAutomation ? "有効なオートメーションがあります" : "オートメーションはすべて無効です";
  indicator.setAttribute("aria-label", indicator.title);
  button.append(indicator);
}

function appendTreeIndicator(button: HTMLButtonElement, indicator: "running" | "unread" | "none", project: boolean): void {
  if (indicator === "none") return;
  const indicatorNode = document.createElement("span");
  indicatorNode.className = `tree-chat-indicator ${indicator}`;
  indicatorNode.title = indicator === "running"
    ? project ? "配下のチャットが思考中" : "思考中"
    : project ? "配下のチャットに未読あり" : "未読あり";
  indicatorNode.setAttribute("aria-label", indicatorNode.title);
  button.append(indicatorNode);
}

function treeToggle(expanded: boolean, label: string): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "tree-toggle";
  button.textContent = expanded ? "▾" : "▸";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-expanded", String(expanded));
  return button;
}

function treeSpacer(): HTMLSpanElement {
  const spacer = document.createElement("span");
  spacer.className = "tree-toggle-spacer";
  return spacer;
}

function toggleExpanded(collection: Set<string>, id: string): void {
  if (collection.has(id)) collection.delete(id);
  else collection.add(id);
  renderTree();
}

function scheduleTreeRender(): void {
  if (treeRenderFrame !== undefined) return;
  treeRenderFrame = window.requestAnimationFrame(() => {
    treeRenderFrame = undefined;
    renderTree();
  });
}

function selectDevice(deviceId: string): void {
  if (elements.device.value === deviceId && subscribedDeviceId === deviceId) {
    expandedDeviceIds.add(deviceId);
    syncSelectedDeviceControls();
    renderTree();
    return;
  }
  elements.device.value = deviceId;
  expandedDeviceIds.add(deviceId);
  renderDevices();
  subscribeDeviceContents();
}

function selectProject(deviceId: string, projectId: string, clearHash = true): void {
  if (elements.device.value !== deviceId) selectDevice(deviceId);
  elements.project.value = projectId;
  elements.chat.value = "";
  elements.newChat.checked = true;
  saveStoredSelection({ deviceId, projectId, chatId: "" });
  syncHiddenChatOptions(projectId);
  expandedProjectIds.add(treeProjectKey(deviceId, projectId));
  renderTree();
  renderConversationHeader();
  void refreshRuntime();
  setMobileSidebarOpen(false);
  if (clearHash && location.hash) history.pushState(null, "", `${location.pathname}${location.search}`);
}

function selectChat(deviceId: string, projectId: string, chatId: string): void {
  if (elements.device.value !== deviceId || elements.project.value !== projectId) selectProject(deviceId, projectId, false);
  elements.chat.value = chatId;
  elements.newChat.checked = false;
  markChatRead(deviceId, chatId);
  const selection = { deviceId, projectId, chatId };
  saveStoredSelection(selection);
  setChatSelectionHash(selection, true);
  renderTree();
  renderConversationHeader();
  void refreshRuntime();
  setMobileSidebarOpen(false);
}

function beginRestoreSelection(selection: WorkspaceSelection): void {
  restoredSelection = selection;
  if (elements.device.value !== selection.deviceId && devices.some((device) => device.id === selection.deviceId)) {
    elements.device.value = selection.deviceId;
    expandedDeviceIds.add(selection.deviceId);
    subscribeDeviceContents();
    return;
  }
  tryRestoreSelection();
}

function tryRestoreSelection(): void {
  const target = restoredSelection;
  if (!target || elements.device.value !== target.deviceId) return;
  if (!(projectsByDevice.get(target.deviceId) ?? []).some((project) => project.id === target.projectId)) return;
  const chats = chatsByDeviceProject.get(treeProjectKey(target.deviceId, target.projectId)) ?? [];
  if (target.chatId && !chats.some((chat) => chat.id === target.chatId)) return;
  restoredSelection = undefined;
  elements.project.value = target.projectId;
  syncHiddenChatOptions(target.projectId);
  elements.chat.value = target.chatId;
  elements.newChat.checked = !target.chatId;
  if (target.chatId) markChatRead(target.deviceId, target.chatId);
  saveStoredSelection(target);
  if (target.chatId) setChatSelectionHash(target, false);
  expandedDeviceIds.add(target.deviceId);
  expandedProjectIds.add(treeProjectKey(target.deviceId, target.projectId));
  renderedConversationSignature = "";
  renderTree();
  renderConversationHeader();
  void refreshRuntime();
}

function setChatSelectionHash(selection: ChatSelection, push: boolean): void {
  const hash = chatSelectionHash(selection);
  if (location.hash === hash) return;
  const url = `${location.pathname}${location.search}${hash}`;
  if (push) history.pushState(null, "", url);
  else history.replaceState(null, "", url);
}

function selectionStorageKey(uid: string): string {
  return `codex-lite-remote:last-chat:${uid}`;
}

function subagentCollapseStorageKey(uid: string): string {
  return `codex-lite-remote:collapsed-subagents:${uid}`;
}

function loadSubagentCollapse(uid?: string): void {
  collapsedSubagentParents.clear();
  if (!uid) return;
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(subagentCollapseStorageKey(uid)) ?? "[]");
    if (Array.isArray(stored)) {
      for (const key of stored) if (typeof key === "string") collapsedSubagentParents.add(key);
    }
  } catch { /* The tree remains usable if browser storage is unavailable. */ }
}

function saveSubagentCollapse(): void {
  if (!user) return;
  try {
    localStorage.setItem(subagentCollapseStorageKey(user.uid), JSON.stringify([...collapsedSubagentParents]));
  } catch { /* Keep the current in-memory view if browser storage is unavailable. */ }
}

function loadStoredSelection(uid: string): WorkspaceSelection | undefined {
  try {
    const value = JSON.parse(localStorage.getItem(selectionStorageKey(uid)) || "null") as unknown;
    if (!isObject(value)) return undefined;
    const deviceId = text(value.deviceId); const projectId = text(value.projectId); const chatId = text(value.chatId);
    return deviceId && projectId ? { deviceId, projectId, chatId } : undefined;
  } catch { return undefined; }
}

function saveStoredSelection(selection: WorkspaceSelection): void {
  if (!user) return;
  localStorage.setItem(selectionStorageKey(user.uid), JSON.stringify(selection));
}

function composerDraftStorageKey(uid: string): string {
  return `codex-lite-remote-drafts:${uid}`;
}

function loadComposerDrafts(uid?: string): void {
  composerDrafts = new Map();
  if (!uid) return;
  try {
    const stored = JSON.parse(localStorage.getItem(composerDraftStorageKey(uid)) || "{}");
    if (!isObject(stored)) return;
    for (const [key, value] of Object.entries(stored)) {
      if (!isObject(value) || typeof value.content !== "string" || typeof value.updatedAt !== "number") continue;
      composerDrafts.set(key, { content: value.content, updatedAt: value.updatedAt });
    }
  } catch {
    localStorage.removeItem(composerDraftStorageKey(uid));
  }
}

function syncComposerDraftContext(): void {
  const next = composerDraftContextKey(elements.device.value, elements.project.value, elements.chat.value);
  if (next === composerDraftContext) return;
  saveComposerDraft(composerDraftContext, elements.content.value);
  composerDraftContext = next;
  elements.content.value = next ? composerDrafts.get(next)?.content || "" : "";
}

function saveCurrentComposerDraft(): void {
  syncComposerDraftContext();
  saveComposerDraft(composerDraftContext, elements.content.value);
}

function saveComposerDraft(context: string, content: string): void {
  if (!user || !context) return;
  if (content) composerDrafts.set(context, { content, updatedAt: Date.now() });
  else composerDrafts.delete(context);
  const retained = [...composerDrafts.entries()]
    .sort((left, right) => right[1].updatedAt - left[1].updatedAt)
    .slice(0, 50);
  composerDrafts = new Map(retained);
  try {
    localStorage.setItem(composerDraftStorageKey(user.uid), JSON.stringify(Object.fromEntries(retained)));
  } catch (error) {
    showError(error instanceof Error ? `下書きを保存できませんでした。${error.message}` : "下書きを保存できませんでした。");
  }
}

function chatReadStorageKey(uid: string): string {
  return `codex-lite-remote-chat-read-v4:${uid}`;
}

function chatReadKey(deviceId: string, chatId: string): string {
  return `${deviceId}\n${chatId}`;
}

function loadChatReadStates(uid?: string): void {
  chatReadStates.clear();
  if (!uid) return;
  try {
    const stored = JSON.parse(localStorage.getItem(chatReadStorageKey(uid)) || "{}");
    if (!isObject(stored)) return;
    for (const [key, value] of Object.entries(stored)) {
      if (!isObject(value) || typeof value.version !== "string") continue;
      chatReadStates.set(key, { version: value.version, unread: value.unread === true });
    }
  } catch {
    localStorage.removeItem(chatReadStorageKey(uid));
  }
}

function saveChatReadStates(): void {
  if (!user) return;
  localStorage.setItem(chatReadStorageKey(user.uid), JSON.stringify(Object.fromEntries(chatReadStates)));
}

function updateChatReadStates(deviceId: string, chats: Array<QueryDocumentSnapshot<DocumentData>>): void {
  const currentKeys = new Set(chats.map((chat) => chatReadKey(deviceId, chat.id)));
  let changed = false;
  for (const key of [...chatReadStates.keys()]) {
    if (!key.startsWith(`${deviceId}\n`) || currentKeys.has(key)) continue;
    chatReadStates.delete(key);
    changed = true;
  }
  for (const chat of chats) {
    const key = chatReadKey(deviceId, chat.id);
    const version = chat.data().storedMessageVersion;
    if (typeof version !== "string") continue;
    const previous = chatReadStates.get(key);
    const visible = document.visibilityState === "visible" && deviceId === elements.device.value && chat.id === elements.chat.value;
    const next = messageReadState(previous, version, visible);
    if (!previous || previous.version !== next.version || previous.unread !== next.unread) {
      chatReadStates.set(key, next);
      changed = true;
    }
  }
  if (changed) saveChatReadStates();
}

function markChatRead(deviceId: string, chatId: string): void {
  const key = chatReadKey(deviceId, chatId);
  const previous = chatReadStates.get(key);
  if (!previous?.unread) return;
  chatReadStates.set(key, { ...previous, unread: false });
  saveChatReadStates();
  renderedTreeSignature = "";
}

function syncSelectedHistorySubscription(): void {
  const selectedChat = selectedChats(elements.project.value).find((item) => item.id === elements.chat.value);
  const generation = selectedChat ? text(selectedChat.data().historyGeneration) : "";
  const historyChat = user && elements.device.value && elements.chat.value ? `${elements.device.value}\n${elements.chat.value}` : "";
  const desiredKey = historyChat ? `${historyChat}\n${generation || "@pending"}` : "";
  if (desiredKey === selectedHistoryKey) return;
  const loadVersion = ++historyLoadVersion;
  selectedHistoryKey = desiredKey;
  if (historyChat !== selectedHistoryChat || !generation) {
    selectedHistoryChat = historyChat;
    selectedHistorySignature = "";
    selectedHistoryEntries = [];
  }
  setHistoryLoading(Boolean(desiredKey && generation));
  if (!user || !desiredKey || !selectedChat || !generation) return;
  const chunkIds = Array.isArray(selectedChat.data().historyChunkIds)
    ? selectedChat.data().historyChunkIds.filter((item: unknown): item is string => typeof item === "string")
    : [];
  const expectedHashes = Array.isArray(selectedChat.data().historyChunkHashes)
    ? selectedChat.data().historyChunkHashes.filter((item: unknown): item is string => typeof item === "string")
    : [];
  void loadSelectedHistoryChunks(desiredKey, loadVersion, chunkIds, expectedHashes);
}

async function loadSelectedHistoryChunks(
  selectionKey: string,
  loadVersion: number,
  chunkIds: string[],
  expectedHashes: string[],
): Promise<void> {
  try {
    const chunkDocs: Array<QueryDocumentSnapshot<DocumentData>> = [];
    const chunksRef = collection(db, "users", user!.uid, "devices", elements.device.value, "historyChunks");
    for (let offset = 0; offset < chunkIds.length; offset += 30) {
      const snapshot = await getDocs(query(chunksRef, where(documentId(), "in", chunkIds.slice(offset, offset + 30))));
      chunkDocs.push(...snapshot.docs);
    }
    if (loadVersion !== historyLoadVersion || selectedHistoryKey !== selectionKey) return;
    const actual = chunkDocs.map((chunk) => ({ index: number(chunk.data().index), hash: text(chunk.data().hash) }));
    if (!historyChunksAreComplete(expectedHashes, actual)) {
      setHistoryLoading(false);
      showError("会話履歴の同期データが不完全です。Remote Agentの同期完了を待って再読み込みしてください。");
      return;
    }
    const ordered = [...chunkDocs].sort((left, right) => number(left.data().index) - number(right.data().index));
    const nextSignature = ordered.map((chunk) => `${chunk.id}:${text(chunk.data().hash)}`).join("|");
    if (nextSignature !== selectedHistorySignature) {
      const entries = parseHistoryChunk(ordered.map((chunk) => text(chunk.data().payload)).join(""))
        .filter(isHistoryEntry);
      selectedHistoryEntries = sortConversationTimeline(entries.map((entry, sourceOrder) => ({ entry, createdAt: entry.createdAt, sourceOrder })))
        .map(({ entry }) => entry);
      selectedHistorySignature = nextSignature;
      reconcileOptimisticHistory(elements.device.value);
      renderedConversationSignature = "";
    }
    setHistoryLoading(false);
    renderConversationHeader();
  } catch (error) {
    if (loadVersion !== historyLoadVersion || selectedHistoryKey !== selectionKey) return;
    setHistoryLoading(false);
    showError(error);
  }
}

function mobileLayout(): boolean {
  return window.matchMedia("(max-width: 760px)").matches;
}

function setMobileSidebarOpen(open: boolean): void {
  const next = mobileLayout() && open;
  elements.sidebar.classList.toggle("mobile-open", next);
  elements.sidebarBackdrop.hidden = !next;
  elements.treeMenu.setAttribute("aria-expanded", String(next));
  elements.treeMenu.setAttribute("aria-label", next ? "プロジェクト一覧を閉じる" : "プロジェクト一覧を開く");
}

function renderConversationHeader(): void {
  syncComposerDraftContext();
  syncSelectedHistorySubscription();
  const device = devices.find((item) => item.id === elements.device.value);
  const project = selectedProjects().find((item) => item.id === elements.project.value);
  const chat = selectedChats(elements.project.value).find((item) => item.id === elements.chat.value);
  const deviceName = device ? text(device.data().displayName) || device.id : "PC";
  const projectName = project ? text(project.data().displayName) || project.id : "プロジェクト";
  const chatName = chat ? text(chat.data().title) || "New Chat" : projectName;
  elements.breadcrumb.textContent = project ? `${deviceName} / ${projectName}` : "プロジェクトを選択してください";
  elements.conversationTitle.textContent = chat ? chatName : project ? "新しいチャット" : "会話";
  elements.conversationStatus.textContent = chat ? (text(chat.data().status) || "待機中") : "待機中";
  elements.send.textContent = chat ? "送信" : "新規チャットを作成";
  updateComposerSendButton();
  elements.content.disabled = !project;
  updateRuntimeSettingsControls();
  elements.attachFile.disabled = !project;
  elements.usagePanel.hidden = !project || Boolean(chat);
  const optimistic = selectedOptimisticInstructions();
  const accepted = optimistic.filter((item) => item.state === "accepted");
  const queued = optimistic.filter((item) => item.state !== "accepted");
  const conversationSelection = `${elements.device.value}:${elements.project.value}:${elements.chat.value}`;
  const conversationSignature = `${conversationSelection}:${selectedHistorySignature}:${accepted.map((item) => item.id).join(",")}`;
  if (conversationSignature !== renderedConversationSignature) {
    const selectionChanged = conversationSelection !== renderedConversationSelection;
    const previousOffset = elements.conversationBody.scrollTop;
    const position = historyUpdatePosition(selectionChanged, isConversationHistoryNearEnd(), historyFollowingEnd);
    if (selectionChanged) {
      visibleHistoryCount = HISTORY_PAGE_SIZE;
    } else if (position === "preserve" && typeof oldestRenderedHistoryId === "string") {
      const index = selectedHistoryEntries.findIndex((entry) => entry.id === oldestRenderedHistoryId);
      if (index >= 0) visibleHistoryCount = Math.max(visibleHistoryCount, selectedHistoryEntries.length - index);
    }
    renderedConversationSelection = conversationSelection;
    renderedConversationSignature = conversationSignature;
    renderConversationHistory();
    scheduleConversationHistoryPosition(chat ? position : "start", previousOffset);
  }
  renderSendQueue(queued);
  renderRunProgress();
}

function renderConversationHistory(): void {
  elements.history.replaceChildren();
  showOlderHistory.hidden = true;
  oldestRenderedHistoryId = undefined;
  const chat = selectedChats(elements.project.value).find((item) => item.id === elements.chat.value);
  const accepted = selectedOptimisticInstructions().filter((item) => item.state === "accepted");
  if (!chat) {
    if (!accepted.length) elements.history.append(paragraph(
      elements.project.value ? "メッセージを入力して、新しいチャットを開始できます。" : "左のツリーからチャットを選択してください。",
      "empty muted",
    ));
    appendConversationTimeline([], accepted);
    return;
  }
  const entries = selectedHistoryEntries;
  if (!entries.length && !accepted.length) {
    elements.history.append(paragraph("このチャットの履歴はまだ同期されていません。", "empty muted"));
    return;
  }
  const start = Math.max(0, entries.length - visibleHistoryCount);
  showOlderHistory.hidden = start === 0;
  oldestRenderedHistoryId = entries[start]?.id;
  appendConversationTimeline(entries.slice(start), accepted, start);
}

function appendConversationTimeline(
  entries: HistoryEntry[],
  accepted: (typeof optimisticInstructions),
  historyStart = 0,
): void {
  const timeline = sortConversationTimeline([
    ...entries.map((value, sourceOrder) => ({ type: "history" as const, value, createdAt: value.createdAt, sourceOrder })),
    ...accepted.map((value, index) => ({ type: "optimistic" as const, value, createdAt: value.createdAt, sourceOrder: entries.length + index })),
  ]);
  for (const item of timeline) {
    if (item.type === "optimistic") {
      appendAcceptedInstruction(item.value);
      continue;
    }
    const entry = item.value;
    const kind = historyKind(entry);
    const message = div(`message ${entry.role} ${kind}`);
    message.dataset.historyIndex = String(historyStart + item.sourceOrder);
    const meta = document.createElement("div");
    meta.className = "message-meta";
    meta.textContent = entry.role === "user" ? "あなた" : `Codex · ${historyKindLabel(kind)}`;
    if (entry.createdAt) meta.textContent += ` · ${formatDate(entry.createdAt)}`;
    const bubble = document.createElement("div");
    bubble.className = "message-bubble";
    const messageId = text(entry.id);
    const canReadArtifact = entry.role === "assistant" && messageId;
    const context = runtimeSelectionKey();
    const cacheKey = (artifactId: string) => JSON.stringify([context, messageId, artifactId]);
    renderMarkdown(bubble, entry.content, canReadArtifact
      ? (artifactId) => { void openArtifact(messageId, artifactId); } : undefined, canReadArtifact ? {
        cached: (artifactId) => inlineArtifactImages.get(cacheKey(artifactId)),
        load: (artifactId) => loadInlineArtifact(context, messageId, artifactId, cacheKey(artifactId)),
      } : undefined);
    message.append(meta, bubble);
    elements.history.append(message);
  }
}

function appendAcceptedInstruction(item: (typeof optimisticInstructions)[number]): void {
  const message = div("message user instruction optimistic");
  const meta = document.createElement("div");
  meta.className = "message-meta";
  meta.textContent = "あなた · 送信済み";
  const bubble = document.createElement("div");
  bubble.className = "message-bubble";
  renderMarkdown(bubble, item.content);
  message.append(meta, bubble);
  elements.history.append(message);
}

function renderSendQueue(items = selectedOptimisticInstructions()): void {
  elements.sendQueue.replaceChildren(...items.map((item) => {
    const row = div(`send-queue-item ${item.state}`);
    const state = document.createElement("span");
    state.className = "send-queue-state";
    state.textContent = item.state === "failed" ? "送信エラー" : item.state === "sending" ? "送信中" : "送信待ち";
    if (item.state !== "failed") state.prepend(spinner());
    const content = document.createElement("span");
    content.className = "send-queue-content";
    content.textContent = item.content;
    const attachments = document.createElement("span");
    attachments.className = "send-queue-state";
    attachments.textContent = item.attachmentCount ? `添付 ${item.attachmentCount}件` : "";
    const actions = document.createElement("span");
    actions.className = "send-queue-actions";
    if (item.state === "failed") {
      const retry = document.createElement("button");
      retry.type = "button";
      retry.textContent = "再送";
      retry.addEventListener("click", () => { void retryOptimisticInstruction(item); });
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "削除";
      remove.addEventListener("click", () => { deleteOptimisticInstruction(item); });
      actions.append(retry, remove);
    }
    row.append(state, content, attachments, actions);
    return row;
  }));
  elements.sendQueue.hidden = items.length === 0;
}

function isConversationHistoryNearEnd(): boolean {
  const { scrollTop, clientHeight, scrollHeight } = elements.conversationBody;
  return scrollHeight <= clientHeight || scrollTop + clientHeight >= scrollHeight - 1;
}

function scheduleConversationHistoryPosition(position: "start" | "end" | "preserve", previousOffset: number): void {
  const version = ++historyScrollVersion;
  historyFollowingEnd = position === "end";
  const apply = (): void => {
    if (version !== historyScrollVersion) return;
    const body = elements.conversationBody;
    if (position === "start") body.scrollTop = 0;
    else if (position === "end") body.scrollTop = body.scrollHeight;
    else body.scrollTop = Math.min(previousOffset, Math.max(0, body.scrollHeight - body.clientHeight));
  };
  window.requestAnimationFrame(() => {
    apply();
    window.requestAnimationFrame(apply);
  });
}

function scheduleHistoryEndFollow(): void {
  if (!historyFollowingEnd || historyFollowFrame !== undefined) return;
  historyFollowFrame = window.requestAnimationFrame(() => {
    historyFollowFrame = undefined;
    if (historyFollowingEnd) elements.conversationBody.scrollTop = elements.conversationBody.scrollHeight;
  });
}

function canSendInstruction(activeRunId: string): boolean {
  const projectId = elements.project.value;
  return canSubmitComposer({
    hasTarget: Boolean(user && elements.device.value && selectedProjects().some((project) => project.id === projectId)
      && (elements.newChat.checked || selectedChats(projectId).some((chat) => chat.id === elements.chat.value))),
    content: elements.content.value,
    hasAttachments: pendingAttachments.length > 0,
    runtimeReady: !runtimeSaving && elements.runtimeLoading.hidden && runtimeReadyKey === runtimeSelectionKey(),
    writingTask: writingComposerTask,
    hasActiveRun: Boolean(activeRunId),
    hasUsableModel: elements.model.selectedOptions.length > 0 && !isUnselectedModel(elements.model.value)
      && elements.provider.selectedOptions[0]?.disabled === false,
  });
}

function updateComposerSendButton(): void {
  elements.send.disabled = !canSendInstruction(elements.newChat.checked ? "" : selectedActiveRunId());
}

async function sendInstruction(): Promise<void> {
  const activeRunId = elements.newChat.checked ? "" : selectedActiveRunId();
  if (!canSendInstruction(activeRunId)) return;
  const content = elements.content.value.trim() || "添付ファイルを確認してください。";
  const operation: RemoteOperation = composerOperation(elements.newChat.checked, activeRunId);
  const deviceId = elements.device.value;
  const projectId = elements.project.value;
  const chatId = operation === "create_chat" ? undefined : elements.chat.value;
  const wireAttachments = pendingAttachments.map(({ previewUrl: _previewUrl, ...attachment }) => attachment);
  const payload: RemoteTaskPayload = {
    projectId,
    ...(operation === "create_chat" ? { title: titleFromFirstInstruction(content) } : { chatId }),
    ...(operation === "steer_run" ? { runId: activeRunId, requestId: `web:${crypto.randomUUID()}` } : {}),
    model: elements.model.value,
    content,
    ...(wireAttachments.length ? { attachments: wireAttachments } : {}),
  };
  const optimistic: OptimisticInstruction = {
    id: crypto.randomUUID(),
    deviceId,
    projectId,
    ...(chatId ? { chatId } : {}),
    content,
    attachmentCount: wireAttachments.length,
    createdAt: new Date().toISOString(),
    baselineCount: chatId ? syncedInstructionCount(deviceId, projectId, chatId, content) : 0,
    state: "queued" as const,
    operation,
    payload,
  };
  writingComposerTask = true;
  optimisticInstructions.push(optimistic);
  elements.content.value = "";
  saveCurrentComposerDraft();
  clearPendingAttachments();
  renderedConversationSignature = "";
  renderConversationHeader();
  clearError();
  try {
    const taskId = await createTask(operation, payload);
    optimistic.taskId = taskId;
    optimistic.state = "sending";
    renderedConversationSignature = "";
    reconcileOptimisticTaskStatus();
    renderConversationHeader();
    if (operation === "create_chat") {
      pendingCreatedChat = {
        taskId,
        deviceId,
        projectId,
        optimisticId: optimistic.id,
      };
      reconcileCreatedChatSelection();
    }
  } catch (error) {
    optimistic.state = "failed";
    renderedConversationSignature = "";
    renderConversationHeader();
    showError(error);
  }
  finally {
    writingComposerTask = false;
    updateComposerSendButton();
  }
}

async function retryOptimisticInstruction(item: OptimisticInstruction): Promise<void> {
  if (item.state !== "failed" || item.deviceId !== elements.device.value) return;
  const currentChat = (chatsByDeviceProject.get(treeProjectKey(item.deviceId, item.projectId)) ?? [])
    .find((chat) => chat.id === item.chatId);
  const runId = item.projectId === elements.project.value && item.chatId === elements.chat.value
    ? selectedActiveRunId() : text(currentChat?.data().activeRun?.id);
  const target = retryComposerTarget(item.operation, item.payload, runId);
  item.operation = target.operation;
  item.payload = target.payload;
  item.state = "queued";
  item.taskId = undefined;
  renderedConversationSignature = "";
  renderConversationHeader();
  clearError();
  try {
    const taskId = await createTask(item.operation, item.payload);
    item.taskId = taskId;
    item.state = "sending";
    if (item.operation === "create_chat") {
      pendingCreatedChat = {
        taskId,
        deviceId: item.deviceId,
        projectId: item.projectId,
        optimisticId: item.id,
      };
    }
    reconcileOptimisticTaskStatus();
  } catch (error) {
    item.state = "failed";
    showError(error);
  }
  renderedConversationSignature = "";
  renderConversationHeader();
}

function deleteOptimisticInstruction(item: OptimisticInstruction): void {
  if (item.state !== "failed") return;
  optimisticInstructions = optimisticInstructions.filter((candidate) => candidate !== item);
  if (pendingCreatedChat?.optimisticId === item.id) pendingCreatedChat = undefined;
  renderedConversationSignature = "";
  renderConversationHeader();
}

const artifactDialog = byId<HTMLDialogElement>("artifact-dialog");
const artifactTitle = byId<HTMLElement>("artifact-title");
const artifactStatus = byId<HTMLElement>("artifact-status");
const artifactPreview = byId<HTMLElement>("artifact-preview");
const artifactOpen = byId<HTMLAnchorElement>("artifact-open");
const artifactDownload = byId<HTMLAnchorElement>("artifact-download");
const inlineArtifactImages = new Map<string, string>();
const artifactImageMime: Record<string, string> = {
  png: "image/png", jpeg: "image/jpeg", jpg: "image/jpeg", webp: "image/webp", gif: "image/gif",
};
let inlineArtifactSession = 0;

async function loadInlineArtifact(context: string, messageId: string, artifactId: string, key: string): Promise<string> {
  if (runtimeSelectionKey() !== context) throw new Error("チャットが切り替わりました。");
  const cached = inlineArtifactImages.get(key);
  if (cached) return cached;
  const session = inlineArtifactSession;
  const device = devices.find(({ id }) => id === elements.device.value);
  if (!device || !deviceOnline(device)) throw new Error("PCに接続できません。");
  const result = await createTaskAndWait("get_artifact", {
    projectId: elements.project.value, chatId: elements.chat.value, messageId, artifactId,
  }, 35_000);
  const mime = artifactImageMime[text(result.name).split(".").at(-1)?.toLowerCase() ?? ""];
  if (typeof mime !== "string" || !mime.startsWith("image/") || typeof result.dataBase64 !== "string")
    throw new Error("プレビュー可能な画像を取得できませんでした。");
  const src = `data:${mime};base64,${result.dataBase64}`;
  const image = new Image();
  image.src = src;
  await image.decode();
  if (session !== inlineArtifactSession) throw new Error("接続状態が変わりました。");
  if (inlineArtifactImages.size >= 8) inlineArtifactImages.delete(inlineArtifactImages.keys().next().value!);
  inlineArtifactImages.set(key, src);
  return src;
}
let artifactUrl: string | undefined;
let artifactRequest = 0;
artifactDialog.addEventListener("close", () => {
  artifactRequest++;
  if (artifactUrl) URL.revokeObjectURL(artifactUrl);
  artifactUrl = undefined;
  artifactPreview.replaceChildren();
  for (const link of [artifactOpen, artifactDownload]) {
    link.hidden = true;
    link.removeAttribute("href");
  }
});

async function openArtifact(messageId: string, artifactId: string): Promise<void> {
  if (artifactDialog.open) return;
  const request = ++artifactRequest;
  artifactTitle.textContent = "成果物";
  artifactStatus.textContent = "PCからファイルを取得中…";
  artifactDialog.showModal();
  try {
    const device = devices.find(({ id }) => id === elements.device.value);
    if (!device || !deviceOnline(device)) throw new Error("PCに接続できないため、ファイルを開けません。");
    const result = await createTaskAndWait("get_artifact", {
      projectId: elements.project.value, chatId: elements.chat.value, messageId, artifactId,
    }, 35_000);
    if (request !== artifactRequest || !artifactDialog.open) return;
    const name = text(result.name);
    if (!name || typeof result.dataBase64 !== "string") throw new Error("ファイルを取得できませんでした。");
    const bytes = Uint8Array.from(atob(result.dataBase64), (character) => character.charCodeAt(0));
    const extension = name.split(".").at(-1)?.toLowerCase() ?? "";
    const mime = ({
      ...artifactImageMime, pdf: "application/pdf",
    } as Record<string, string>)[extension];
    artifactUrl = URL.createObjectURL(new Blob([bytes], { type: mime ?? "application/octet-stream" }));
    artifactTitle.textContent = name;
    artifactStatus.textContent = "";
    artifactDownload.href = artifactUrl;
    artifactDownload.download = name;
    artifactDownload.hidden = false;
    if (mime?.startsWith("image/")) {
      const image = document.createElement("img");
      image.decoding = "async";
      image.addEventListener("error", () => {
        if (request === artifactRequest) artifactStatus.textContent = "画像をプレビューできませんでした。";
      }, { once: true });
      image.src = artifactUrl;
      image.alt = name;
      artifactPreview.append(image);
    } else if (extension === "md" || extension === "markdown") {
      renderMarkdown(artifactPreview, new TextDecoder().decode(bytes));
    } else if (extension === "csv") {
      let csv: string;
      try {
        csv = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
      } catch {
        throw new Error("CSVプレビューはUTF-8に対応しています。");
      }
      const { rows, columns, truncated } = parseCsvPreview(csv);
      artifactStatus.textContent = rows.length === 0 ? "CSVにデータがありません。"
        : truncated ? "先頭200行・40列までを表示しています。" : `${rows.length} 行 × ${columns} 列`;
      if (rows.length) {
        const table = document.createElement("table");
        table.className = "artifact-csv-table";
        const header = table.createTHead().insertRow();
        for (let i = 0; i < columns; i++) {
          const cell = document.createElement("th");
          cell.scope = "col";
          cell.textContent = String(i + 1);
          header.append(cell);
        }
        const body = table.createTBody();
        for (const row of rows) {
          const tr = body.insertRow();
          for (let i = 0; i < columns; i++) tr.insertCell().textContent = row[i] ?? "";
        }
        artifactPreview.append(table);
      }
    } else if (["txt", "tsv"].includes(extension)) {
      const preview = document.createElement("pre");
      preview.textContent = new TextDecoder().decode(bytes);
      artifactPreview.append(preview);
    } else if (mime === "application/pdf") {
      artifactOpen.href = artifactUrl;
      artifactOpen.hidden = false;
    }
  } catch (error) {
    if (request === artifactRequest && artifactDialog.open) {
      artifactStatus.textContent = error instanceof Error ? error.message : "ファイルを取得できませんでした。";
    }
  }
}

async function createTaskAndWait(operation: RemoteOperation, payload: RemoteTaskPayload, timeoutMs = 25_000): Promise<Record<string, unknown>> {
  if (!user || !elements.device.value) throw new Error("接続先PCを選択してください。");
  const taskRef = doc(collection(db, "users", user.uid, "devices", elements.device.value, "tasks"));
  const isArtifact = operation === "get_artifact";
  const result = new Promise<Record<string, unknown>>((resolve, reject) => {
    let unsubscribe: Unsubscribe | undefined;
    const timer = window.setTimeout(() => {
      unsubscribe?.();
      reject(new Error(isArtifact ? "PCからのファイル取得がタイムアウトしました。" : operation === "resolve_approval"
        ? "承認結果を確認できませんでした。表示が更新されるまで、再送せずお待ちください。" : "Remote設定の取得がタイムアウトしました。"));
    }, timeoutMs);
    unsubscribe = onSnapshot(taskRef, (snapshot) => {
      if (!snapshot.exists()) return;
      const data = snapshot.data();
      const status = text(data.status);
      if (!["completed", "failed", "cancelled", "connection_lost"].includes(status)) return;
      window.clearTimeout(timer);
      unsubscribe?.();
      if (status === "completed" && isObject(data.result)) resolve(data.result);
      else reject(new Error(isObject(data.error) ? text(data.error.message) || "Remote操作に失敗しました。" : "Remote操作に失敗しました。"));
    }, (error) => {
      window.clearTimeout(timer);
      unsubscribe?.();
      reject(error);
    });
    const body: Record<string, unknown> = { operation, payload, status: "queued", createdAt: serverTimestamp(), updatedAt: serverTimestamp() };
    if (isArtifact) body.expiresAt = Timestamp.fromMillis(Date.now() + 60_000);
    void setDoc(taskRef, body).catch((error) => {
      window.clearTimeout(timer);
      unsubscribe?.();
      reject(error);
    });
  });
  return await result.finally(() => {
    if (isArtifact) void deleteDoc(taskRef).catch(() => showError("転送データを削除できませんでした。PC接続中の定期処理で削除します。"));
  });
}

async function addSelectedFiles(): Promise<void> {
  const files = [...(elements.fileInput.files ?? [])];
  elements.fileInput.value = "";
  await addFiles(files);
}

function clipboardImageFiles(data: DataTransfer | null): File[] {
  if (!data) return [];
  const files = [...data.items]
    .filter((item) => item.kind === "file" && isSupportedImageMimeType(item.type))
    .map((item) => item.getAsFile())
    .filter((file): file is File => Boolean(file));
  return files.length ? files : [...data.files].filter((file) => isSupportedImageMimeType(file.type));
}

function hasDraggedFiles(data: DataTransfer | null): boolean {
  return Boolean(data && [...data.types].includes("Files"));
}

async function addFiles(files: File[]): Promise<void> {
  try {
    for (const file of files) {
      if (pendingAttachments.length >= 4) throw new Error("添付ファイルは4件までです。");
      if (!file.size) throw new Error("空のファイルは添付できません。");
      const totalSize = pendingAttachments.reduce((sum, item) => sum + Math.ceil(item.dataBase64.length * 0.75), 0) + file.size;
      if (totalSize > 600_000) throw new Error("添付ファイルの合計は600 KiB以下にしてください。");
      const dataUrl = await readFileDataUrl(file);
      const image = isSupportedImageMimeType(file.type);
      pendingAttachments.push({
        name: file.name || `attachment-${Date.now()}`,
        mimeType: file.type || "application/octet-stream",
        kind: image ? "image" : "file",
        dataBase64: dataUrl.slice(dataUrl.indexOf(",") + 1),
        ...(image ? { previewUrl: dataUrl } : {}),
      });
    }
  } catch (error) { showError(error); }
  finally { renderPendingAttachments(); }
}

function readFileDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(reader.error || new Error("画像を読み込めませんでした。"));
    reader.readAsDataURL(file);
  });
}

function renderPendingAttachments(): void {
  updateComposerSendButton();
  elements.attachments.replaceChildren(...pendingAttachments.map((item, index) => {
    const wrapper = div("attachment");
    if (item.previewUrl) {
      const image = document.createElement("img"); image.src = item.previewUrl; image.alt = item.name;
      wrapper.append(image);
    } else {
      const file = document.createElement("span"); file.className = "attachment-file"; file.textContent = item.name; file.title = item.name;
      wrapper.append(file);
    }
    const remove = document.createElement("button"); remove.type = "button"; remove.textContent = "×"; remove.title = "添付を外す";
    remove.addEventListener("click", () => { pendingAttachments.splice(index, 1); renderPendingAttachments(); });
    wrapper.append(remove);
    return wrapper;
  }));
}

function clearPendingAttachments(): void {
  pendingAttachments = [];
  renderPendingAttachments();
}

async function createTask(operation: RemoteOperation, payload: RemoteTaskPayload): Promise<string> {
  if (!user || !elements.device.value) throw new Error("接続先PCを選択してください。");
  const taskRef = doc(collection(db, "users", user.uid, "devices", elements.device.value, "tasks"));
  const body: Record<string, unknown> = {
    operation, status: "queued", createdAt: serverTimestamp(), updatedAt: serverTimestamp(),
  };
  body.payload = payload;
  await setDoc(taskRef, body);
  return taskRef.id;
}

function reconcileCreatedChatSelection(): void {
  if (!pendingCreatedChat) return;
  const task = tasks.find((item) => item.id === pendingCreatedChat?.taskId);
  if (!task) return;
  const data = task.data();
  const chatId = taskChatId(data);
  const chats = chatsByDeviceProject.get(treeProjectKey(pendingCreatedChat.deviceId, pendingCreatedChat.projectId)) ?? [];
  const action = createdChatSelectionAction(
    text(data.status),
    chatId,
    chats.some((chat) => chat.id === chatId),
  );
  if (action === "wait") return;
  const target = pendingCreatedChat;
  pendingCreatedChat = undefined;
  if (action === "select") {
    const optimistic = optimisticInstructions.find((item) => item.id === target.optimisticId);
    if (optimistic) optimistic.chatId = chatId;
    selectChat(target.deviceId, target.projectId, chatId);
  }
}

function selectedOptimisticInstructions(): typeof optimisticInstructions {
  return optimisticInstructions.filter((item) => item.deviceId === elements.device.value
    && item.projectId === elements.project.value
    && (elements.chat.value ? item.chatId === elements.chat.value : !item.chatId));
}

function syncedInstructionCount(deviceId: string, projectId: string, chatId: string, content: string): number {
  if (!selectedHistoryKey.startsWith(`${deviceId}\n${chatId}\n`) || projectId !== elements.project.value) return 0;
  return selectedHistoryEntries.filter((entry) => entry.role === "user" && entry.content === content).length;
}

function reconcileOptimisticHistory(deviceId: string): void {
  const previousLength = optimisticInstructions.length;
  optimisticInstructions = optimisticInstructions.filter((item) => {
    if (item.deviceId !== deviceId || !item.chatId) return true;
    return syncedInstructionCount(item.deviceId, item.projectId, item.chatId, item.content) <= item.baselineCount;
  });
  if (optimisticInstructions.length !== previousLength) renderedConversationSignature = "";
}

function reconcileOptimisticTaskStatus(): void {
  let changed = false;
  for (const item of optimisticInstructions) {
    if (!item.taskId) continue;
    const task = tasks.find((candidate) => candidate.id === item.taskId);
    const status = task ? text(task.data().status) : "";
    const result = task?.data().result;
    if (isObject(result) && text(result.messageId) && text(result.createdAt)) {
      const createdAt = text(result.createdAt);
      if (item.createdAt !== createdAt || item.state !== "accepted") {
        item.createdAt = createdAt;
        item.state = "accepted";
        changed = true;
      }
      // A failure after acceptance belongs to the run, not the send queue.
      continue;
    }
    if (["failed", "cancelled", "connection_lost"].includes(status) && item.state !== "failed") {
      item.state = "failed";
      changed = true;
    } else if (status === "completed" && item.state !== "accepted") {
      item.state = "accepted";
      changed = true;
    } else if (["claimed", "running", "waiting_for_approval"].includes(status) && item.state === "queued") {
      item.state = "sending";
      changed = true;
    }
  }
  if (changed) {
    renderedConversationSignature = "";
    renderConversationHeader();
  }
}

function renderRunProgress(): void {
  updateRuntimeSettingsControls();
  const task = visibleActiveTask();
  const liveRun = selectedDesktopRun();
  const taskRun = task ? taskRunId(task.data()) : "";
  if (!task || (taskRun && liveRun && taskRun !== text(liveRun.id))) {
    activeApproval = undefined;
    if (liveRun) renderDesktopRunProgress(liveRun);
    else {
      elements.runProgress.hidden = true;
      elements.approvalActions.hidden = true;
      elements.cancelRun.hidden = true;
    }
    return;
  }
  renderActiveTask(task);
}

function selectedDesktopRun(): Record<string, unknown> | undefined {
  const chat = selectedChats(elements.project.value).find((item) => item.id === elements.chat.value);
  if (!chat || !isObject(chat.data().activeRun) || !text(chat.data().activeRun.id)) return undefined;
  return chat.data().activeRun as Record<string, unknown>;
}

function selectedActiveRunId(): string {
  const desktopRunId = text(selectedDesktopRun()?.id);
  if (desktopRunId) return desktopRunId;
  const task = visibleActiveTask();
  return task ? taskRunId(task.data()) : "";
}

function renderDesktopRunProgress(run: Record<string, unknown>): void {
  const activity = activityCountLabel(number(run.activityCount));
  const cancelling = pendingCancelRunId === text(run.id);
  elements.runProgress.hidden = false;
  elements.runProgressText.textContent = cancelling
    ? "実行を停止中 — 送信済み"
    : `デスクトップで会話を実行中 — ${statusLabel(text(run.status) || "running")}${activity ? ` / ${activity}` : ""}`;
  elements.runProgressText.prepend(spinner());
  elements.cancelRun.hidden = pendingCancelRunId === text(run.id) || !text(run.id) || !["running", "waiting_for_approval"].includes(text(run.status) || "running");
  renderRunApproval(text(run.id), text(run.status), run.approval, cancelling, number(run.approvalCount));
}

function renderActiveTask(task: QueryDocumentSnapshot<DocumentData>): void {
  const data = task.data();
  const status = text(data.status);
  const runId = taskRunId(data);
  const isCancelTask = text(data.operation) === "cancel_run";
  const cloudRun = selectedDesktopRun();
  const current = text(cloudRun?.id) === runId ? cloudRun : undefined;
  const activity = activityCountLabel(number(cloudRun?.activityCount ?? data.activityCount));
  const activityDetail = activity ? ` / ${activity}` : "";
  const cancelling = isCancelTask || pendingCancelRunId === runId;
  elements.runProgress.hidden = false;
  elements.runProgressText.textContent = cancelling
    ? `実行を停止中 — ${statusLabel(status)}`
    : `${operationLabel(text(data.operation))} — ${statusLabel(text(current?.status) || status)}${activityDetail}`;
  elements.runProgressText.prepend(spinner());
  elements.cancelRun.hidden = isCancelTask || pendingCancelRunId === runId || !runId || !["queued", "claimed", "running", "waiting_for_approval"].includes(status);

  renderRunApproval(runId, current ? text(current.status) : status, current ? current.approval : data.approval, cancelling, number(current?.approvalCount));
}

function approvalDecisionKey(approval: NonNullable<typeof activeApproval>): string {
  return JSON.stringify([elements.device.value, approval.runId, approval.requestId]);
}

function renderRunApproval(runId: string, status: string, value: unknown, cancelling: boolean, count = 0): void {
  activeApproval = cancelling ? undefined : webRunApproval(runId, status, value);
  const key = activeApproval ? approvalDecisionKey(activeApproval) : "";
  const decided = acknowledgedApprovalDecisions.has(key);
  const pending = pendingApprovalDecisions.has(key);
  elements.approvalActions.hidden = !activeApproval || decided;
  elements.approve.hidden = !activeApproval?.canApprove;
  elements.approveAlways.hidden = !activeApproval?.canApproveAlways;
  elements.decline.hidden = !activeApproval?.canDecline;
  elements.approve.disabled = elements.approveAlways.disabled = elements.decline.disabled = pending;
  elements.approvalSummary.textContent = activeApproval
    ? `${count > 1 ? `承認待ち${count}件 · ` : ""}${activeApproval.summary}${activeApproval.canApproveAlways ? `\n常に許可で保存する範囲:\n${activeApproval.savePatterns.join("\n")}` : ""}` : "";
}

async function cancelActiveRun(): Promise<void> {
  const runId = selectedActiveRunId();
  if (!runId || pendingCancelRunId === runId) return;
  pendingCancelRunId = runId;
  pendingCancelTaskId = "";
  renderRunProgress();
  try {
    pendingCancelTaskId = await createTask("cancel_run", {
      runId,
      projectId: elements.project.value,
      chatId: elements.chat.value,
    });
    clearError();
  } catch (error) {
    pendingCancelRunId = "";
    pendingCancelTaskId = "";
    renderRunProgress();
    showError(error);
  }
}

function reconcilePendingCancel(): void {
  if (!pendingCancelRunId || !pendingCancelTaskId) return;
  const cancelTask = tasks.find((task) => task.id === pendingCancelTaskId);
  if (!cancelTask) return;
  const status = text(cancelTask.data().status);
  if (["failed", "cancelled", "connection_lost"].includes(status)) {
    pendingCancelRunId = "";
    pendingCancelTaskId = "";
    return;
  }
  const desktopRunId = text(selectedDesktopRun()?.id);
  if (status === "completed" && desktopRunId !== pendingCancelRunId) {
    pendingCancelRunId = "";
    pendingCancelTaskId = "";
  }
}

async function resolveApproval(decision: "accept" | "acceptAlways" | "decline"): Promise<void> {
  const approval = activeApproval;
  if (!approval || !(decision === "accept" ? approval.canApprove : decision === "acceptAlways" ? approval.canApproveAlways : approval.canDecline)) return;
  const key = approvalDecisionKey(approval);
  if (pendingApprovalDecisions.has(key) || acknowledgedApprovalDecisions.has(key)) return;
  const selectedAtSubmission = runtimeSelectionKey();
  pendingApprovalDecisions.add(key);
  renderRunProgress();
  try {
    await createTaskAndWait("resolve_approval", { runId: approval.runId, requestId: approval.requestId, decision });
    acknowledgedApprovalDecisions.add(key);
    if (acknowledgedApprovalDecisions.size > 128) acknowledgedApprovalDecisions.delete(acknowledgedApprovalDecisions.values().next().value!);
    if (selectedAtSubmission === runtimeSelectionKey()) clearError();
  } catch (error) {
    if (selectedAtSubmission === runtimeSelectionKey() && activeApproval && approvalDecisionKey(activeApproval) === key) showError(error);
  } finally {
    pendingApprovalDecisions.delete(key);
    renderRunProgress();
  }
}

function visibleActiveTask(): QueryDocumentSnapshot<DocumentData> | undefined {
  const projectId = elements.project.value;
  const chatId = elements.chat.value;
  if (!projectId || !chatId) return undefined;
  return tasks.find((task) => {
    const data = task.data();
    if (["get_runtime", "update_runtime"].includes(text(data.operation))) return false;
    if (!isActiveTaskStatus(text(data.status)) || taskProjectId(data) !== projectId) return false;
    const taskChat = taskChatId(data);
    return Boolean(taskChat) && taskChat === chatId;
  });
}

function taskProjectId(data: DocumentData): string {
  return isObject(data.payload) ? text(data.payload.projectId) : "";
}

function taskChatId(data: DocumentData): string {
  if (isObject(data.payload) && text(data.payload.chatId)) return text(data.payload.chatId);
  if (isObject(data.result) && isObject(data.result.chat)) return text(data.result.chat.id);
  return "";
}

function taskRunId(data: DocumentData): string {
  return text(data.runId) || (isObject(data.result) ? text(data.result.runId) : "");
}

function isActiveTaskStatus(status: string): boolean {
  return ["queued", "claimed", "running", "waiting_for_approval"].includes(status);
}

function operationLabel(operation: string): string {
  return ({ send_message: "会話を実行中", create_chat: "新しいチャットを作成中", steer_run: "追加指示を実行中", cancel_run: "実行を停止中", resolve_approval: "承認を処理中" } as Record<string, string>)[operation] || "操作を実行中";
}

function statusLabel(status: string): string {
  return ({ queued: "待機中", claimed: "接続中", running: "実行中", waiting_for_approval: "承認待ち" } as Record<string, string>)[status] || status;
}

function stopSubscriptions(): void {
  inlineArtifactImages.clear();
  inlineArtifactSession++;
  deviceUnsubscribe?.(); taskUnsubscribe?.();
  for (const unsubscribe of projectUnsubscribes.values()) unsubscribe();
  for (const unsubscribe of chatUnsubscribes.values()) unsubscribe();
  projectUnsubscribes.clear();
  chatUnsubscribes.clear();
  deviceUnsubscribe = taskUnsubscribe = undefined;
  subscribedDeviceId = "";
  renderedDeviceSignature = "";
  activeApproval = undefined;
  pendingCreatedChat = undefined;
  pendingCancelRunId = "";
  pendingCancelTaskId = "";
  optimisticInstructions = [];
  runtimeKey = "";
  runtimeReadyKey = "";
  reasoningByModel = {};
  clearPendingAttachments();
  setMobileSidebarOpen(false);
  devices = [];
  tasks = [];
  projectsByDevice = new Map();
  chatsByDeviceProject = new Map();
  expandedDeviceIds.clear();
  expandedProjectIds.clear();
  renderedTreeSignature = "";
  renderedConversationSignature = "";
  renderedConversationSelection = "";
  selectedHistoryKey = "";
  selectedHistoryChat = "";
  selectedHistorySignature = "";
  selectedHistoryEntries = [];
  visibleHistoryCount = HISTORY_PAGE_SIZE;
  oldestRenderedHistoryId = undefined;
  showOlderHistory.hidden = true;
  historyLoadVersion += 1;
  historyScrollVersion += 1;
  composerDraftContext = "";
  elements.content.value = "";
  updateComposerSendButton();
  elements.history.innerHTML = '<p class="empty muted">左のツリーからチャットを選択してください。</p>';
  setHistoryLoading(false);
  elements.runtimeLoading.hidden = true;
  elements.runProgress.hidden = true;
  elements.approvalActions.hidden = true;
  renderTree();
}

async function loadFirebaseConfig(): Promise<FirebasePublicConfig> {
  const response = await fetch("/firebase-config.json", { cache: "no-store" });
  if (!response.ok) throw new Error("firebase-config.json がありません。設定手順を確認してください。");
  return await response.json() as FirebasePublicConfig;
}

function replaceOptions(select: HTMLSelectElement, options: Array<{ value: string; label: string }>, selected: string, selectFirstWhenEmpty = false): void {
  select.replaceChildren(...options.map(({ value, label }) => {
    const option = document.createElement("option"); option.value = value; option.textContent = label; return option;
  }));
  if (options.some((item) => item.value === selected)) select.value = selected;
  else if (selected === "" && selectFirstWhenEmpty && options.length > 0) select.value = options[0].value;
  else select.value = "";
}

function syncHiddenChatOptions(projectId: string): void {
  if (projectId !== elements.project.value) return;
  const selected = elements.chat.value;
  const chats = selectedChats(projectId);
  replaceOptions(elements.chat, chats.map((item) => ({
    value: item.id,
    label: `${text(item.data().title) || "New Chat"}${text(item.data().status) !== "idle" ? ` — ${text(item.data().status)}` : ""}`,
  })), selected);
}

function syncSelectedDeviceControls(): void {
  if (!elements.device.value) return;
  const previousProjectId = elements.project.value;
  const nextProjects = selectedProjects();
  replaceOptions(elements.project, nextProjects.map((item) => ({ value: item.id, label: text(item.data().displayName) || item.id })), previousProjectId, true);
  if (elements.project.value !== previousProjectId) {
    elements.chat.value = "";
    elements.newChat.checked = Boolean(elements.project.value);
  }
  renderTree();
  renderConversationHeader();
  if (elements.project.value) void refreshRuntime();
}

async function refreshRuntime(force = false): Promise<void> {
  if (!elements.device.value || !elements.project.value) return;
  const key = runtimeSelectionKey();
  if (!force && runtimeKey === key) return;
  runtimeKey = key;
  if (runtimeReadyKey !== key) elements.openCodeUsage.hidden = true;
  applyOpenCodeUsage(undefined, "取得中…");
  elements.runtimeLoading.hidden = false;
  updateComposerSendButton();
  elements.usageRefresh.disabled = true;
  elements.model.disabled = true;
  elements.provider.disabled = true;
  elements.reasoning.disabled = true;
  elements.approvalLevel.disabled = true;
  try {
    const result = await createTaskAndWait("get_runtime", {
      projectId: elements.project.value,
      ...(elements.chat.value ? { chatId: elements.chat.value } : {}),
    });
    if (runtimeKey !== key) return;
    applyRuntime(result);
    runtimeReadyKey = key;
    clearError();
  } catch (error) {
    if (runtimeKey === key) {
      runtimeKey = "";
      runtimeReadyKey = "";
      applyOpenCodeUsage(undefined, "取得不可");
      showError(error);
    }
  } finally {
    if (runtimeKey === key || !runtimeKey) elements.runtimeLoading.hidden = true;
    updateComposerSendButton();
    elements.usageRefresh.disabled = false;
    updateRuntimeSettingsControls();
  }
}

function runtimeSelectionKey(): string { return `${elements.device.value}/${elements.project.value}/${elements.chat.value}`; }
function canEditRuntimeSettings(): boolean {
  return Boolean(elements.project.value) && runtimeReadyKey === runtimeSelectionKey() && !runtimeApplying && !runtimeSaving
    && elements.runtimeLoading.hidden
    && !selectedOptimisticInstructions().some((item) => item.state === "queued" || item.state === "sending")
    && !visibleActiveTask() && !selectedDesktopRun();
}

function updateRuntimeSettingsControls(): void {
  const disabled = !canEditRuntimeSettings();
  elements.provider.disabled = elements.approvalLevel.disabled = elements.model.disabled = elements.reasoning.disabled = disabled;
}
function setProviderModels(current: string): void {
  const provider = elements.provider.value;
  const native = provider === "opencode";
  elements.openCodeUsage.hidden = !native;
  elements.approvalLevel.title = native ? "OpenCode標準ではOpenCodeの権限ルールに従います。WSLのシェルはサンドボックスではありません。" : "";
  for (const option of elements.approvalLevel.options) {
    if (option.value === "approve-for-me") option.textContent = native ? "OpenCode標準" : "自動で承認";
    if (option.value === "full-access") option.disabled = native;
  }
  if (native && elements.approvalLevel.value === "full-access") elements.approvalLevel.value = "ask-for-approval";
  const { selected, choices } = modelSelection(provider, current, runtimeModels);
  replaceSelectOptions(elements.model, choices.map((value) => ({
    value, label: isUnselectedModel(value) ? "利用可能なモデルなし" : modelName(value) || "既定",
  })), selected);
}

function applyRuntime(result: Record<string, unknown>): void {
  const settings = isObject(result.settings) ? result.settings : result;
  const models = isObject(result.models) ? result.models : {};
  const currentModel = text(settings.model);
  const availableModels = Array.isArray(models.availableModels) ? models.availableModels.filter((item): item is string => typeof item === "string")
    : Array.isArray(settings.availableModels) ? settings.availableModels.filter((item): item is string => typeof item === "string") : [];
  reasoningByModel = isObject(models.reasoningEffortsByModel)
    ? Object.fromEntries(Object.entries(models.reasoningEffortsByModel).map(([model, efforts]) => [model, Array.isArray(efforts) ? efforts.filter((item): item is string => typeof item === "string") : []]))
    : {};
  runtimeApplying = true;
  elements.approvalLevel.value = permissionModeForSettings(text(settings.permissionProfile), text(settings.approvalsReviewer));
  runtimeModels = ["", ...availableModels];
  const apiConfigured = models.openAiApiConfigured === true || settings.openAiApiConfigured === true;
  const deepSeekConfigured = models.deepSeekConfigured === true || settings.deepSeekConfigured === true || availableModels.some((model) => providerForModel(model) === "deepseek");
  const openCodeInstalled = models.openCodeInstalled === true || settings.openCodeInstalled === true;
  replaceSelectOptions(elements.provider, [
    { value: "openai", label: "OpenAIサブスク" },
    { value: "openai-api", label: apiConfigured ? "OpenAI API" : "OpenAI API（未設定）" },
    { value: "deepseek", label: deepSeekConfigured ? "DeepSeek API" : "DeepSeek API（未設定）" },
    { value: "opencode", label: openCodeInstalled ? "OpenCode / OpenAI API" : "OpenCode（未導入）" },
  ], providerForModel(currentModel));
  for (const option of Array.from(elements.provider.options)) {
    option.disabled = (option.value === "openai-api" && !apiConfigured) || (option.value === "deepseek" && !deepSeekConfigured) || (option.value === "opencode" && !openCodeInstalled);
  }
  setProviderModels(currentModel);
  updateReasoningOptions(text(settings.reasoningEffort));
  runtimeApplying = false;
  applyUsage(isObject(result.usage) ? result.usage : undefined, text(result.usageError));
  applyOpenCodeUsage(isObject(result.openCodeUsage) ? result.openCodeUsage : undefined, "取得不可");
}

function updateReasoningOptions(selected = ""): void {
  const fallback = providerForModel(elements.model.value) === "opencode" ? [""] : ["", "low", "medium", "high", "xhigh", "max"];
  const efforts = [...new Set(["", ...(reasoningByModel[elements.model.value] ?? fallback)])];
  replaceSelectOptions(elements.reasoning, efforts.map((value) => ({ value, label: value || "既定" })), selected);
}

async function runtimeSettingChanged(): Promise<void> {
  if (!canEditRuntimeSettings()) return;
  if (document.activeElement === elements.model) {
    runtimeApplying = true;
    updateReasoningOptions("");
    runtimeApplying = false;
  }
  elements.model.disabled = true;
  elements.provider.disabled = true;
  runtimeSaving = true;
  updateComposerSendButton();
  elements.reasoning.disabled = true;
  elements.approvalLevel.disabled = true;
  try {
    const permission = permissionSettingsForMode(elements.approvalLevel.value);
    await createTaskAndWait("update_runtime", {
      projectId: elements.project.value,
      ...(elements.chat.value ? { chatId: elements.chat.value } : {}),
      model: elements.model.value,
      reasoningEffort: elements.reasoning.value,
      ...permission,
    });
    runtimeKey = "";
    await refreshRuntime(true);
  } catch (error) {
    applyOpenCodeUsage(undefined, "取得不可");
    showError(error);
  }
  finally {
    runtimeSaving = false;
    updateComposerSendButton();
    updateRuntimeSettingsControls();
  }
}

function applyUsage(usage: Record<string, unknown> | undefined, error: string): void {
  const provider = usage ? text(usage.provider) || "openai" : "";
  const isDeepSeek = provider === "deepseek";
  elements.usagePanel.classList.toggle("deepseek", isDeepSeek);
  elements.usagePanel.classList.toggle("openai-api", provider === "openai-api" || provider === "opencode");
  elements.usageProvider.textContent = provider ? `提供元: ${isDeepSeek ? "DeepSeek" : provider === "opencode" ? "OpenCode / OpenAI API" : provider === "openai-api" ? "OpenAI API" : "OpenAI / Codex"}` : "提供元: 取得不可";
  const fetchedAt = Date.parse(text(usage?.fetchedAt));
  const observedAt = Number.isFinite(fetchedAt) ? fetchedAt : Date.now();
  applyUsageWindow(elements.usageFiveText, elements.usageFiveBar, elements.usageFiveStart, elements.usageFiveEnd, usage && isObject(usage.fiveHour) ? usage.fiveHour : undefined, error, observedAt);
  applyUsageWindow(elements.usageWeekText, elements.usageWeekBar, elements.usageWeekStart, elements.usageWeekEnd, usage && isObject(usage.weekly) ? usage.weekly : undefined, error, observedAt);
  const breakdown = usage && isObject(usage.breakdown) ? usage.breakdown : undefined;
  applyUsageBreakdownWindow(elements.usageFiveTokens, elements.usageFiveProjects, breakdown && isObject(breakdown.fiveHour) ? breakdown.fiveHour : undefined);
  applyUsageBreakdownWindow(elements.usageWeekTokens, elements.usageWeekProjects, breakdown && isObject(breakdown.weekly) ? breakdown.weekly : undefined);
  const credits = usage && isObject(usage.codexCredits) ? usage.codexCredits : undefined;
  const deepSeekBalance = usage && isObject(usage.deepseekBalance) ? usage.deepseekBalance : undefined;
  elements.usageCredits.textContent = isDeepSeek
    ? deepSeekBalanceLabel(deepSeekBalance)
    : credits ? remainingChargeLabel(credits) : error ? "取得不可" : "未取得";
}

function applyOpenCodeUsage(usage: Record<string, unknown> | undefined, emptyStatus: string): void {
  const auth = !usage ? emptyStatus : usage.installed === false ? "OpenCode：未導入"
    : usage.apiKeyConfigured === true ? "OpenAI APIキー認証：設定済み"
    : usage.apiKeyConfigured === false ? "OpenAI APIキー認証：未設定" : "OpenAI APIキー認証：確認不可";
  elements.openCodeUsageStatus.textContent = auth + (text(usage?.selectedModel) ? `  ｜  選択中：${text(usage?.selectedModel)}` : "");
  const last = isObject(usage?.lastRun) ? usage.lastRun : undefined;
  const states: Record<string, string> = { succeeded: "成功", failed: "失敗", running: "実行中", cancelled: "停止" };
  const observedAt = Date.parse(text(last?.observedAt));
  const observedLabel = Number.isFinite(observedAt) ? new Intl.DateTimeFormat("ja-JP", { dateStyle: "short", timeStyle: "short" }).format(observedAt) : "";
  elements.openCodeUsageLastRun.hidden = !last;
  elements.openCodeUsageLastRun.textContent = last ? `最終実行：${states[text(last.status)] ?? "不明"}  ${modelName(text(last.model))}  ${observedLabel}` : "";
  const windows = isObject(usage?.costWindows) ? usage.costWindows : undefined;
  applyOpenCodeCostWindow(elements.openCodeFiveTotal, elements.openCodeFiveChart, windows?.fiveHour, emptyStatus);
  applyOpenCodeCostWindow(elements.openCodeWeeklyTotal, elements.openCodeWeeklyChart, windows?.weekly, emptyStatus);
}

function openCodeMetric(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

function formatOpenCodeCost(value: number | undefined): string {
  return value === undefined ? "未取得" : value > 0 && value < 0.0001 ? "< $0.0001"
    : value.toLocaleString("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 4 });
}

function applyOpenCodeCostWindow(label: HTMLElement, track: HTMLElement, value: unknown, emptyStatus: string): void {
  track.replaceChildren();
  track.dataset.axisTop = "USD";
  const window = isObject(value) ? value : undefined;
  const tokens = openCodeMetric(window?.totalTokens);
  const total = openCodeMetric(window?.estimatedUsd);
  label.textContent = !window ? emptyStatus : tokens === undefined ? "記録なし"
    : `${formatOpenCodeCost(total)}  ｜  ${tokens.toLocaleString("ja-JP")} tokens`
      + (total !== undefined && window.costComplete !== true ? "（費用未取得分あり）" : "");
  for (const [key, css] of [["startAt", "usage-start"], ["endAt", "usage-end"]]) {
    const tick = document.createElement("small");
    tick.className = css;
    tick.textContent = formatUsageTime(new Date(text(window?.[key])));
    track.append(tick);
  }
  const chart = cumulativeCostChart(window?.hourlyCumulativeUsd, total);
  if (!chart) {
    const note = document.createElement("div");
    note.className = "usage-cost-empty";
    note.textContent = window && tokens === undefined ? "記録なし" : "未取得";
    track.append(note);
    return;
  }
  track.dataset.axisTop = formatOpenCodeCost(chart.ceiling);
  const svg = createUsagePlot();
  appendUsageLine(svg, chart.line.map(({ x, y }) => `${x},${y}`).join(" "), "seagreen", "1.5");
  track.prepend(svg);
  const marker = document.createElement("span");
  const latest = chart.line[chart.line.length - 1];
  marker.className = "usage-cost-marker";
  marker.style.left = `${latest.x}%`;
  marker.style.top = `${latest.y}%`;
  marker.title = `累積推定費用: ${formatOpenCodeCost(total)}`;
  track.append(marker);
}

function applyUsageBreakdownWindow(total: HTMLElement, projects: HTMLOListElement, window: Record<string, unknown> | undefined): void {
  const totalTokens = window && typeof window.totalTokens === "number" ? window.totalTokens : undefined;
  total.textContent = totalTokens === undefined ? "未取得" : `合計 ${formatTokenCount(totalTokens)} tokens`;
  renderUsageRanking(projects, window && Array.isArray(window.projects) ? window.projects : []);
}

function renderUsageRanking(list: HTMLOListElement, rows: unknown[]): void {
  list.replaceChildren();
  const validRows = rows.filter(isObject).slice(0, 5);
  if (validRows.length === 0) {
    const item = document.createElement("li");
    item.className = "empty";
    item.textContent = "この期間の取得分なし";
    list.append(item);
    return;
  }
  for (const row of validRows) {
    const item = document.createElement("li");
    const content = document.createElement("span");
    const labelElement = document.createElement("span");
    const tokenElement = document.createElement("span");
    const label = text(row.name);
    const tokens = typeof row.totalTokens === "number" ? row.totalTokens : 0;
    content.className = "usage-ranking-row";
    labelElement.className = "usage-ranking-label";
    tokenElement.className = "usage-ranking-value";
    labelElement.textContent = label;
    tokenElement.textContent = formatTokenCount(tokens);
    content.append(labelElement, tokenElement);
    item.append(content);
    item.title = `${label}: ${tokens.toLocaleString()} tokens`;
    list.append(item);
  }
}

function formatTokenCount(value: number): string {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)}k`;
  return value.toLocaleString();
}

function applyUsageWindow(label: HTMLElement, bar: HTMLElement, startLabel: HTMLElement, endLabel: HTMLElement, window: Record<string, unknown> | undefined, error: string, observedAt: number): void {
  const track = bar.parentElement;
  track?.querySelectorAll(".usage-plot, .usage-sample, .usage-history-note").forEach((item) => item.remove());
  bar.hidden = true;
  startLabel.textContent = "";
  endLabel.textContent = "";
  if (!window) {
    label.textContent = error ? "取得不可" : "未取得";
    return;
  }
  const used = typeof window.usedPercent === "number" ? Math.max(0, Math.min(100, window.usedPercent)) : 0;
  const remaining = Math.max(0, Math.min(100, typeof window.remainingPercent === "number" ? window.remainingPercent : 100 - used));
  const reset = text(window.resetsAt);
  label.textContent = `残り ${remaining.toFixed(0)}%（使用 ${used.toFixed(0)}%）${reset ? ` リセット ${formatUsageTime(new Date(reset))}` : ""}`;
  const chart = usageChart(window, observedAt);
  if (!chart) return;
  const svg = createUsagePlot();
  appendUsageLine(svg, "0,0 100,100", "#aab4c3", "1.2");
  if (chart.historyLine.length >= 2) {
    appendUsageLine(svg, chart.historyLine.map(({ x, y }) => `${x},${y}`).join(" "), "steelblue", "1.5");
  }
  track?.prepend(svg);
  for (const point of chart.history) {
    const sample = document.createElement("i");
    sample.className = "usage-sample";
    sample.style.left = `${point.x}%`;
    sample.style.top = `${point.y}%`;
    track?.insertBefore(sample, bar);
  }
  if (chart.history.length === 0) {
    const note = document.createElement("div");
    note.className = "usage-history-note";
    note.textContent = `残量履歴を記録中（${chart.history.length}件）`;
    track?.append(note);
  }
  bar.hidden = false;
  bar.dataset.pace = chart.pace;
  bar.style.left = `${chart.current.x}%`;
  bar.style.top = `${chart.current.y}%`;
  bar.title = `現在: 残り ${remaining.toFixed(0)}%`;
  startLabel.textContent = formatUsageTime(new Date(chart.start));
  endLabel.textContent = formatUsageTime(new Date(chart.reset));
}

function createUsagePlot(): SVGSVGElement {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.classList.add("usage-plot");
  svg.setAttribute("viewBox", "0 0 100 100");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  return svg;
}

function appendUsageLine(svg: SVGSVGElement, points: string, color: string, width: string): void {
  const path = document.createElementNS(svg.namespaceURI, "polyline");
  path.setAttribute("points", points);
  path.setAttribute("fill", "none");
  path.setAttribute("stroke", color);
  path.setAttribute("stroke-width", width);
  path.setAttribute("vector-effect", "non-scaling-stroke");
  path.setAttribute("stroke-linecap", "round");
  svg.append(path);
}

function formatUsageTime(value: Date): string {
  if (Number.isNaN(value.getTime())) return "";
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${pad(value.getMonth() + 1)}/${pad(value.getDate())} ${pad(value.getHours())}:${pad(value.getMinutes())}`;
}

function replaceSelectOptions(select: HTMLSelectElement, options: Array<{ value: string; label: string }>, selected: string): void {
  select.replaceChildren(...options.map(({ value, label }) => {
    const option = document.createElement("option"); option.value = value; option.textContent = label; return option;
  }));
  select.value = options.some((item) => item.value === selected) ? selected : "";
}

function timestamp(value: unknown): number {
  return isObject(value) && typeof value.toMillis === "function" ? Number(value.toMillis()) : 0;
}
function selectedProjects(): Array<QueryDocumentSnapshot<DocumentData>> {
  return projectsByDevice.get(elements.device.value) ?? [];
}
function selectedChats(projectId: string): Array<QueryDocumentSnapshot<DocumentData>> {
  return chatsByDeviceProject.get(treeProjectKey(elements.device.value, projectId)) ?? [];
}
function treeProjectKey(deviceId: string, projectId: string): string {
  return `${deviceId}/${projectId}`;
}
function formatDate(value: string): string {
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}
function text(value: unknown): string { return typeof value === "string" ? value : ""; }
function number(value: unknown): number { return typeof value === "number" && Number.isFinite(value) ? value : 0; }
function isObject(value: unknown): value is Record<string, unknown> { return typeof value === "object" && value !== null; }
function isArchived(value: DocumentData): boolean {
  return value.archived === true || value.archivedAt != null || value.deleted === true || value.deletedAt != null || value.status === "archived" || value.status === "deleted";
}
type HistoryEntry = { id?: unknown; role: "user" | "assistant"; content: string; createdAt?: string; kind?: unknown };

function isHistoryEntry(value: unknown): value is HistoryEntry {
  return isObject(value)
    && (value.role === "user" || value.role === "assistant")
    && typeof value.content === "string";
}
function historyKind(value: { role: "user" | "assistant"; kind?: unknown }): "instruction" | "work" | "conclusion" {
  if (value.role === "user") return "instruction";
  return value.kind === "work" ? "work" : "conclusion";
}
function historyKindLabel(kind: "instruction" | "work" | "conclusion"): string {
  return ({ instruction: "指示", work: "作業内容", conclusion: "結論" })[kind];
}
function sortBySyncOrder<T extends QueryDocumentSnapshot<DocumentData>>(items: T[]): T[] {
  return [...items].sort((a, b) => {
    const left = typeof a.data().syncOrder === "number" ? a.data().syncOrder : Number.MAX_SAFE_INTEGER;
    const right = typeof b.data().syncOrder === "number" ? b.data().syncOrder : Number.MAX_SAFE_INTEGER;
    return left - right || a.id.localeCompare(b.id);
  });
}
function div(className: string): HTMLDivElement { const value = document.createElement("div"); value.className = className; return value; }
function spinner(): HTMLSpanElement { const value = document.createElement("span"); value.className = "spinner"; value.setAttribute("aria-hidden", "true"); return value; }
function paragraph(content: string, className: string): HTMLParagraphElement { const value = document.createElement("p"); value.textContent = content; value.className = className; return value; }
function byId<T extends HTMLElement>(id: string): T { const value = document.getElementById(id); if (!value) throw new Error(`UI要素がありません: ${id}`); return value as T; }
function clearError(): void { elements.error.textContent = ""; }
function showError(error: unknown): void { elements.error.textContent = error instanceof Error ? error.message : String(error); }
function setHistoryLoading(loading: boolean): void {
  elements.historyLoading.hidden = !loading;
  elements.conversationBody.setAttribute("aria-busy", String(loading));
}
