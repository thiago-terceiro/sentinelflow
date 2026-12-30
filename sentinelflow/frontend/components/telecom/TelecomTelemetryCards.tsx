"use client";

import React, { memo } from "react";
import type { DriftReport, MetricsSummary } from "./types";

type Props = {
  metrics: MetricsSummary;
  drift: DriftReport | null;
};

const getDriftBadgeStyle = (status: string | undefined): { color: string; bg: string } => {
  if (status === "CRITICAL_DRIFT") {
    return { color: "var(--badge-block-color, #7f1d1d)", bg: "var(--badge-block-bg, #fee2e2)" };
  }
  if (status === "MODERATE_DRIFT") {
    return { color: "var(--badge-flag-color, #78350f)", bg: "var(--badge-flag-bg, #fef3c7)" };
  }
  return { color: "var(--badge-allow-color, #14532d)", bg: "var(--badge-allow-bg, #dcfce7)" };
};

export const TelecomTelemetryCards = memo(({ metrics, drift }: Props) => {
  const driftStyle = getDriftBadgeStyle(drift?.status);
  const p95Color =
    metrics.latency.p95_ms < 15
      ? "var(--telecom-good, #14532d)"
      : "var(--telecom-warning, #78350f)";
  const p99Color =
    metrics.latency.p99_ms < 30 ? "var(--telecom-good, #14532d)" : "var(--telecom-danger, #7f1d1d)";
  const fraudRateColor =
    metrics.fraud_rate_pct > 20 ? "var(--telecom-danger, #7f1d1d)" : "var(--foreground)";

  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 240px), 1fr))",
        gap: 16,
        marginBottom: 24,
      }}
    >
      {/* Throughput Card */}
      <div
        className="shell-card"
        title="Rolling 5-second message ingestion rate and cumulative carrier volume"
        style={{
          padding: "20px 22px",
          minHeight: 170,
          display: "flex",
          flexDirection: "column",
          justifyContent: "space-between",
        }}
      >
        <div>
          <span
            style={{
              fontSize: 11,
              fontWeight: 700,
              letterSpacing: "0.06em",
              color: "var(--muted)",
              textTransform: "uppercase",
            }}
          >
            Traffic Throughput
          </span>
          <div style={{ display: "flex", alignItems: "baseline", gap: 8, marginTop: 10 }}>
            <span
              style={{
                fontSize: 36,
                fontWeight: 800,
                letterSpacing: "-0.04em",
                color: "var(--accent)",
              }}
            >
              {metrics.throughput_eps}
            </span>
            <span style={{ fontSize: 13, color: "var(--muted)" }}>events / sec</span>
          </div>
          <p style={{ margin: "6px 0 0", fontSize: 11, color: "var(--muted)", lineHeight: 1.35 }}>
            Rolling 5s ingress rate across active carrier trunks
          </p>
        </div>
        <div style={{ marginTop: 8, fontSize: 12, color: "var(--muted)" }}>
          Total processed:{" "}
          <strong style={{ color: "var(--foreground)" }}>
            {metrics.total_requests.toLocaleString()}
          </strong>{" "}
          live messages
          {(metrics.warmup_event_count ?? 0) > 0 ? (
            <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 2 }}>
              Warmup diagnostics: {metrics.warmup_event_count} primed (excluded from live metrics)
            </div>
          ) : null}
        </div>
      </div>

      {/* Latency Percentiles Card */}
      <div
        className="shell-card"
        title="Internal _process_single_message() processing latency (AI-18 evaluate_heuristics() ReDoS guard + PII redaction + ONNX + Redis store). End-to-end HTTP <15ms target is not established."
        style={{
          padding: "20px 22px",
          minHeight: 170,
          display: "flex",
          flexDirection: "column",
          justifyContent: "space-between",
        }}
      >
        <div>
          <span
            style={{
              fontSize: 11,
              fontWeight: 700,
              letterSpacing: "0.06em",
              color: "var(--muted)",
              textTransform: "uppercase",
            }}
          >
            Internal Gateway Latency (Target &lt;15ms p95)
          </span>
          <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 10 }}>
            <div style={{ display: "flex", gap: 24 }}>
              <div>
                <span style={{ fontSize: 10, color: "var(--muted)", display: "block" }}>p50</span>
                <span
                  style={{ fontSize: 18, fontWeight: 700, color: "var(--telecom-good, #14532d)" }}
                >
                  {metrics.latency.p50_ms.toFixed(2)}ms
                </span>
              </div>
              <div>
                <span style={{ fontSize: 10, color: "var(--muted)", display: "block" }}>p90</span>
                <span
                  style={{ fontSize: 18, fontWeight: 700, color: "var(--telecom-good, #14532d)" }}
                >
                  {metrics.latency.p90_ms.toFixed(2)}ms
                </span>
              </div>
            </div>
            <div style={{ display: "flex", gap: 24 }}>
              <div>
                <span style={{ fontSize: 10, color: "var(--muted)", display: "block" }}>p95</span>
                <span style={{ fontSize: 18, fontWeight: 700, color: p95Color }}>
                  {metrics.latency.p95_ms.toFixed(2)}ms
                </span>
              </div>
              <div>
                <span style={{ fontSize: 10, color: "var(--muted)", display: "block" }}>p99</span>
                <span style={{ fontSize: 18, fontWeight: 700, color: p99Color }}>
                  {metrics.latency.p99_ms.toFixed(2)}ms
                </span>
              </div>
            </div>
          </div>
        </div>
        <div style={{ marginTop: 8, fontSize: 12, color: "var(--muted)", fontWeight: 600 }}>
          Internal processing timer only; end-to-end HTTP &lt;15ms target not established
        </div>
      </div>

      {/* Fraud Rate Card */}
      <div
        className="shell-card"
        title="Percentage of inspected messages classified as FLAG (>=0.40) or BLOCK (>=0.75) out of total carrier volume"
        style={{
          padding: "20px 22px",
          minHeight: 170,
          display: "flex",
          flexDirection: "column",
          justifyContent: "space-between",
        }}
      >
        <div>
          <span
            style={{
              fontSize: 11,
              fontWeight: 700,
              letterSpacing: "0.06em",
              color: "var(--muted)",
              textTransform: "uppercase",
            }}
          >
            Fraud & Threat Rate
          </span>
          <div style={{ display: "flex", alignItems: "baseline", gap: 8, marginTop: 10 }}>
            <span
              style={{
                fontSize: 36,
                fontWeight: 800,
                letterSpacing: "-0.04em",
                color: fraudRateColor,
              }}
            >
              {metrics.fraud_rate_pct.toFixed(1)}%
            </span>
            <span style={{ fontSize: 13, color: "var(--muted)" }}>threat ratio</span>
          </div>
          <p style={{ margin: "6px 0 0", fontSize: 11, color: "var(--muted)", lineHeight: 1.35 }}>
            Share of messages flagged or blocked (~5–8% carrier baseline)
          </p>
        </div>
        <div
          style={{
            display: "flex",
            gap: 8,
            marginTop: 8,
            fontSize: 11,
            flexWrap: "wrap",
            fontWeight: 700,
          }}
        >
          <span style={{ color: "var(--telecom-good, #14532d)" }}>
            Allow: {metrics.verdicts.allow}
          </span>
          <span style={{ color: "var(--telecom-warning, #78350f)" }}>
            Flag: {metrics.verdicts.flag}
          </span>
          <span style={{ color: "var(--telecom-danger, #991b1b)" }}>
            Block: {metrics.verdicts.block}
          </span>
        </div>
      </div>

      {/* MLOps Drift Health Card */}
      <div
        className="shell-card"
        title="Online Kolmogorov-Smirnov (message length p-value) and Population Stability Index (score shift <0.10 stable) vs. training baseline"
        style={{
          padding: "20px 22px",
          minHeight: 170,
          display: "flex",
          flexDirection: "column",
          justifyContent: "space-between",
        }}
      >
        <div>
          <span
            style={{
              fontSize: 11,
              fontWeight: 700,
              letterSpacing: "0.06em",
              color: "var(--muted)",
              textTransform: "uppercase",
            }}
          >
            MLOps Data Drift (KS / PSI)
          </span>
          <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 10 }}>
            <span
              style={{
                fontSize: 14,
                fontWeight: 700,
                padding: "4px 10px",
                borderRadius: 6,
                background: driftStyle.bg,
                color: driftStyle.color,
                border: "1px solid currentColor",
              }}
            >
              {drift?.status ?? "HEALTHY"}
            </span>
          </div>
          <p style={{ margin: "8px 0 0", fontSize: 11, color: "var(--muted)", lineHeight: 1.35 }}>
            KS length test (p≥0.05) &amp; PSI score shift (&lt;0.10 stable)
          </p>
        </div>
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 8,
            marginTop: 8,
            fontSize: 11,
            color: "var(--muted)",
          }}
        >
          <span>KS p-val: {drift ? drift.ks_p_value.toFixed(3) : "1.000"}</span>
          <span>PSI: {drift ? drift.psi_score.toFixed(3) : "0.000"}</span>
        </div>
        <div
          data-testid="telecom-runtime-status"
          style={{
            display: "flex",
            flexWrap: "wrap",
            gap: 6,
            marginTop: 8,
          }}
        >
          <span
            data-testid="velocity-backend-status"
            style={{
              fontSize: 10,
              fontWeight: 700,
              padding: "2px 7px",
              borderRadius: 4,
              background: metrics.velocity_degraded_mode
                ? "var(--badge-flag-bg, #fef3c7)"
                : "var(--badge-allow-bg, #dcfce7)",
              color: metrics.velocity_degraded_mode
                ? "var(--badge-flag-color, #78350f)"
                : "var(--badge-allow-color, #14532d)",
              border: metrics.velocity_degraded_mode
                ? "1px solid var(--badge-flag-border, #b45309)"
                : "1px solid var(--badge-allow-border, #15803d)",
            }}
          >
            {metrics.velocity_degraded_mode ? "Redis: Degraded Fallback" : "Redis: Connected"}
          </span>
          <span
            data-testid="ml-engine-status"
            style={{
              fontSize: 10,
              fontWeight: 700,
              padding: "2px 7px",
              borderRadius: 4,
              background:
                metrics.ml_circuit_open ||
                (metrics.ml_engine_status && metrics.ml_engine_status !== "healthy")
                  ? "var(--badge-block-bg, #fee2e2)"
                  : "var(--badge-allow-bg, #dcfce7)",
              color:
                metrics.ml_circuit_open ||
                (metrics.ml_engine_status && metrics.ml_engine_status !== "healthy")
                  ? "var(--badge-block-color, #7f1d1d)"
                  : "var(--badge-allow-color, #14532d)",
              border:
                metrics.ml_circuit_open ||
                (metrics.ml_engine_status && metrics.ml_engine_status !== "healthy")
                  ? "1px solid var(--badge-block-border, #991b1b)"
                  : "1px solid var(--badge-allow-border, #15803d)",
            }}
          >
            {metrics.ml_circuit_open ||
            (metrics.ml_engine_status && metrics.ml_engine_status !== "healthy")
              ? `ML Engine: ${(metrics.ml_engine_status || "degraded").toUpperCase()}`
              : "ML Engine: Healthy"}
          </span>
        </div>
      </div>
    </div>
  );
});

TelecomTelemetryCards.displayName = "TelecomTelemetryCards";
