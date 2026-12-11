import assert from "node:assert/strict";
import test from "node:test";
import { isUnselectedModel, modelSelection } from "./model-provider.js";

test("サブスクの新規・旧未選択・切り替え直後には既定を選ぶ", () => {
  for (const current of ["", "openai:select", "opencode:gpt-example"]) {
    const result = modelSelection("openai", current, ["gpt-example", "openai:select"]);
    assert.deepEqual(result, { selected: "", choices: ["", "gpt-example"] });
    assert.equal(isUnselectedModel(result.selected), false);
  }
  assert.equal(modelSelection("openai", "gpt-saved", ["gpt-example"]).selected, "gpt-saved");
});

test("サブスク以外では同名か一覧の先頭を選び、候補なしで他プロバイダに切り替えない", () => {
  const catalog = ["gpt-example", "opencode:gpt-first", "opencode:gpt-example", "openai-api:gpt-first", "deepseek-chat"];
  assert.equal(modelSelection("opencode", "gpt-example", catalog).selected, "opencode:gpt-example");
  assert.equal(modelSelection("opencode", "opencode:", catalog).selected, "opencode:gpt-first");
  assert.equal(modelSelection("openai-api", "", catalog).selected, "openai-api:gpt-first");
  assert.equal(modelSelection("deepseek", "deepseek-", catalog).selected, "deepseek-chat");
  const unavailable = modelSelection("opencode", "", ["gpt-example"]);
  assert.deepEqual(unavailable, { selected: "opencode:", choices: ["opencode:"] });
  assert.equal(isUnselectedModel(unavailable.selected), true);
});
