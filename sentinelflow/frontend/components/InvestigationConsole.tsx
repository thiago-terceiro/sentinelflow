"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { AgentReasoningPanel } from "@/components/AgentReasoningPanel";
import { AnalyzerPanel } from "@/components/AnalyzerPanel";
import { ApprovalPanel } from "@/components/ApprovalPanel";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { EvidencePanel } from "@/components/EvidencePanel";
import { GenUIArtifactCard } from "@/components/GenUIArtifactCard";
import { InvestigationTimeline } from "@/components/InvestigationTimeline";
import { LangGraphProgress } from "@/components/LangGraphProgress";
import { RiskPanel } from "@/components/RiskPanel";
import { TimeTravelScrubber } from "@/components/TimeTravelScrubber";
import { useSentinelAgent } from "@/hooks/useSentinelAgent";
import { getDisputeDetail } from "@/lib/api";
import type { ApprovalDecision, DisputeDetail } from "@/lib/types";

type Props = {
  disputeId: string;
};

export const InvestigationConsole = ({ disputeId }: Props) => {
  const {
    state,
    rawEvents,
    selectedEventIndex,
    isHydrated,
    goToStep,
    goToPreviousStep,
    goToNextStep,
    goToLiveHead,
    iterationSnapshots,
    iterationDiffs,
    isLaunching,
    isReviewing,
    launch,
    review,
  } = useSentinelAgent(disputeId);

  const [pinnedEvidenceId, setPinnedEvidenceId] = useState<string | null>(null);
  const [showDiff, setShowDiff] = useState<boolean>(false);
  const [showGenUI, setShowGenUI] = useState<boolean>(false);
  const [disputeDetail, setDisputeDetail] = useState<DisputeDetail | null>(null);
  const initialStepHydratedRef = useRef<boolean>(false);
  const initialStepTargetRef = useRef<number | null>(null);

  useEffect(() => {
    let active = true;
    const loadDisputeDetail = async () => {
      try {
        const detail = await getDisputeDetail(disputeId);
        if (active) {
          setDisputeDetail(detail);
        }
      } catch {
        if (active) {
          setDisputeDetail(null);
        }
      }
    };
    void loadDisputeDetail();
    return () => {
      active = false;
    };
  }, [disputeId]);

  const highlightedEvidenceId = pinnedEvidenceId;

  // Hydrate initial URL query params (?step=, ?diff=, ?evidence=)
  useEffect(() => {
    initialStepHydratedRef.current = false;
    initialStepTargetRef.current = null;
    try {
      if (typeof window === "undefined") {
        return;
      }
      const params = new URLSearchParams(window.location.search);
      const stepParam = params.get("step");
      if (stepParam !== null) {
        const parsed = Number.parseInt(stepParam, 10);
        if (!Number.isNaN(parsed) && parsed >= 0) {
          initialStepTargetRef.current = parsed;
        }
      }
      const diffParam = params.get("diff");
      setShowDiff(diffParam === "1" || diffParam === "true");
      const genuiParam = params.get("genui");
      setShowGenUI(genuiParam === "1" || genuiParam === "true");
      const evParam = params.get("evidence");
      setPinnedEvidenceId(evParam || null);
    } catch {
      // Ignore malformed URL query parameters
    }
  }, [disputeId]);

  // Apply hydrated step index once initial mount hydration completes
  useEffect(() => {
    if (!isHydrated || initialStepHydratedRef.current) {
      return;
    }
    if (initialStepTargetRef.current !== null && rawEvents.length > 0) {
      const clampedStep = Math.min(initialStepTargetRef.current, rawEvents.length - 1);
      initialStepHydratedRef.current = true;
      goToStep(clampedStep);
      return;
    }
    if (initialStepTargetRef.current === null || rawEvents.length === 0) {
      initialStepHydratedRef.current = true;
    }
  }, [isHydrated, rawEvents.length, goToStep]);

  // Validate pinnedEvidenceId against loaded evidence items
  useEffect(() => {
    if (
      isHydrated &&
      pinnedEvidenceId !== null &&
      state.evidence.length > 0 &&
      !state.evidence.some((item) => item.id === pinnedEvidenceId)
    ) {
      setPinnedEvidenceId(null);
    }
  }, [isHydrated, pinnedEvidenceId, state.evidence]);

  // Synchronize workbench state to URL search params (debounced 150ms to prevent slider thrashing)
  useEffect(() => {
    if (!isHydrated || !initialStepHydratedRef.current) {
      return;
    }
    const timer = window.setTimeout(() => {
      try {
        if (typeof window === "undefined") {
          return;
        }
        const params = new URLSearchParams(window.location.search);
        if (selectedEventIndex !== null) {
          params.set("step", String(selectedEventIndex));
        } else {
          params.delete("step");
        }
        if (showDiff) {
          params.set("diff", "1");
        } else {
          params.delete("diff");
        }
        if (pinnedEvidenceId) {
          params.set("evidence", pinnedEvidenceId);
        } else {
          params.delete("evidence");
        }
        const query = params.toString();
        const nextUrl = query ? `${window.location.pathname}?${query}` : window.location.pathname;
        window.history.replaceState(null, "", nextUrl);
      } catch {
        // Ignore history API errors in restricted environments
      }
    }, 150);

    return () => {
      window.clearTimeout(timer);
    };
  }, [isHydrated, selectedEventIndex, showDiff, pinnedEvidenceId]);

  // Keyboard navigation for Time-Travel Scrubber: [ / ] / L
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey) {
        return;
      }
      const target = e.target as HTMLElement | null;
      const tagName = target?.tagName?.toLowerCase();
      if (
        tagName === "input" ||
        tagName === "textarea" ||
        tagName === "select" ||
        target?.isContentEditable
      ) {
        return;
      }
      if (e.key === "[") {
        e.preventDefault();
        goToPreviousStep();
      } else if (e.key === "]") {
        e.preventDefault();
        goToNextStep();
      } else if (e.key === "l" || e.key === "L") {
        e.preventDefault();
        goToLiveHead();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [goToPreviousStep, goToNextStep, goToLiveHead]);

  const handleDecision = useCallback(
    (decision: ApprovalDecision, comment: string, guidance?: string) => {
      void review(decision, comment, guidance);
    },
    [review]
  );

  const getLaunchButtonLabel = () => {
    if (isLaunching) {
      return "Starting...";
    }
    if (state.investigationId) {
      return "Re-run investigation";
    }
    return "Start agent investigation";
  };

  const getRecommendationColor = (recommendation: string) => {
    if (recommendation === "approve") {
      return "var(--success)";
    }
    if (recommendation === "deny") {
      return "var(--danger)";
    }
    return "var(--accent)";
  };

  const renderRecommendationSection = () => {
    if (state.report && state.isReportUnlocked) {
      return (
        <section className="shell-card" style={{ padding: 24 }}>
          <span
            style={{
              fontSize: 11,
              textTransform: "uppercase",
              letterSpacing: "0.08em",
              color: "var(--muted)",
            }}
          >
            Final Synthesis & Verdict
          </span>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 12,
              marginTop: 4,
              marginBottom: 8,
            }}
          >
            <h2 style={{ fontSize: 18, fontWeight: 600, margin: 0 }}>
              Recommendation:{" "}
              <span style={{ color: getRecommendationColor(state.report.recommendation) }}>
                {state.report.recommendation.toUpperCase()}
              </span>
            </h2>
            <span
              style={{
                fontSize: 13,
                padding: "3px 8px",
                borderRadius: 999,
                background: "rgba(255,255,255,0.08)",
              }}
            >
              {Math.round(state.report.confidence * 100)}% confidence
            </span>
          </div>
          <p style={{ lineHeight: 1.6 }}>{state.report.conclusion}</p>
        </section>
      );
    }

    if (state.status !== "IDLE") {
      const inProgressMessage = state.requiresApproval
        ? "Recommendation is ready and waiting for reviewer approval."
        : (state.agentStatus ??
          "The investigation is still gathering evidence and formulating hypotheses.");

      return (
        <section className="shell-card" style={{ padding: 24 }}>
          <p
            style={{
              fontSize: 11,
              textTransform: "uppercase",
              letterSpacing: "0.08em",
              color: "var(--muted)",
              margin: 0,
            }}
          >
            Final Synthesis & Verdict
          </p>
          <h2 style={{ margin: "8px 0 14px", fontSize: 18, fontWeight: 600 }}>
            Recommendation: IN PROGRESS
          </h2>
          <p style={{ margin: 0, color: "var(--muted)" }}>{inProgressMessage}</p>
        </section>
      );
    }

    return null;
  };

  return (
    <ErrorBoundary>
      <section style={{ display: "grid", gap: 20 }}>
        {/* Header card with action buttons */}
        <div
          className="shell-card"
          style={{
            padding: 28,
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 16,
          }}
        >
          <div style={{ minWidth: 0, flex: "1 1 220px" }}>
            <p
              style={{
                margin: 0,
                color: "var(--muted)",
                textTransform: "uppercase",
                letterSpacing: "0.08em",
                fontSize: 12,
              }}
            >
              SentinelFlow Agent Console
            </p>
            <h1
              style={{
                marginBottom: 0,
                marginTop: 4,
                fontSize: "clamp(1.35rem, 3.5vw, 2.2rem)",
                overflowWrap: "anywhere",
              }}
            >
              {disputeDetail
                ? `${disputeDetail.case_code} — ${disputeDetail.title}`
                : `Dispute ${disputeId}`}
            </h1>
          </div>
          <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
            <button
              type="button"
              onClick={() => setShowGenUI((prev) => !prev)}
              style={{
                border: "1px solid var(--border)",
                borderRadius: 999,
                padding: "10px 18px",
                minHeight: 44,
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                background: showGenUI ? "rgba(59,130,246,0.15)" : "transparent",
                color: showGenUI ? "var(--accent)" : "inherit",
                fontSize: 13,
                fontWeight: 600,
                cursor: "pointer",
              }}
              aria-pressed={showGenUI}
            >
              {showGenUI ? "⚡ GenUI Active" : "Generative UI View"}
            </button>
            <button
              type="button"
              onClick={() => void launch()}
              disabled={isLaunching || state.status === "RUNNING"}
              style={{
                border: 0,
                borderRadius: 999,
                padding: "12px 20px",
                minHeight: 44,
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                background: "var(--accent)",
                color: "var(--accent-ink, #ffffff)",
                fontWeight: 600,
                cursor: isLaunching || state.status === "RUNNING" ? "not-allowed" : "pointer",
              }}
            >
              {getLaunchButtonLabel()}
            </button>
          </div>
        </div>

        {disputeDetail ? (
          <section className="shell-card" style={{ padding: 20, display: "grid", gap: 10 }}>
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                flexWrap: "wrap",
                gap: 8,
              }}
            >
              <span
                style={{
                  fontSize: 11,
                  fontWeight: 700,
                  textTransform: "uppercase",
                  letterSpacing: "0.08em",
                  color: "var(--muted)",
                }}
              >
                Dispute Intake &amp; Context
              </span>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap", fontSize: 12 }}>
                <span style={{ color: "var(--muted)" }}>
                  Status:{" "}
                  <strong style={{ color: "var(--foreground)" }}>{disputeDetail.status}</strong>
                </span>
                <span style={{ color: "var(--muted)" }}>
                  Amount:{" "}
                  <strong style={{ color: "var(--foreground)" }}>
                    {disputeDetail.currency} {disputeDetail.amount.toFixed(2)}
                  </strong>
                </span>
                <span style={{ color: "var(--muted)" }}>
                  Customer:{" "}
                  <strong style={{ color: "var(--foreground)" }}>
                    {disputeDetail.customer_id}
                  </strong>
                </span>
                <span style={{ color: "var(--muted)" }}>
                  Merchant:{" "}
                  <strong style={{ color: "var(--foreground)" }}>
                    {disputeDetail.merchant_id}
                  </strong>
                </span>
              </div>
            </div>
            {(disputeDetail.tags ?? []).length > 0 ? (
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                {(disputeDetail.tags ?? []).map((tag) => (
                  <span
                    key={tag}
                    style={{
                      fontSize: 11,
                      fontWeight: 600,
                      padding: "2px 8px",
                      borderRadius: 999,
                      border: "1px solid var(--panel-border)",
                      color: "var(--muted)",
                    }}
                  >
                    {tag}
                  </span>
                ))}
              </div>
            ) : null}
            <p
              style={{
                margin: 0,
                fontSize: 13,
                lineHeight: 1.6,
                color: "var(--foreground)",
                whiteSpace: "pre-wrap",
                overflowWrap: "anywhere",
              }}
            >
              {disputeDetail.narrative}
            </p>
          </section>
        ) : null}

        {/* Time-Travel State Scrubber Bar */}
        <TimeTravelScrubber
          rawEvents={rawEvents}
          selectedEventIndex={selectedEventIndex}
          onSelectIndex={goToStep}
          onPrevious={goToPreviousStep}
          onNext={goToNextStep}
          onReturnToLive={goToLiveHead}
        />

        {/* LangGraph Pipeline Stage Indicator */}
        <LangGraphProgress
          currentPhase={state.currentPhase}
          status={state.status}
          reviewerGuidance={state.reviewerGuidance}
          agentMessage={state.agentStatus}
        />

        {state.error ? (
          <div
            className="shell-card"
            style={{
              padding: 18,
              borderColor: "rgba(158,47,40,0.25)",
              color: "var(--danger)",
            }}
          >
            {state.error}
          </div>
        ) : null}

        {state.streamConnection === "reconnecting" ? (
          <div
            className="shell-card"
            style={{
              padding: 18,
              background: "var(--badge-flag-bg, #fef3c7)",
              borderColor: "var(--badge-flag-border, #b45309)",
              color: "var(--badge-flag-color, #78350f)",
              fontWeight: 600,
            }}
          >
            Reconnecting to investigation stream (attempt {state.reconnectAttempt}
            {state.nextReconnectDelayMs !== null
              ? `, next retry in ${Math.ceil(state.nextReconnectDelayMs / 1000)}s`
              : ""}
            ).
          </div>
        ) : null}

        {state.streamConnection === "disconnected" && state.status === "RUNNING" ? (
          <div
            className="shell-card"
            style={{
              padding: 18,
              borderColor: "rgba(158,47,40,0.25)",
              color: "var(--danger)",
            }}
          >
            Investigation is running, but the stream is disconnected. The console will refresh when
            recovery succeeds.
          </div>
        ) : null}

        {showGenUI ? (
          <section className="shell-card" style={{ padding: 24 }}>
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                marginBottom: 16,
              }}
            >
              <div>
                <h3 style={{ margin: 0, fontSize: 18 }}>Generative UI Artifact Stream</h3>
                <p style={{ margin: "4px 0 0 0", color: "var(--muted)", fontSize: 13 }}>
                  Interactive components rendering structured agent evidence, hypotheses, and
                  reviewer actions.
                </p>
              </div>
              <span style={{ fontSize: 12, fontFamily: "monospace", color: "var(--accent)" }}>
                Client-Side Structured Artifact Stream
              </span>
            </div>

            {state.requiresApproval ? (
              <GenUIArtifactCard
                type="action"
                title="Human-in-the-Loop Review & Steering"
                onSubmitAction={async (decision, guidance) => {
                  const mappedDecision: ApprovalDecision =
                    decision === "approve" || decision === "request_revision" ? decision : "deny";
                  handleDecision(mappedDecision, guidance || "GenUI Steering Action", guidance);
                }}
              />
            ) : null}

            {state.hypotheses.map((h, idx) => (
              <GenUIArtifactCard
                key={`genui-hyp-${idx}`}
                type="hypothesis"
                title={`Hypothesis #${idx + 1}`}
                hypothesis={h}
              />
            ))}

            {state.evidence.map((ev) => (
              <GenUIArtifactCard
                key={`genui-evd-${ev.id}`}
                type="evidence"
                title={`${ev.category.toUpperCase()} - ${ev.id}`}
                evidence={ev}
                onSelectEvidence={setPinnedEvidenceId}
              />
            ))}
          </section>
        ) : null}

        {/* Primary Agent Reasoning & Hypotheses Panel with Iteration Diff Support */}
        <AgentReasoningPanel
          thoughtProcess={state.activeThoughtProcess}
          streamingReasoningDelta={state.streamingReasoningDelta}
          reasoningSteps={state.reasoningSteps}
          hypotheses={state.hypotheses}
          isLoading={state.status === "RUNNING"}
          highlightedEvidenceId={highlightedEvidenceId}
          pinnedEvidenceId={pinnedEvidenceId}
          onHighlightEvidence={(id) => setPinnedEvidenceId((prev) => (prev === id ? null : id))}
          iterationSnapshots={iterationSnapshots}
          iterationDiffs={iterationDiffs}
          showDiff={showDiff}
          onToggleDiff={setShowDiff}
        />

        {/* Timeline and Evidence Panels with Cross-Panel Linking */}
        <div className="console-timeline-evidence-grid">
          <InvestigationTimeline status={state.status} events={state.timeline} />
          <EvidencePanel
            evidence={state.evidence}
            isLoading={state.status === "RUNNING" && state.evidence.length === 0}
            highlightedEvidenceId={highlightedEvidenceId}
            onSelectEvidence={(id) => setPinnedEvidenceId((prev) => (prev === id ? null : id))}
          />
        </div>

        {/* Risk and Analyzers with Cross-Panel Linking */}
        <div className="console-two-col-grid">
          <RiskPanel risk={state.riskAssessment} />
          <AnalyzerPanel
            analyzers={state.analyzerSummaries}
            highlightedEvidenceId={highlightedEvidenceId}
            pinnedEvidenceId={pinnedEvidenceId}
            onHighlightEvidence={(id) => setPinnedEvidenceId((prev) => (prev === id ? null : id))}
          />
        </div>

        {/* Human in the loop Approval and Steering Panel */}
        <ApprovalPanel
          requiresApproval={state.requiresApproval}
          isSubmitting={isReviewing}
          error={state.error}
          onDecision={handleDecision}
        />

        {/* Final Synthesis Recommendation */}
        {renderRecommendationSection()}
      </section>
    </ErrorBoundary>
  );
};
