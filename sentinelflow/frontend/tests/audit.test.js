import assert from "node:assert/strict";
import test from "node:test";

import { extractAuditLlmTelemetry, formatAuditActor, isAuditRecordRedacted } from "../lib/audit.ts";

test("formatAuditActor renders actor_role and actor_id cleanly with legacy fallback", () => {
  assert.equal(
    formatAuditActor({
      id: "1",
      event_name: "investigation.started",
      payload: {},
      actor_id: "usr_inv_01",
      actor_role: "investigator",
      sequence_no: 1,
      created_at: "2026-11-19T00:00:00Z",
    }),
    "investigator (usr_inv_01)"
  );

  assert.equal(
    formatAuditActor({
      id: "2",
      event_name: "investigation.started",
      payload: {},
      actor_id: "system",
      actor_role: "",
      sequence_no: 2,
      created_at: "2026-11-19T00:00:00Z",
    }),
    "system"
  );

  assert.equal(
    formatAuditActor({
      id: "3",
      event_name: "investigation.started",
      payload: {},
      actor_id: "",
      actor_role: "",
      actor: "legacy-actor",
      sequence_no: 3,
      created_at: "2026-11-19T00:00:00Z",
    }),
    "legacy-actor"
  );
});

test("isAuditRecordRedacted derives status from payload.redaction_applied first", () => {
  assert.equal(
    isAuditRecordRedacted({
      id: "1",
      event_name: "investigation.llm_iteration",
      payload: { redaction_applied: true },
      actor_id: "system",
      actor_role: "agent",
      sequence_no: 1,
      created_at: "2026-11-19T00:00:00Z",
    }),
    true
  );

  assert.equal(
    isAuditRecordRedacted({
      id: "2",
      event_name: "investigation.llm_iteration",
      payload: { redaction_applied: false },
      actor_id: "system",
      actor_role: "agent",
      sequence_no: 2,
      created_at: "2026-11-19T00:00:00Z",
      is_redacted: true,
    }),
    false
  );
});

test("extractAuditLlmTelemetry maps *_redacted fields and heuristic execution mode", () => {
  const telemetry = extractAuditLlmTelemetry({
    id: "4",
    event_name: "investigation.llm_iteration",
    payload: {
      model_used: "heuristic",
      used_heuristic: true,
      execution_mode: "heuristic_fallback",
      latency_ms: 0.0,
      input_tokens: 0,
      output_tokens: 0,
      prompt_redacted: "<untrusted_dispute_context>[REDACTED_EMAIL]</untrusted_dispute_context>",
      output_redacted: '{"summary":"evaluated"}',
      reasoning_redacted: "Assessed 4 evidence records.",
    },
    actor_id: "system",
    actor_role: "agent",
    sequence_no: 4,
    created_at: "2026-11-19T00:00:00Z",
  });

  assert.equal(telemetry.hasTelemetry, true);
  assert.equal(telemetry.executionMode, "heuristic_fallback");
  assert.equal(telemetry.modelLabel, "Deterministic Heuristic");
  assert.equal(
    telemetry.promptText,
    "<untrusted_dispute_context>[REDACTED_EMAIL]</untrusted_dispute_context>"
  );
  assert.equal(telemetry.outputText, '{"summary":"evaluated"}');
  assert.equal(telemetry.reasoningText, "Assessed 4 evidence records.");
  assert.equal(telemetry.fallbackReason, null);
  assert.equal(telemetry.providerError, null);
});

test("extractAuditLlmTelemetry preserves provider timeout fallback metadata", () => {
  const telemetry = extractAuditLlmTelemetry({
    id: "5",
    event_name: "investigation.synthesis",
    payload: {
      model_used: "heuristic",
      used_heuristic: true,
      execution_mode: "heuristic_fallback",
      fallback_reason: "provider_timeout",
      provider_error: "Request timed out using [REDACTED_API_KEY]",
      latency_ms: 0.0,
      input_tokens: 0,
      output_tokens: 0,
    },
    actor_id: "system",
    actor_role: "agent",
    sequence_no: 5,
    created_at: "2026-11-19T00:00:00Z",
  });

  assert.equal(telemetry.hasTelemetry, true);
  assert.equal(telemetry.executionMode, "heuristic_fallback");
  assert.equal(telemetry.modelLabel, "Deterministic Heuristic");
  assert.equal(telemetry.fallbackReason, "provider_timeout");
  assert.equal(telemetry.providerError, "Request timed out using [REDACTED_API_KEY]");
});
