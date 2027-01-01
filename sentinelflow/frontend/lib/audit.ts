import type { AuditRecord } from "./types.ts";

/**
 * Formats actor identity from backend `actor_role` and `actor_id` fields,
 * falling back cleanly if legacy `actor` is provided.
 */
export const formatAuditActor = (record: AuditRecord): string => {
  const actorId = typeof record.actor_id === "string" ? record.actor_id.trim() : "";
  const actorRole = typeof record.actor_role === "string" ? record.actor_role.trim() : "";

  if (actorRole && actorId) {
    return `${actorRole} (${actorId})`;
  }
  if (actorId) {
    return actorId;
  }
  if (actorRole) {
    return actorRole;
  }
  if (typeof record.actor === "string" && record.actor.trim()) {
    return record.actor.trim();
  }
  return "system";
};

/**
 * Determines whether PII redaction was applied from `payload.redaction_applied`
 * with backwards-compatible fallback to top-level `is_redacted`.
 */
export const isAuditRecordRedacted = (record: AuditRecord): boolean => {
  const payloadFlag = record.payload?.redaction_applied;
  if (typeof payloadFlag === "boolean") {
    return payloadFlag;
  }
  return Boolean(record.is_redacted);
};

export type AuditLlmTelemetry = {
  hasTelemetry: boolean;
  executionMode: "heuristic_fallback" | "live_llm" | "unknown";
  modelLabel: string;
  latencyMs: number | null;
  inputTokens: number;
  outputTokens: number;
  reasoningText: string | null;
  promptText: string | null;
  outputText: string | null;
  fallbackReason: string | null;
  providerError: string | null;
};

const toNonEmptyString = (val: unknown): string | null => {
  if (typeof val === "string" && val.length > 0) {
    return val;
  }
  return null;
};

/**
 * Extracts redacted prompt, output, reasoning, and execution metadata from `AuditRecord.payload`,
 * supporting backend `*_redacted` keys alongside legacy `*_text` keys.
 */
export const extractAuditLlmTelemetry = (record: AuditRecord): AuditLlmTelemetry => {
  const payload = record.payload ?? {};
  const promptText =
    toNonEmptyString(payload.prompt_redacted) ?? toNonEmptyString(payload.prompt_text);
  const outputText =
    toNonEmptyString(payload.output_redacted) ?? toNonEmptyString(payload.output_text);
  const reasoningText =
    toNonEmptyString(payload.reasoning_redacted) ??
    toNonEmptyString(payload.thought_process) ??
    toNonEmptyString(payload.reasoning_text);
  const rawModel = toNonEmptyString(payload.model_used);
  const fallbackReason = toNonEmptyString(payload.fallback_reason);
  const providerError = toNonEmptyString(payload.provider_error);

  const hasTelemetry = Boolean(
    promptText || outputText || reasoningText || rawModel || fallbackReason || providerError
  );

  const usedHeuristic =
    payload.used_heuristic === true || payload.execution_mode === "heuristic_fallback";
  let executionMode: AuditLlmTelemetry["executionMode"] = "unknown";
  if (usedHeuristic) {
    executionMode = "heuristic_fallback";
  } else if (payload.execution_mode === "live_llm" || payload.used_heuristic === false) {
    executionMode = "live_llm";
  }

  let modelLabel = rawModel ?? "Local Heuristic";
  if (usedHeuristic) {
    modelLabel =
      rawModel && rawModel !== "heuristic" && rawModel !== "deterministic-heuristic"
        ? `Deterministic Heuristic (${rawModel})`
        : "Deterministic Heuristic";
  }

  return {
    hasTelemetry,
    executionMode,
    modelLabel,
    latencyMs: typeof payload.latency_ms === "number" ? payload.latency_ms : null,
    inputTokens: typeof payload.input_tokens === "number" ? payload.input_tokens : 0,
    outputTokens: typeof payload.output_tokens === "number" ? payload.output_tokens : 0,
    reasoningText,
    promptText,
    outputText,
    fallbackReason,
    providerError,
  };
};
