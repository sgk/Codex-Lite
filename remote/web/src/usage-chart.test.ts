import assert from "node:assert/strict";
import test from "node:test";
import { cumulativeCostChart, usageChart } from "./usage-chart.js";

const start = "2026-11-19T10:00:00Z";
const end = "2026-11-19T15:00:00Z";
const observed = Date.parse("2026-11-19T12:30:00Z");
const window = { windowMinutes: 300, resetsAt: end };

test("APIの累積費用を等間隔で描き、不明と0ドルを区別する", () => {
  assert.deepEqual(cumulativeCostChart([0, 1, 1, 2, 2, 4], 4), {
    ceiling: 4,
    line: [{ x: 0, y: 100 }, { x: 20, y: 75 }, { x: 40, y: 75 }, { x: 60, y: 50 }, { x: 80, y: 50 }, { x: 100, y: 0 }],
  });
  assert.equal(cumulativeCostChart([], undefined), undefined);
  assert.deepEqual(cumulativeCostChart([0, 0], 0)?.line.at(-1), { x: 100, y: 100 });
  assert.equal(cumulativeCostChart([0, 0.00001], 0.00001)?.ceiling, 0.0001);
});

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
