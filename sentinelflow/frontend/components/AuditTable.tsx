"use client";

import { formatAuditActor, isAuditRecordRedacted } from "@/lib/audit";
import type { AuditRecord } from "@/lib/types";

type Props = {
  records: AuditRecord[];
  isLoading: boolean;
  onSelectRecord: (record: AuditRecord) => void;
  onOpenCorrection: (record: AuditRecord) => void;
};

export const AuditTable = ({ records, isLoading, onSelectRecord, onOpenCorrection }: Props) => {
  const renderTableBody = () => {
    if (isLoading) {
      return (
        <tr>
          <td colSpan={7} style={{ padding: 24, textAlign: "center", color: "var(--muted)" }}>
            Loading audit ledger records...
          </td>
        </tr>
      );
    }

    if (records.length === 0) {
      return (
        <tr>
          <td colSpan={7} style={{ padding: 24, textAlign: "center", color: "var(--muted)" }}>
            No audit records found matching current criteria.
          </td>
        </tr>
      );
    }

    return records.map((r) => {
      const isLLM =
        r.event_name === "investigation.llm_iteration" ||
        r.event_name === "investigation.synthesis";
      const actorDisplay = formatAuditActor(r);
      const isProtected = isAuditRecordRedacted(r);

      return (
        <tr
          key={r.id}
          style={{
            borderBottom: "1px solid var(--panel-border)",
            transition: "background 0.15s ease",
          }}
        >
          <td style={{ padding: "12px", fontWeight: 700, color: "var(--accent)" }}>
            #{r.sequence_no}
          </td>
          <td style={{ padding: "12px" }}>
            <span
              style={{
                padding: "3px 8px",
                borderRadius: 6,
                background: isLLM ? "var(--accent-soft)" : "var(--card-subtle-bg)",
                color: isLLM ? "var(--accent)" : "inherit",
                fontSize: 12,
                fontWeight: isLLM ? 600 : 400,
              }}
            >
              {r.event_name}
            </span>
          </td>
          <td style={{ padding: "12px", color: "var(--muted)" }}>{actorDisplay}</td>
          <td
            style={{ padding: "12px", fontSize: 12, color: "var(--muted)" }}
            suppressHydrationWarning
          >
            {new Date(r.created_at).toLocaleTimeString()}
          </td>
          <td style={{ padding: "12px" }}>
            <span
              style={{
                fontSize: 11,
                fontWeight: 600,
                padding: "2px 6px",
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
          </td>
          <td
            style={{
              padding: "12px",
              fontFamily: "monospace",
              fontSize: 11,
              color: "var(--muted)",
            }}
          >
            {r.row_hash ? `${r.row_hash.slice(0, 10)}...` : "None"}
          </td>
          <td style={{ padding: "12px", textAlign: "right" }}>
            <div style={{ display: "inline-flex", gap: 8, alignItems: "center" }}>
              <button
                type="button"
                aria-label={`Inspect Trace for record #${r.sequence_no} (${r.event_name})`}
                onClick={() => onSelectRecord(r)}
                style={{
                  padding: "4px 10px",
                  minHeight: 44,
                  display: "inline-flex",
                  alignItems: "center",
                  justifyContent: "center",
                  borderRadius: 6,
                  border: "1px solid var(--panel-border)",
                  background: "var(--card-subtle-bg, rgba(255,255,255,0.04))",
                  color: "inherit",
                  fontSize: 12,
                  fontWeight: 600,
                  cursor: "pointer",
                }}
              >
                Inspect Trace
              </button>
              <button
                type="button"
                aria-label={`Flag / Correct record #${r.sequence_no} (${r.event_name})`}
                onClick={() => onOpenCorrection(r)}
                style={{
                  padding: "4px 10px",
                  minHeight: 44,
                  display: "inline-flex",
                  alignItems: "center",
                  justifyContent: "center",
                  borderRadius: 6,
                  border: "1px solid var(--badge-flag-border, #b45309)",
                  background: "var(--badge-flag-bg, #fef3c7)",
                  color: "var(--badge-flag-color, #78350f)",
                  fontSize: 12,
                  fontWeight: 600,
                  cursor: "pointer",
                }}
              >
                Flag / Correct
              </button>
            </div>
          </td>
        </tr>
      );
    });
  };

  return (
    <div className="shell-card" style={{ padding: 24, overflowX: "auto" }}>
      <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
        <thead>
          <tr style={{ borderBottom: "1px solid var(--panel-border)", textAlign: "left" }}>
            <th style={{ padding: "10px 12px", color: "var(--muted)" }}>Seq</th>
            <th style={{ padding: "10px 12px", color: "var(--muted)" }}>Event Name</th>
            <th style={{ padding: "10px 12px", color: "var(--muted)" }}>Actor</th>
            <th style={{ padding: "10px 12px", color: "var(--muted)" }}>Timestamp</th>
            <th style={{ padding: "10px 12px", color: "var(--muted)" }}>PII Scrubbed</th>
            <th style={{ padding: "10px 12px", color: "var(--muted)" }}>Hash (SHA-256)</th>
            <th style={{ padding: "10px 12px", color: "var(--muted)", textAlign: "right" }}>
              Actions
            </th>
          </tr>
        </thead>
        <tbody>{renderTableBody()}</tbody>
      </table>
    </div>
  );
};
