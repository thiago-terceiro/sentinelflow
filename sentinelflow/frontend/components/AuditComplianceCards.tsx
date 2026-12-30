"use client";

import type { AuditIntegrity } from "@/lib/types";

type Props = {
  integrity: AuditIntegrity | null;
  recordCount: number;
  isLoading?: boolean;
};

export const AuditComplianceCards = ({ integrity, recordCount, isLoading = false }: Props) => {
  const isVerified = !isLoading && integrity?.valid === true;
  const isFailed = !isLoading && integrity?.valid === false;
  const scopedInvPrefix = integrity?.investigation_id
    ? `${integrity.investigation_id.slice(0, 14)} · `
    : "";

  let chainDotColor = "var(--muted)";
  let chainStatusText = "Hash chain not yet verified (select an investigation)";
  if (isLoading) {
    chainDotColor = "var(--accent)";
    chainStatusText = "Verifying hash chain...";
  } else if (isVerified) {
    chainDotColor = "var(--success)";
    chainStatusText = `Hash Chain Verified Unbroken (${scopedInvPrefix}${integrity.checked_records} rows)`;
  } else if (isFailed) {
    chainDotColor = "var(--danger)";
    chainStatusText = "Hash Chain Integrity Failure";
  }

  return (
    <div className="audit-compliance-grid">
      {/* Cryptographic hash chain */}
      <div className="shell-card" style={{ padding: 20 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
          <span className="page-icon" style={{ fontSize: 16 }}>
            🔒
          </span>
          <h2 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>SHA-256 Tamper-Evidence</h2>
        </div>
        <p style={{ fontSize: 12, color: "var(--muted)", margin: "0 0 10px 0" }}>
          Each audit row cryptographically seals <code>prev_hash</code> into sequence{" "}
          <code>N+1</code>.
        </p>
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <span
            style={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              background: chainDotColor,
              flexShrink: 0,
            }}
          />
          <span style={{ fontSize: 13, fontWeight: 600 }}>{chainStatusText}</span>
        </div>
      </div>

      {/* PII Governance */}
      <div className="shell-card" style={{ padding: 20 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
          <span className="page-icon" style={{ fontSize: 16 }}>
            🛡️
          </span>
          <h2 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>PII Scrubbing & PCI-DSS</h2>
        </div>
        <p style={{ fontSize: 12, color: "var(--muted)", margin: "0 0 10px 0" }}>
          Card numbers, SSN, email, and IP addresses automatically sanitized prior to storage and
          LLM context.
        </p>
        <span
          style={{
            display: "inline-block",
            fontSize: 12,
            padding: "4px 8px",
            borderRadius: 6,
            background: "var(--panel)",
            color: "var(--foreground)",
            border: "1px solid var(--panel-border)",
            fontWeight: 600,
          }}
        >
          Redaction Engine: trace_safety (9 PII & Injection Rules)
        </span>
      </div>

      {/* EU AI Act / SOC 2 */}
      <div className="shell-card" style={{ padding: 20 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
          <span className="page-icon" style={{ fontSize: 16 }}>
            📜
          </span>
          <h2 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>EU AI Act Article 12 Logging</h2>
        </div>
        <p style={{ fontSize: 12, color: "var(--muted)", margin: "0 0 10px 0" }}>
          Continuous logging of model inputs, reasoning tokens, template versions, and human
          steering events.
        </p>
        <span style={{ fontSize: 13, fontWeight: 600, color: "var(--accent)" }}>
          {recordCount} Total Audit Records
        </span>
      </div>
    </div>
  );
};
