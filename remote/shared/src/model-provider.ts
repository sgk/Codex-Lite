export function providerForModel(model: string): string {
  const value = model.trim();
  if (value.startsWith("opencode:")) return "opencode";
  if (value.startsWith("openai-api:")) return "openai-api";
  return value.toLowerCase().startsWith("deepseek-") ? "deepseek" : "openai";
}
