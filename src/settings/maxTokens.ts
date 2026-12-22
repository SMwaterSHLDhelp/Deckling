/** Read-only Settings label for the automatic provider output limit. */
export function maxTokensLabel(model: string, limits: Record<string, number>): string {
  const chosen = model.trim();
  const detected = chosen ? limits[chosen] : undefined;
  if (typeof detected === "number" && detected > 0) {
    return `Max tokens: Auto (${detected} from provider)`;
  }
  return "Max tokens: Auto (from provider)";
}
