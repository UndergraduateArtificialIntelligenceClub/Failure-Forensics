/**
 * Turns an API error body into one readable sentence.
 *
 * Most errors use the shared `Error` schema, `{ detail: string }`. FastAPI
 * validation errors (422) send `detail` as a list of `{ loc, msg, type }`
 * objects instead, and a proxy or crash can send anything at all. This never
 * throws, whatever the shape.
 */
export function errorMessage(body: unknown, status: number): string {
  const fallback = `Request failed (${status})`;
  if (!body || typeof body !== "object" || !("detail" in body)) {
    return fallback;
  }
  const { detail } = body as { detail: unknown };

  if (typeof detail === "string") {
    return detail.trim() || fallback;
  }

  if (Array.isArray(detail)) {
    const messages = detail
      .map(validationMessage)
      .filter((message): message is string => Boolean(message));
    if (messages.length === 0) return fallback;
    return `Invalid request: ${messages.join("; ")}`;
  }

  return fallback;
}

function validationMessage(item: unknown): string | undefined {
  if (typeof item === "string") return item;
  if (!item || typeof item !== "object") return undefined;
  const { msg, loc } = item as { msg?: unknown; loc?: unknown };
  if (typeof msg !== "string" || !msg) return undefined;
  // FastAPI puts "query", "body" or "path" first; the field name is last.
  const field = Array.isArray(loc) ? loc.at(-1) : undefined;
  return typeof field === "string" || typeof field === "number"
    ? `${field}: ${msg}`
    : msg;
}
