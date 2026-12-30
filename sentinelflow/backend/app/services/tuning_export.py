"""Continuous Learning Flywheel: DPO and SFT Dataset Exporter.

Extracts human-reviewed dispute investigations, reviewer approvals, and auditor
corrections from the cryptographic audit ledger into standard Direct Preference Optimization
(DPO) and Supervised Fine-Tuning (SFT) dataset formats (JSONL).
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from app.db.models import AuditRecord, DisputeRecord, InvestigationRecord
from app.schemas.audit import TuningExportSample
from app.services.trace_safety import sanitize_narrative_pii
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_VALID_EXPORT_TYPES = frozenset({"dpo", "sft"})
_VALID_RECOMMENDATIONS = frozenset({"approve", "deny", "escalate", "insufficient_evidence"})
_VALID_APPROVAL_DECISIONS = frozenset({"approve", "deny", "request_revision"})
_DECISIVE_APPROVAL_DECISIONS = frozenset({"approve", "deny"})
_VALID_CORRECTION_TARGETS = frozenset(
    {"investigation.synthesis", "investigation.approval_recorded"}
)

sanitize_export_text = sanitize_narrative_pii


def _sanitize_str(value: str, name_tokens: set[str]) -> str:
    sanitized, new_tokens = sanitize_export_text(value, extra_name_tokens=name_tokens)
    name_tokens.update(new_tokens)
    return sanitized


def _sanitize_metadata_value(value: Any, name_tokens: set[str]) -> Any:
    if isinstance(value, str):
        return _sanitize_str(value, name_tokens)
    if isinstance(value, list):
        return [_sanitize_metadata_value(item, name_tokens) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_metadata_value(item, name_tokens) for item in value]
    if isinstance(value, dict):
        return {
            (
                _sanitize_str(k, name_tokens) if isinstance(k, str) else k
            ): _sanitize_metadata_value(v, name_tokens)
            for k, v in value.items()
        }
    return value


def _sanitize_metadata(metadata: dict[str, Any], name_tokens: set[str]) -> dict[str, Any]:
    sanitized = _sanitize_metadata_value(metadata, name_tokens)
    return sanitized if isinstance(sanitized, dict) else {}


def _build_investigation_prompt(
    dispute: DisputeRecord,
    name_tokens: set[str],
) -> str:
    """Formats a deterministic, PII-redacted investigation prompt for fine-tuning."""
    raw_tags = dispute.attributes.get("tags", []) if isinstance(dispute.attributes, dict) else []
    tag_items = (
        [_sanitize_str(str(tag), name_tokens) for tag in raw_tags if str(tag).strip()]
        if isinstance(raw_tags, list)
        else []
    )
    tags_str = ", ".join(tag_items)
    safe_case_code = _sanitize_str(dispute.case_code or "", name_tokens)
    safe_title = _sanitize_str(dispute.title or "", name_tokens)
    safe_merchant_id = _sanitize_str(dispute.merchant_id or "unknown", name_tokens)
    safe_narrative = _sanitize_str(dispute.narrative or "No narrative provided.", name_tokens)
    return (
        f"You are SentinelFlow, an autonomous dispute investigation agent. "
        f"Investigate the following payment dispute case:\n"
        f"- Dispute ID: {dispute.id} (Code: {safe_case_code})\n"
        f"- Case Title: {safe_title}\n"
        f"- Disputed Amount: ${dispute.amount:.2f} {dispute.currency}\n"
        f"- Customer ID: [REDACTED_CUSTOMER_ID] | Merchant ID: {safe_merchant_id}\n"
        f"- Case Category: {tags_str or 'general_dispute'}\n"
        f"- Claim Narrative: {safe_narrative}\n\n"
        f"Analyze all evidence, score fraud risk, evaluate card brand compliance, "
        f"and provide a grounded recommendation (approve, deny, or escalate) "
        f"with structured rationale."
    )


@dataclass(frozen=True, slots=True)
class _ParsedSynthesis:
    record: AuditRecord
    recommendation: str
    confidence: float
    rationale: str | None


@dataclass(frozen=True, slots=True)
class _ParsedApproval:
    record: AuditRecord
    decision: str
    comment: str
    guidance: str | None


@dataclass(frozen=True, slots=True)
class _ParsedCorrection:
    record: AuditRecord
    reason_code: str
    note: str
    corrected_recommendation: str | None
    superseded_record: AuditRecord | None


def _parse_synthesis(record: AuditRecord) -> _ParsedSynthesis | None:
    if record.event_name != "investigation.synthesis" or not isinstance(record.payload, dict):
        return None
    raw_rec = record.payload.get("recommendation")
    if not isinstance(raw_rec, str):
        return None
    rec = raw_rec.strip().lower()
    if rec not in _VALID_RECOMMENDATIONS:
        return None

    raw_conf = record.payload.get("confidence")
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, int | float | str):
        return None
    try:
        conf = float(raw_conf)
    except ValueError:
        return None
    if not math.isfinite(conf) or conf < 0.0 or conf > 1.0:
        return None

    rationale: str | None = None
    for key in ("output_redacted", "reasoning_redacted"):
        raw_val = record.payload.get(key)
        if isinstance(raw_val, str) and raw_val.strip():
            rationale = raw_val.strip()
            break

    return _ParsedSynthesis(
        record=record,
        recommendation=rec,
        confidence=conf,
        rationale=rationale,
    )


def _parse_approval(record: AuditRecord) -> _ParsedApproval | None:
    if record.event_name != "investigation.approval_recorded" or not isinstance(
        record.payload, dict
    ):
        return None
    raw_decision = record.payload.get("decision")
    if not isinstance(raw_decision, str):
        return None
    decision = raw_decision.strip().lower()
    if decision not in _VALID_APPROVAL_DECISIONS:
        return None

    raw_comment = record.payload.get("comment")
    comment = raw_comment.strip() if isinstance(raw_comment, str) else ""
    raw_guidance = record.payload.get("guidance")
    guidance = (
        raw_guidance.strip()
        if isinstance(raw_guidance, str) and raw_guidance.strip()
        else None
    )
    return _ParsedApproval(
        record=record,
        decision=decision,
        comment=comment,
        guidance=guidance,
    )


def _parse_correction(
    record: AuditRecord,
    records_by_id: dict[str, AuditRecord],
    syntheses: list[_ParsedSynthesis],
) -> _ParsedCorrection | None:
    if record.event_name != "investigation.audit_correction" or not isinstance(
        record.payload, dict
    ):
        return None

    raw_reason = record.payload.get("reason_code")
    raw_note = record.payload.get("note")
    if not isinstance(raw_reason, str) or not raw_reason.strip():
        return None
    if not isinstance(raw_note, str) or not raw_note.strip():
        return None

    superseded_record: AuditRecord | None = None
    if "supersedes_event_id" in record.payload:
        raw_target_id = record.payload.get("supersedes_event_id")
        if not isinstance(raw_target_id, str) or not raw_target_id.strip():
            return None
        target = records_by_id.get(raw_target_id)
        if target is None:
            return None
        if target.sequence_no >= record.sequence_no:
            return None
        if target.event_name not in _VALID_CORRECTION_TARGETS:
            return None
        superseded_record = target
    else:
        raw_superseded_name = record.payload.get("superseded_event_name")
        if (
            isinstance(raw_superseded_name, str)
            and raw_superseded_name.strip()
            and raw_superseded_name.strip() not in _VALID_CORRECTION_TARGETS
        ):
            return None
        if not any(s.record.sequence_no < record.sequence_no for s in syntheses):
            return None

    raw_corrected_rec = record.payload.get("corrected_recommendation")
    corrected_rec: str | None = None
    if isinstance(raw_corrected_rec, str):
        normalized = raw_corrected_rec.strip().lower()
        if normalized in _VALID_RECOMMENDATIONS:
            corrected_rec = normalized

    return _ParsedCorrection(
        record=record,
        reason_code=raw_reason.strip(),
        note=raw_note.strip(),
        corrected_recommendation=corrected_rec,
        superseded_record=superseded_record,
    )


def _format_synthesis_completion(
    synth: _ParsedSynthesis,
    *,
    header: str,
    name_tokens: set[str],
    extra_line: str | None = None,
) -> str:
    lines = [
        f"Recommendation: {synth.recommendation.upper()}",
        f"Confidence Score: {synth.confidence:.2f}",
    ]
    if synth.rationale:
        snippet = _sanitize_str(synth.rationale, name_tokens)[:500]
        lines.append(f"{header}: {snippet}")
    elif extra_line:
        lines.append(f"{header}: {_sanitize_str(extra_line, name_tokens)}")
    else:
        lines.append(f"{header}: Agent synthesis from ledger event {synth.record.id}.")
    return "\n".join(lines)


def _latest_synth_before(
    syntheses: list[_ParsedSynthesis],
    sequence_no: int,
) -> _ParsedSynthesis | None:
    prior = [s for s in syntheses if s.record.sequence_no < sequence_no]
    return prior[-1] if prior else None


@dataclass(frozen=True, slots=True)
class _PreferencePair:
    prompt: str
    chosen: str
    rejected: str | None
    metadata: dict[str, Any]


def _build_preference_pair(
    *,
    inv: InvestigationRecord,
    dispute: DisputeRecord,
    audit_records: list[AuditRecord],
    export_type: str,
    min_confidence: float,
) -> _PreferencePair | None:
    if any(r.dispute_id is not None and r.dispute_id != inv.dispute_id for r in audit_records):
        logger.warning(
            "Skipping investigation %s from tuning export due to cross-dispute audit mismatch",
            inv.id,
        )
        return None

    records_by_id = {r.id: r for r in audit_records}
    syntheses: list[_ParsedSynthesis] = []
    approvals: list[_ParsedApproval] = []
    for record in audit_records:
        parsed_synth = _parse_synthesis(record)
        if parsed_synth is not None:
            syntheses.append(parsed_synth)
            continue
        parsed_approval = _parse_approval(record)
        if parsed_approval is not None:
            approvals.append(parsed_approval)

    if not syntheses:
        return None

    syntheses_by_id = {s.record.id: s for s in syntheses}
    corrections: list[_ParsedCorrection] = []
    for record in audit_records:
        parsed_corr = _parse_correction(record, records_by_id, syntheses)
        if parsed_corr is not None:
            corrections.append(parsed_corr)

    latest_approval = approvals[-1] if approvals else None
    has_reviewer_approval = latest_approval is not None
    reviewer_decision = latest_approval.decision if latest_approval else None

    name_tokens: set[str] = set()
    chosen: str
    rejected: str | None = None
    preference_source: str
    chosen_rec: str
    rejected_rec: str | None = None
    model_confidence: float
    source_event_ids: list[str]

    if corrections:
        correction = corrections[-1]
        if (
            correction.superseded_record is not None
            and correction.superseded_record.event_name == "investigation.synthesis"
        ):
            target_synth = syntheses_by_id.get(correction.superseded_record.id)
        elif correction.superseded_record is not None:
            target_synth = _latest_synth_before(
                syntheses, correction.superseded_record.sequence_no
            ) or _latest_synth_before(syntheses, correction.record.sequence_no)
        else:
            target_synth = _latest_synth_before(syntheses, correction.record.sequence_no)

        if target_synth is None or target_synth.confidence < min_confidence:
            return None

        safe_reason = _sanitize_str(correction.reason_code, name_tokens)
        safe_note = _sanitize_str(correction.note, name_tokens)
        if (
            correction.corrected_recommendation is not None
            and correction.corrected_recommendation != target_synth.recommendation
        ):
            chosen_rec = correction.corrected_recommendation.upper()
            chosen_header = f"Recommendation: {chosen_rec}"
        else:
            chosen_rec = "AUDITOR_OVERRIDE"
            chosen_header = (
                f"Recommendation: AUDITOR_OVERRIDE "
                f"(Supersedes agent {target_synth.recommendation.upper()})"
            )

        chosen = (
            f"{chosen_header}\n"
            f"Auditor Resolution: {safe_note} (Reason Code: {safe_reason})\n"
            f"Evidence Grounding: Verified against ledger correction {correction.record.id}."
        )
        rejected_rec = target_synth.recommendation.upper()
        rejected = _format_synthesis_completion(
            target_synth,
            header="Superseded Agent Assessment",
            name_tokens=name_tokens,
            extra_line="Superseded by auditor ledger correction.",
        )
        preference_source = "auditor_correction"
        model_confidence = target_synth.confidence
        source_event_ids = [target_synth.record.id, correction.record.id]
    else:
        decisive_approvals = [
            a for a in approvals if a.decision in _DECISIVE_APPROVAL_DECISIONS
        ]
        if decisive_approvals:
            approval = decisive_approvals[-1]
            target_synth = _latest_synth_before(syntheses, approval.record.sequence_no)
            if target_synth is None or target_synth.confidence < min_confidence:
                return None

            safe_comment = _sanitize_str(approval.comment, name_tokens)
            safe_guidance = _sanitize_str(approval.guidance or "", name_tokens)
            if approval.decision != target_synth.recommendation:
                chosen_rec = approval.decision.upper()
                chosen_lines = [
                    f"Recommendation: {chosen_rec}",
                    "Reviewer Decision: "
                    + (safe_comment or "Human reviewer overrode initial agent recommendation."),
                ]
                if safe_guidance:
                    chosen_lines.append(f"Reviewer Guidance: {safe_guidance}")
                chosen = "\n".join(chosen_lines)
                rejected_rec = target_synth.recommendation.upper()
                rejected = _format_synthesis_completion(
                    target_synth,
                    header="Overridden Agent Assessment",
                    name_tokens=name_tokens,
                    extra_line="Overridden by human reviewer decision.",
                )
                preference_source = "reviewer_override"
                model_confidence = target_synth.confidence
                source_event_ids = [target_synth.record.id, approval.record.id]
            else:
                if export_type == "dpo":
                    return None
                chosen_rec = target_synth.recommendation.upper()
                chosen = _format_synthesis_completion(
                    target_synth,
                    header="Verified Rationale",
                    name_tokens=name_tokens,
                    extra_line="Confirmed by human reviewer approval.",
                )
                if safe_comment:
                    chosen += f"\nReviewer Confirmation: {safe_comment}"
                if safe_guidance:
                    chosen += f"\nReviewer Guidance: {safe_guidance}"
                preference_source = "reviewer_confirmed_synthesis"
                model_confidence = target_synth.confidence
                source_event_ids = [target_synth.record.id, approval.record.id]
        else:
            revision_pairs: list[tuple[_ParsedSynthesis, _ParsedApproval, _ParsedSynthesis]] = []
            guided_only: list[tuple[_ParsedApproval, _ParsedSynthesis]] = []
            for rev in approvals:
                if rev.decision != "request_revision":
                    continue
                post = next(
                    (s for s in syntheses if s.record.sequence_no > rev.record.sequence_no),
                    None,
                )
                if post is None:
                    continue
                pre = _latest_synth_before(syntheses, rev.record.sequence_no)
                if pre is not None:
                    revision_pairs.append((pre, rev, post))
                else:
                    guided_only.append((rev, post))

            if revision_pairs:
                pre_synth, rev, post_synth = revision_pairs[-1]
                if post_synth.confidence < min_confidence:
                    return None
                safe_comment = _sanitize_str(rev.comment, name_tokens)
                safe_guidance = _sanitize_str(rev.guidance or "", name_tokens)
                chosen_rec = post_synth.recommendation.upper()
                chosen = _format_synthesis_completion(
                    post_synth,
                    header="Revised Synthesis",
                    name_tokens=name_tokens,
                    extra_line="Revised synthesis incorporating reviewer steering guidance.",
                )
                if safe_guidance:
                    chosen += f"\nReviewer Steering Applied: {safe_guidance}"
                rejected_rec = pre_synth.recommendation.upper()
                rejected = _format_synthesis_completion(
                    pre_synth,
                    header="Pre-Revision Assessment",
                    name_tokens=name_tokens,
                    extra_line=safe_comment or "Returned for revision by human reviewer.",
                )
                preference_source = "reviewer_revision"
                model_confidence = post_synth.confidence
                source_event_ids = [pre_synth.record.id, rev.record.id, post_synth.record.id]
            elif guided_only:
                if export_type == "dpo":
                    return None
                rev, post_synth = guided_only[-1]
                if post_synth.confidence < min_confidence:
                    return None
                safe_guidance = _sanitize_str(rev.guidance or "", name_tokens)
                safe_comment = _sanitize_str(rev.comment, name_tokens)
                chosen_rec = post_synth.recommendation.upper()
                chosen = _format_synthesis_completion(
                    post_synth,
                    header="Reviewer-Guided Synthesis",
                    name_tokens=name_tokens,
                    extra_line="Final synthesis incorporating human steering guidance.",
                )
                if safe_guidance:
                    chosen += f"\nReviewer Steering Applied: {safe_guidance}"
                elif safe_comment:
                    chosen += f"\nReviewer Note: {safe_comment}"
                preference_source = "reviewer_guided_synthesis"
                model_confidence = post_synth.confidence
                source_event_ids = [rev.record.id, post_synth.record.id]
            else:
                return None

    prompt = _build_investigation_prompt(dispute, name_tokens)
    # Re-apply scrubbing across all outputs so names discovered late in the
    # prompt/narrative also scrub repeat tokens in chosen, rejected, and metadata.
    prompt = _sanitize_str(prompt, name_tokens)
    chosen = _sanitize_str(chosen, name_tokens)
    if export_type == "dpo" and rejected is not None:
        rejected = _sanitize_str(rejected, name_tokens)
    else:
        rejected = None

    raw_metadata: dict[str, Any] = {
        "has_human_correction": bool(corrections),
        "has_reviewer_approval": has_reviewer_approval,
        "reviewer_decision": reviewer_decision,
        "preference_source": preference_source,
        "chosen_recommendation": chosen_rec,
        "rejected_recommendation": rejected_rec if export_type == "dpo" else None,
        "source_event_ids": source_event_ids,
        "model_confidence": model_confidence,
        "status": inv.status,
        "created_at": inv.created_at.isoformat() if inv.created_at else None,
    }
    safe_metadata = _sanitize_metadata(raw_metadata, name_tokens)

    return _PreferencePair(
        prompt=prompt,
        chosen=chosen,
        rejected=rejected,
        metadata=safe_metadata,
    )


async def export_tuning_dataset(
    session: AsyncSession,
    *,
    export_type: str = "dpo",
    limit: int = 200,
    min_confidence: float = 0.0,
) -> list[TuningExportSample]:
    """Queries completed audit trails and extracts SFT or DPO training pairs.

    Args:
        session: Active database session.
        export_type: "dpo" for {prompt, chosen, rejected} or "sft" for {prompt, chosen}.
        limit: Maximum number of samples to export.
        min_confidence: Minimum model confidence filter.

    Returns:
        List of TuningExportSample items ready for JSON or JSONL serialization.
    """
    normalized_type = export_type.strip().lower()
    if normalized_type not in _VALID_EXPORT_TYPES:
        raise ValueError("export_type must be 'dpo' or 'sft'.")
    if limit <= 0:
        return []

    fetch_limit = max(limit * 5, 500)
    inv_stmt = (
        select(InvestigationRecord)
        .where(InvestigationRecord.status == "completed")
        .order_by(InvestigationRecord.created_at.desc())
        .limit(fetch_limit)
    )
    inv_result = await session.execute(inv_stmt)
    investigations = list(inv_result.scalars().all())

    samples: list[TuningExportSample] = []

    for inv in investigations:
        if len(samples) >= limit:
            break
        if not inv.dispute_id:
            continue

        dispute = await session.get(DisputeRecord, inv.dispute_id)
        if dispute is None:
            continue

        audit_stmt = (
            select(AuditRecord)
            .where(AuditRecord.investigation_id == inv.id)
            .order_by(AuditRecord.sequence_no.asc(), AuditRecord.created_at.asc())
        )
        audit_result = await session.execute(audit_stmt)
        audit_records = list(audit_result.scalars().all())

        pair = _build_preference_pair(
            inv=inv,
            dispute=dispute,
            audit_records=audit_records,
            export_type=normalized_type,
            min_confidence=min_confidence,
        )
        if pair is None:
            continue

        samples.append(
            TuningExportSample(
                id=f"tune_{inv.id[:8]}_{uuid4().hex[:6]}",
                investigation_id=inv.id,
                dispute_id=inv.dispute_id,
                prompt=pair.prompt,
                chosen=pair.chosen,
                rejected=pair.rejected,
                export_type=normalized_type,
                metadata=pair.metadata,
            )
        )

    logger.info("Exported %d tuning samples (type=%s)", len(samples), normalized_type)
    return samples


def serialize_samples_to_jsonl(samples: list[TuningExportSample]) -> str:
    """Converts tuning samples into standard line-delimited JSONL format."""
    lines = [json.dumps(s.model_dump(), ensure_ascii=False) for s in samples]
    return "\n".join(lines) + ("\n" if lines else "")
