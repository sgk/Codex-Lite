import type { SseEvent } from "./daemon.js";

export function shouldRelayAcceptedRun(operation: string, runId: string, previousRunId: string): boolean {
  return Boolean(runId && (operation === "send_message" || operation === "create_chat"
    || (operation === "steer_run" && runId !== previousRunId)));
}

export class RunApprovalProjection {
  private readonly pending = new Map<string, { requestId: string; reason: string; command: string; availableDecisions?: string[]; savePatterns?: string[] }>();
  private sequence: number;

  constructor(snapshot: Record<string, unknown>) {
    this.sequence = typeof snapshot.eventSequence === "number" ? snapshot.eventSequence : 0;
    if (snapshot.status === "running" && Array.isArray(snapshot.pendingApprovals)) {
      for (const entry of snapshot.pendingApprovals) this.add(entry);
    }
  }

  get current() { return this.pending.values().next().value; }
  get size(): number { return this.pending.size; }

  apply(event: SseEvent): boolean {
    if (event.sequence <= this.sequence || !isObject(event.data)) return false;
    if (event.event === "approval") {
      this.sequence = event.sequence;
      return this.add(event.data);
    }
    if (event.event === "progress" && ["approval/resolved", "serverRequest/resolved"].includes(stringField(event.data, "method"))) {
      this.sequence = event.sequence;
      return this.pending.delete(stringField(event.data, "requestId"));
    }
    return false;
  }

  private add(value: unknown): boolean {
    if (!isObject(value)) return false;
    const requestId = stringField(value, "requestId");
    if (!requestId || this.pending.has(requestId)) return false;
    const choices = value.availableDecisions;
    const savePatterns = Array.isArray(value.savePatterns) ? value.savePatterns.filter((rule): rule is string => typeof rule === "string" && rule.length > 0) : [];
    this.pending.set(requestId, {
      requestId, reason: stringField(value, "reason"), command: stringField(value, "command"),
      ...(Array.isArray(choices) && choices.length ? { availableDecisions: choices.filter((choice): choice is string => choice === "accept" || choice === "decline" || (choice === "acceptAlways" && savePatterns.length > 0)) } : {}),
      ...(savePatterns.length > 0 ? { savePatterns } : {}),
    });
    return true;
  }
}

export function isCountableProgressEvent(event: SseEvent): boolean {
  if (event.event !== "progress" || !isObject(event.data)) return false;
  const method = stringField(event.data, "method");
  if (isDelta(method) || method.startsWith("item/reasoning/") || method.startsWith("item/agentMessage/")) return false;
  const parsedDetails = objectJson(stringField(event.data, "details"));
  const item = parsedDetails && isObject(parsedDetails.item) ? parsedDetails.item : undefined;
  const itemType = item ? stringField(item, "type") : "";
  if (["agentMessage", "userMessage", "reasoning", "contextCompaction"].includes(itemType)) return false;
  return method === "item/completed" || method.endsWith("/completed") || method.endsWith("_end");
}

function objectJson(value: string): Record<string, unknown> | undefined {
  if (!value) return undefined;
  try {
    const parsed = JSON.parse(value) as unknown;
    return isObject(parsed) ? parsed : undefined;
  } catch {
    return undefined;
  }
}

function isDelta(method: string): boolean {
  return method.toLowerCase().includes("delta");
}

function stringField(value: Record<string, unknown>, field: string): string {
  return typeof value[field] === "string" ? value[field] : "";
}

function isObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}
