import assert from "node:assert/strict";
import test from "node:test";
import { usageChart } from "./usage-chart.js";

const start = "2026-11-19T10:00:00Z";
const end = "2026-11-19T15:00:00Z";
const observed = Date.parse("2026-11-19T12:30:00Z");
const window = { windowMinutes: 300, resetsAt: end };

test("current usage compares against the same diagonal as the graph", () => {
  assert.equal(usageChart({ ...window, remainingPercent: 51 }, observed)?.pace, "above");
  assert.equal(usageChart({ ...window, remainingPercent: 49 }, observed)?.pace, "below");
  assert.equal(usageChart({ ...window, remainingPercent: 50 }, observed)?.pace, "even");
});

test("plots observations by their recorded time and rejects other cycles", () => {
  const chart = usageChart({ ...window, history: [
    { observedAt: "2026-11-19T09:00:00Z", remainingPercent: 4 },
    { observedAt: "2026-11-19T12:00:00Z", remainingPercent: 55 },
    { observedAt: start, remainingPercent: 90 },
    { observedAt: end, remainingPercent: 20 },
  ] }, observed);
  assert.deepEqual(chart?.history, [{ x: 0, y: 10 }, { x: 40, y: 45 }]);
  assert.deepEqual(chart?.historyLine, [{ x: 0, y: 0 }, { x: 0, y: 10 }, { x: 40, y: 45 }]);
  assert.deepEqual(chart?.current, { x: 50, y: 0 });
  assert.equal(usageChart({}, observed), undefined);
});

test("connects the cycle start at 100% to the first sample, without adding the live marker", () => {
  const chart = usageChart({ ...window, remainingPercent: 45, history: [
    { observedAt: "2026-11-19T12:00:00Z", remainingPercent: 55 },
  ] }, observed);
  assert.deepEqual(chart?.historyLine, [{ x: 0, y: 0 }, { x: 40, y: 45 }]);
  assert.deepEqual(usageChart(window, observed)?.historyLine, [{ x: 0, y: 0 }]);
});
