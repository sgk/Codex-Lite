import { readFile } from "node:fs/promises";
import { providerForModel } from "../../shared/src/model-provider.js";
import type { AgentConfig } from "./config.js";
import type { CatalogHistoryItem, CatalogProject } from "./catalog-sync.js";

interface EndpointFile { host: string; port: number; pid: number }
export interface SseEvent { sequence: number; event: string; data: unknown; observedAt?: string }

export class LocalDaemon {
  constructor(private readonly config: AgentConfig) {}

  async connect(): Promise<void> {
    const deadline = Date.now() + 180_000;
    while (Date.now() < deadline) {
      const endpoint = await this.readHealthyEndpoint();
      if (endpoint) {
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    throw new Error("デスクトップアプリのdaemonへ接続できませんでした。");
  }

  async catalog(): Promise<{
    projects: CatalogProject[];
    revision: number;
    selectedProjectId?: string | null;
    selectedChatId?: string | null;
  }> {
    return await this.json("/remote/v1/catalog?includeHistory=false", { signal: AbortSignal.timeout(30_000) });
  }

  async chatHistory(projectId: string, chatId: string): Promise<CatalogHistoryItem[]> {
    const result = await this.json<{ history: CatalogHistoryItem[] }>(
      `/remote/v1/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/history`,
      { signal: AbortSignal.timeout(120_000) },
    );
    return Array.isArray(result.history) ? result.history : [];
  }

  async waitCatalogRevision(afterRevision: number): Promise<number> {
    const result = await this.json<{ revision: number }>(
      `/remote/v1/catalog-revision/wait?after=${encodeURIComponent(String(afterRevision))}`,
      { signal: AbortSignal.timeout(40_000) },
    );
    return Number.isInteger(result.revision) ? result.revision : afterRevision;
  }

  async runState(runId: string): Promise<Record<string, unknown>> {
    return await this.json(`/runs/${encodeURIComponent(runId)}`, { signal: AbortSignal.timeout(8000) });
  }

  async execute(taskId: string, operation: string, payload: unknown): Promise<Record<string, unknown>> {
    return await this.json(`/remote/v1/tasks/${encodeURIComponent(taskId)}/execute`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ operation, payload }),
    });
  }

  async runtime(projectId: string, chatId?: string): Promise<Record<string, unknown>> {
    const settingsPath = chatId
      ? `/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/settings`
      : "/settings";
    const [settings, models] = await Promise.all([
      this.json<Record<string, unknown>>(settingsPath),
      this.json<Record<string, unknown>>("/models"),
    ]);
    const provider = providerForModel(typeof settings.model === "string" ? settings.model : "");
    const openCodeUsageTask = !chatId && provider === "opencode"
      ? this.json<Record<string, unknown>>(
        `/projects/${encodeURIComponent(projectId)}/usage/opencode`, { signal: AbortSignal.timeout(10_000) },
      ).catch(() => null) // Older daemons and local integration failures don't hide the other usage cards.
      : Promise.resolve(null);
    try {
      const usage = await this.json<Record<string, unknown>>(`/usage/capacity?provider=${encodeURIComponent(provider)}`, { signal: AbortSignal.timeout(15_000) });
      return { settings, models, usage, openCodeUsage: await openCodeUsageTask };
    } catch (error) {
      return { settings, models, openCodeUsage: await openCodeUsageTask, usage: null, usageError: error instanceof Error ? error.message : String(error) };
    }
  }

  async updateRuntime(
    projectId: string,
    chatId: string | undefined,
    model: string,
    reasoningEffort: string,
    permissionProfile: string,
    approvalPolicy: string,
    approvalsReviewer: string,
  ): Promise<Record<string, unknown>> {
    const settingsPath = chatId
      ? `/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/settings`
      : "/settings";
    return await this.json(settingsPath, {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ model, reasoningEffort, permissionProfile, approvalPolicy, approvalsReviewer }),
    });
  }

  async *events(runId: string, afterSequence?: number): AsyncGenerator<SseEvent> {
    const response = await this.request(runEventsPath(runId, afterSequence));
    if (!response.ok || !response.body) throw new Error(`イベント接続に失敗しました（HTTP ${response.status}）。`);
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      buffer += value || "";
      let boundary = buffer.indexOf("\n\n");
      while (boundary >= 0) {
        const block = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const parsed = parseSseBlock(block);
        if (parsed) yield parsed;
        boundary = buffer.indexOf("\n\n");
      }
      if (done) break;
    }
  }

  private async readHealthyEndpoint(): Promise<string | undefined> {
    try {
      const baseUrl = await this.readEndpoint();
      const response = await fetch(`${baseUrl}/health`, { signal: AbortSignal.timeout(1000) });
      return response.ok ? baseUrl : undefined;
    } catch {
      return undefined;
    }
  }

  private async readEndpoint(): Promise<string> {
    let endpoint: EndpointFile;
    try {
      endpoint = JSON.parse(await readFile(this.config.endpointFile, "utf8")) as EndpointFile;
    } catch {
      throw new Error("daemon接続先ファイルを読み取れません。");
    }
    if (!endpoint || endpoint.host !== "127.0.0.1" || !Number.isInteger(endpoint.port)
        || endpoint.port < 1 || endpoint.port > 65535) {
      throw new Error("daemon接続先ファイルのhostまたはportが不正です。");
    }
    return `http://127.0.0.1:${endpoint.port}`;
  }

  private async request(path: string, init?: RequestInit): Promise<Response> {
    // The endpoint file is authoritative for every request, including SSE.
    // Never replay a failed POST/PATCH: it may already have been accepted.
    const baseUrl = await this.readEndpoint();
    try {
      return await fetch(`${baseUrl}${path}`, init);
    } catch (error) {
      const cause = error instanceof Error ? error.cause as { code?: unknown } | undefined : undefined;
      const code = typeof cause?.code === "string" && /^[A-Z0-9_]+$/.test(cause.code) ? cause.code : "FETCH_FAILED";
      throw new Error(`daemon接続失敗 (${baseUrl}, ${code})`, { cause: error });
    }
  }

  private async json<T>(path: string, init?: RequestInit): Promise<T> {
    const response = await this.request(path, init);
    const text = await response.text();
    if (!response.ok) throw new Error(`daemon HTTP ${response.status}: ${text.slice(0, 1000)}`);
    return JSON.parse(text) as T;
  }
}

export function runEventsPath(runId: string, afterSequence?: number): string {
  const base = `/remote/v1/runs/${encodeURIComponent(runId)}/events`;
  return Number.isInteger(afterSequence) && Number(afterSequence) >= 0
    ? `${base}?after=${encodeURIComponent(String(afterSequence))}`
    : base;
}

export function parseSseBlock(block: string): SseEvent | undefined {
  let sequence = 0;
  let event = "message";
  let data = "";
  for (const line of block.split("\n")) {
    if (line.startsWith("id: ")) sequence = Number(line.slice(4)) || 0;
    else if (line.startsWith("event: ")) event = line.slice(7);
    else if (line.startsWith("data: ")) data += line.slice(6);
  }
  if (!data) return undefined;
  const payload: unknown = JSON.parse(data);
  if (!payload || typeof payload !== "object" || !("occurredAt" in payload)
      || typeof payload.occurredAt !== "string" || !Number.isFinite(Date.parse(payload.occurredAt))) {
    throw new Error(`Run event ${sequence} has no valid daemon timestamp`);
  }
  return { sequence, event, data: payload, observedAt: payload.occurredAt };
}
