type UsagePoint = { x: number; y: number };

export function cumulativeCostChart(hourly: unknown, total: number | undefined): { ceiling: number; line: UsagePoint[] } | undefined {
  if (total === undefined || !Number.isFinite(total) || total < 0 || !Array.isArray(hourly) || hourly.length < 2
    || !hourly.every((value) => typeof value === "number" && Number.isFinite(value) && value >= 0)) return undefined;
  const ceiling = total === 0 ? 1 : Math.ceil(total * 10_000) / 10_000;
  return { ceiling, line: hourly.map((value, index) => ({
    x: 100 * index / (hourly.length - 1), y: 100 - 100 * Math.min(1, value / ceiling),
  })) };
}

export function usageChart(window: Record<string, unknown>, observedAt: number) {
  const reset = Date.parse(typeof window.resetsAt === "string" ? window.resetsAt : "");
  const minutes = typeof window.windowMinutes === "number" ? window.windowMinutes : 0;
  const duration = minutes * 60_000;
  const start = reset - duration;
  if (!Number.isFinite(start) || !Number.isFinite(observedAt) || duration <= 0) return undefined;
  const clamp = (n: number) => Math.max(0, Math.min(100, n));
  const project = (at: number, remaining: number): UsagePoint => ({
    x: clamp((at - start) / duration * 100), y: 100 - clamp(remaining),
  });
  const used = typeof window.usedPercent === "number" ? window.usedPercent : 0;
  const remaining = typeof window.remainingPercent === "number" ? window.remainingPercent : 100 - used;
  if (!Number.isFinite(remaining)) return undefined;
  const current = project(observedAt, remaining);
  // SVG's Y axis grows downward; the baseline has y = x.
  const delta = (current.x - current.y) / 100;
  const pace = delta > 1e-9 ? "above" : delta < -1e-9 ? "below" : "even";
  const history = (Array.isArray(window.history) ? window.history : []).flatMap((sample: unknown) => {
    if (!sample || typeof sample !== "object" || !("observedAt" in sample) || !("remainingPercent" in sample)
      || typeof sample.observedAt !== "string" || typeof sample.remainingPercent !== "number"
      || !Number.isFinite(sample.remainingPercent)) return [];
    const at = Date.parse(sample.observedAt);
    return at >= start && at < reset ? [project(at, sample.remainingPercent)] : [];
  }).sort((a, b) => a.x - b.x);
  const historyLine = [project(start, 100), ...history];
  return { start, reset, current, pace, history, historyLine };
}
