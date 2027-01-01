"use client";

import React, { useEffect, useId, useRef } from "react";
import { extractAuditLlmTelemetry, formatAuditActor, isAuditRecordRedacted } from "@/lib/audit";
import type { AuditRecord } from "@/lib/types";

type Props = {
  record: AuditRecord | null;
  onClose: () => void;
};

export const AuditDetailDrawer = ({ record, onClose }: Props) => {
  const titleId = useId();
  const descId = useId();
  const drawerRef = useRef<HTMLDivElement>(null);

  // Close on Escape key & trap Tab focus within drawer, restoring focus on close
  useEffect(() => {
    if (!record) {
      return;
    }
    const previousActiveElement = document.activeElement as HTMLElement | null;
    if (drawerRef.current) {
      drawerRef.current.focus();
    }

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onClose();
        return;
      }
      if (e.key === "Tab" && drawerRef.current) {
        const focusable = Array.from(
          drawerRef.current.querySelectorAll<HTMLElement>(
            'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
          )
        );
        if (focusable.length === 0) {
          e.preventDefault();
          return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (e.shiftKey) {
          if (document.activeElement === first || document.activeElement === drawerRef.current) {
            e.preventDefault();
            last.focus();
          }
        } else if (document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      if (previousActiveElement && typeof previousActiveElement.focus === "function") {
        previousActiveElement.focus();
      }
    };
  }, [record, onClose]);

  if (!record) {
    return null;
  }

  const { payload } = record;
  const actorDisplay = formatAuditActor(record);
  const isProtected = isAuditRecordRedacted(record);
  const llmTelemetry = extractAuditLlmTelemetry(record);

  let latencyDisplay = "N/A";
  if (llmTelemetry.executionMode === "heuristic_fallback") {
    latencyDisplay = "N/A (Heuristic)";
  } else if (llmTelemetry.latencyMs !== null) {
    latencyDisplay = `${llmTelemetry.latencyMs.toFixed(1)} ms`;
  }

  const tokensDisplay =
    llmTelemetry.executionMode === "heuristic_fallback"
      ? "N/A (Heuristic)"
      : `In: ${llmTelemetry.inputTokens} / Out: ${llmTelemetry.outputTokens}`;

  const handleBackdropClick = (e: React.MouseEvent<HTMLDivElement>) => {
    if (e.target === e.currentTarget) {
      onClose();
    }
  };

  return (
    <div
      onClick={handleBackdropClick}
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(0,0,0,0.7)",
        backdropFilter: "blur(4px)",
        display: "flex",
        justifyContent: "flex-end",
        zIndex: 999,
      }}
    >
      <div
        ref={drawerRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={descId}
        tabIndex={-1}
        style={{
          width: "min(680px, 90vw)",
          height: "100%",
          background: "var(--panel, #ffffff)",
          color: "var(--foreground)",
          borderLeft: "1px solid var(--panel-border)",
          padding: 32,
          overflowY: "auto",
          display: "flex",
          flexDirection: "column",
          gap: 20,
          outline: "none",
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <div>
            <span
              style={{
                fontSize: 11,
                textTransform: "uppercase",
                letterSpacing: "0.08em",
                color: "var(--muted)",
              }}
            >
              Record #{record.sequence_no}
            </span>
            <h2 id={titleId} style={{ margin: "4px 0 0 0" }}>
              {record.event_name}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close audit record drawer"
            style={{
              minWidth: 44,
              minHeight: 44,
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              background: "transparent",
              border: 0,
              fontSize: 20,
              color: "var(--muted)",
              cursor: "pointer",
            }}
          >
            ✕
          </button>
        </div>

        {/* Cryptographic Row Details */}
        <div
          id={descId}
          style={{
            padding: 14,
            borderRadius: 8,
            background: "var(--card-subtle-bg, rgba(15,23,42,0.03))",
            border: "1px solid var(--panel-border)",
            fontSize: 12,
          }}
        >
          <p style={{ margin: "0 0 4px 0" }}>
            <strong style={{ color: "var(--muted)" }}>Actor: </strong> {actorDisplay}
          </p>
          <p style={{ margin: "0 0 4px 0" }}>
            <strong style={{ color: "var(--muted)" }}>PII Scrubbed: </strong>
            <span
              style={{
                fontSize: 11,
                fontWeight: 600,
                padding: "1px 6px",
                borderRadius: 4,
                background: isProtected
                  ? "var(--badge-allow-bg, #dcfce7)"
                  : "var(--card-subtle-bg, rgba(0,0,0,0.04))",
                color: isProtected ? "var(--badge-allow-color, #14532d)" : "var(--muted)",
                border: isProtected
                  ? "1px solid var(--badge-allow-border, #15803d)"
                  : "1px solid var(--panel-border)",
              }}
            >
              {isProtected ? "✓ Protected" : "Safe"}
            </span>
          </p>
          <p style={{ margin: "0 0 4px 0" }}>
            <strong style={{ color: "var(--muted)" }}>Timestamp: </strong> {record.created_at}
          </p>
          <p style={{ margin: "0 0 4px 0", wordBreak: "break-all" }}>
            <strong style={{ color: "var(--muted)" }}>Row SHA-256: </strong>
            <code style={{ color: "var(--accent)" }}>{record.row_hash}</code>
          </p>
          <p style={{ margin: 0, wordBreak: "break-all" }}>
            <strong style={{ color: "var(--muted)" }}>Prev Hash: </strong>
            <code style={{ color: "var(--muted)" }}>{record.prev_hash ?? "Genesis (None)"}</code>
          </p>
          {payload.trace_id ? (
            <div
              style={{
                marginTop: 10,
                paddingTop: 10,
                borderTop: "1px solid var(--panel-border)",
              }}
            >
              <p style={{ margin: "0 0 4px 0", wordBreak: "break-all" }}>
                <strong style={{ color: "var(--muted)" }}>OTel Trace ID: </strong>
                <code
                  style={{
                    color: "var(--accent, #1e3a8a)",
                    background: "var(--accent-soft, #dbeafe)",
                    padding: "2px 6px",
                    borderRadius: 4,
                    fontWeight: 600,
                  }}
                >
                  {String(payload.trace_id)}
                </code>
              </p>
              {payload.span_id ? (
                <p style={{ margin: 0, wordBreak: "break-all" }}>
                  <strong style={{ color: "var(--muted)" }}>Span ID: </strong>
                  <code
                    style={{
                      color: "var(--muted)",
                      background: "var(--card-subtle-bg, rgba(15,23,42,0.05))",
                      padding: "2px 6px",
                      borderRadius: 4,
                    }}
                  >
                    {String(payload.span_id)}
                  </code>
                </p>
              ) : null}
            </div>
          ) : null}
        </div>

        {/* LLM Telemetry (If present) */}
        {llmTelemetry.hasTelemetry ? (
          <div style={{ display: "grid", gap: 16 }}>
            <h3 style={{ margin: 0, fontSize: 15, color: "var(--accent)" }}>
              AI Model Telemetry &amp; Reasoning
            </h3>

            <div
              style={{
                display: "grid",
                gridTemplateColumns: "repeat(3, 1fr)",
                gap: 10,
                fontSize: 12,
              }}
            >
              <div
                style={{
                  padding: 10,
                  borderRadius: 8,
                  background: "var(--card-subtle-bg, rgba(15,23,42,0.04))",
                  border: "1px solid var(--panel-border)",
                }}
              >
                <span style={{ color: "var(--muted)", display: "block" }}>Model Used</span>
                <strong>{llmTelemetry.modelLabel}</strong>
              </div>
              <div
                style={{
                  padding: 10,
                  borderRadius: 8,
                  background: "var(--card-subtle-bg, rgba(15,23,42,0.04))",
                  border: "1px solid var(--panel-border)",
                }}
              >
                <span style={{ color: "var(--muted)", display: "block" }}>Latency</span>
                <strong>{latencyDisplay}</strong>
              </div>
              <div
                style={{
                  padding: 10,
                  borderRadius: 8,
                  background: "var(--card-subtle-bg, rgba(15,23,42,0.04))",
                  border: "1px solid var(--panel-border)",
                }}
              >
                <span style={{ color: "var(--muted)", display: "block" }}>Tokens</span>
                <strong>{tokensDisplay}</strong>
              </div>
            </div>

            {llmTelemetry.fallbackReason || llmTelemetry.providerError ? (
              <div
                style={{
                  padding: 12,
                  borderRadius: 8,
                  background: "var(--badge-flag-bg, #fef3c7)",
                  border: "1px solid var(--badge-flag-border, #b45309)",
                  color: "var(--badge-flag-color, #78350f)",
                  fontSize: 12,
                  lineHeight: 1.5,
                }}
              >
                {llmTelemetry.fallbackReason ? (
                  <div>
                    <strong>Fallback Reason: </strong>
                    <code>{llmTelemetry.fallbackReason}</code>
                  </div>
                ) : null}
                {llmTelemetry.providerError ? (
                  <div style={{ marginTop: llmTelemetry.fallbackReason ? 4 : 0 }}>
                    <strong>Provider Attempt Error: </strong>
                    <span>{llmTelemetry.providerError}</span>
                  </div>
                ) : null}
              </div>
            ) : null}

            {llmTelemetry.reasoningText ? (
              <div>
                <span
                  style={{
                    fontSize: 12,
                    fontWeight: 600,
                    color: "var(--accent)",
                    display: "block",
                    marginBottom: 4,
                  }}
                >
                  Reasoning (Sanitized)
                </span>
                <div
                  style={{
                    padding: 14,
                    borderRadius: 8,
                    background: "var(--accent-soft, rgba(30,58,138,0.12))",
                    border: "1px solid var(--panel-border)",
                    color: "var(--foreground)",
                    fontSize: 13,
                    lineHeight: 1.6,
                    whiteSpace: "pre-wrap",
                    wordBreak: "break-word",
                  }}
                >
                  {llmTelemetry.reasoningText}
                </div>
              </div>
            ) : null}

            <div>
              <span
                style={{
                  fontSize: 12,
                  fontWeight: 600,
                  color: "var(--muted)",
                  display: "block",
                  marginBottom: 4,
                }}
              >
                Sanitized Prompt Input
              </span>
              <pre
                style={{
                  padding: 12,
                  borderRadius: 8,
                  background: "var(--card-subtle-bg, rgba(15,23,42,0.05))",
                  border: "1px solid var(--panel-border)",
                  color: "var(--foreground)",
                  fontSize: 12,
                  overflowX: "auto",
                  maxHeight: 180,
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                }}
              >
                {llmTelemetry.promptText ?? "Not captured in record payload"}
              </pre>
            </div>

            <div>
              <span
                style={{
                  fontSize: 12,
                  fontWeight: 600,
                  color: "var(--muted)",
                  display: "block",
                  marginBottom: 4,
                }}
              >
                Model Output
              </span>
              <pre
                style={{
                  padding: 12,
                  borderRadius: 8,
                  background: "var(--card-subtle-bg, rgba(15,23,42,0.05))",
                  border: "1px solid var(--panel-border)",
                  color: "var(--foreground)",
                  fontSize: 12,
                  overflowX: "auto",
                  maxHeight: 180,
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                }}
              >
                {llmTelemetry.outputText ?? "Not captured in record payload"}
              </pre>
            </div>
          </div>
        ) : (
          <div>
            <h3 style={{ margin: "0 0 8px 0", fontSize: 14, color: "var(--muted)" }}>
              Event Payload
            </h3>
            <pre
              style={{
                padding: 14,
                borderRadius: 8,
                background: "var(--card-subtle-bg, rgba(15,23,42,0.05))",
                border: "1px solid var(--panel-border)",
                color: "var(--foreground)",
                fontSize: 12,
                overflowX: "auto",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
              }}
            >
              {JSON.stringify(payload, null, 2)}
            </pre>
          </div>
        )}
      </div>
    </div>
  );
};
