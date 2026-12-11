export function providerForModel(model: string): string {
  const value = model.trim();
  if (value.startsWith("opencode:")) return "opencode";
  if (value.startsWith("openai-api:")) return "openai-api";
  return value.toLowerCase().startsWith("deepseek-") ? "deepseek" : "openai";
}

function unavailableModel(provider: string): string {
  return provider === "opencode" ? "opencode:" : provider === "openai-api" ? "openai-api:" : "deepseek-";
}

export function isUnselectedModel(model: string): boolean {
  return ["openai:select", "opencode:", "openai-api:", "deepseek-"].includes(model);
}

export function modelName(model: string): string {
  return model.replace(/^(openai-api|opencode):/, "");
}

export function modelSelection(provider: string, current: string, catalog: readonly string[]): { selected: string; choices: string[] } {
  const choices = [...new Set(provider === "openai" ? ["", ...catalog] : catalog)]
    .filter((model) => providerForModel(model) === provider && !isUnselectedModel(model));
  const name = modelName(current);
  const selected = providerForModel(current) === provider && !isUnselectedModel(current) ? current
    : provider === "openai" ? ""
    : choices.find((model) => name !== "" && modelName(model) === name) ?? choices[0] ?? unavailableModel(provider);
  if (!choices.includes(selected)) choices.push(selected);
  return { selected, choices };
}
