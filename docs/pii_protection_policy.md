# SentinelFlow PII & Secrets Protection Policy

> SentinelFlow implements defense-in-depth PII minimization and redaction across defined persistence, telemetry, and AI-provider boundaries. Detection uses structured-field controls and deterministic/local detection methods. Coverage is evaluated using synthetic test corpora, and residual detection limitations remain.

*Scope Note*: SentinelFlow is a local portfolio project. Nothing in this document should be read as claiming production deployment, external certification, or complete recall over arbitrary unstructured inputs.

---

## 1. Centralized Data Classification & Handling Policy

| Category | Examples | Required Handling | Placeholder / Control |
| :--- | :--- | :--- | :--- |
| **Direct identifiers** | Person names, email addresses, phone numbers | Redact at audit storage, telemetry, external AI egress, tuning export, and telecom feed/escalation | `[REDACTED_NAME]`, `[REDACTED_EMAIL]`, `[REDACTED_PHONE]`, or `_mask_phone()` |
| **Physical location** | Street addresses (US & common EU/UK), apt/unit, PO Boxes, ZIP/postal codes | Redact at audit storage, telemetry, external AI egress, and tuning export | `[REDACTED_ADDRESS]` |
| **Government identifiers** | SSNs, national IDs, tax IDs, TIN/ITIN | Redact at audit storage, telemetry, external AI egress, tuning export, and SMS escalation boundaries | `[REDACTED_SSN]`, `[REDACTED_NATIONAL_ID]` |
| **Financial identifiers** | Card numbers (plain, spaced, hyphenated, dot-separated, masked), IBANs, bank account & routing numbers | Redact across all defined protection boundaries (keep 4-digit evidence `card_last4` operational metadata only where explicitly structured) | `[REDACTED_CARDLIKE]`, `[REDACTED_IBAN]`, `[REDACTED_ACCOUNT]` |
| **Authentication secrets** | API keys (`sk-`, `pk-`, `AKIA`, `ghp_`, `AIza`, `xoxb-`), Bearer/Basic tokens, passwords, cookies, JWTs, PEM private keys, credentialed DB/HTTP URLs | Strip immediately across **all** boundaries including `POST /disputes` intake, encrypted raw-artifact storage, logs, OpenTelemetry spans/URLs, health endpoints, and AI provider errors | `[REDACTED_API_KEY]`, `[REDACTED_SECRET]`, `[REDACTED_JWT]`, `[REDACTED_PRIVATE_KEY]`, `[REDACTED_CREDENTIALS]` |
| **Personal dates** | Dates of birth (`DOB: ...`, `Date of birth: ...`, `Born YYYY-MM-DD`, `DD Mon YYYY`) | Redact at audit storage, telemetry, external AI egress, and tuning export while preserving non-DOB operational dates | `[REDACTED_DOB]` |
| **User-provided sensitive text** | Dispute narratives, investigation notes, correction notes/reason codes, reviewer comments/guidance | Scrub secrets at intake; apply full narrative PII + secret sanitization prior to immutable ledger persistence, Redis queue serialization, tuning export, and external AI transmission | Narrative context pipeline (`sanitize_narrative_pii`) |
| **Internal operational identifiers** | `case_code`, `investigation_id`, `dispute_id`, `merchant_id`, `evidence_id`, `transaction_id`, `trace_id`, `span_id` (plus `customer_id` / `tel_<key_id>_<hmac>`) | Retain operational IDs (`case_code`, `investigation_id`, `merchant_id`, etc.) to preserve fraud-investigation traceability; replace `customer_id` with `[REDACTED_CUSTOMER_ID]` at external LLM and DPO/SFT export boundaries; derive telecom `customer_id` and Redis velocity keys using domain-separated 128-bit keyed HMAC-SHA256 | Preserved operational allowlist; `[REDACTED_CUSTOMER_ID]` on egress/export |
| **Indirect identifiers** | Combinations of merchant/city/tenure/device telemetry | Avoid sending unnecessary context to external LLMs; scrub location/date-of-birth cues from narratives while retaining aggregate risk signals (`tenure_years`, `geo_distance_km`, `velocity_24h`) required for fraud scoring | Context minimization |
| **Synthetic test data & fraud signals** | `@example.test`, `4111-1111-1111-1111`, `$4,899.00`, `American Express`, `VELOCITY:BURST_10S`, `error 50012` | Never use real customer PII in tests/evals; preserve legitimate merchant names, currency figures, rule signals, and error codes | Hard-negative allowlist (`_NON_NAME_TERMS`, `_PRESERVED_OPERATIONAL_KEYS`) |

---

## 2. Protection Architecture & Design Rationale

Centralized in `sentinelflow/backend/app/services/trace_safety.py`, SentinelFlow layers three complementary local mechanisms without adding external network dependencies or heavyweight ML inference dependencies:

1. **Dedicated Secret Scrubbing (`redact_secrets`, `strip_secrets_from_value`, `sanitize_url_for_telemetry`)**:
   Runs pattern- and field-key-based credential stripping (PEM blocks, Bearer/Basic auth headers, Cookie/Set-Cookie headers, credentialed URLs, `password`/`secret`/`token`/`api_key` key-value assignments, provider keys, and JWTs) independently of narrative PII rules so secrets are stripped even where source case data is retained.
2. **Structured-Field Controls (`sanitize_structured_payload`)**:
   Enforces explicit schema/key policies per `ProtectionContext` (`"telemetry"`, `"audit_storage"`, `"external_llm"`, `"export"`), overriding known PII/secret keys regardless of string shape while protecting allowlisted operational IDs and numerical fraud metrics.
3. **Deterministic Local Free-Text Detection (`sanitize_narrative_pii`)**:
   Applies compiled regexes with fast pre-check short-circuits (keeping synchronous telecom classification overhead low), Unicode space/zero-width normalization, address/postal/national-ID/DOB/account rules, multi-pass coordinated name matching, and domain lexicon filtering (`_NON_NAME_TERMS`).

**Why this architecture**: Presidio, external PII APIs, and standalone NER models were rejected because they introduce heavy runtime dependencies, offline/network risks, non-deterministic latencies incompatible with the telecom path, and unnecessary microservice overhead for a single-repo portfolio application.

---

## 3. Sanitization Boundaries vs. Legitimate Raw Retention

### Where Sanitization Occurs
- **Audit Event Metadata & Payloads (`app/services/audit.py`)**: `create_audit_correction()` and `record_audit_event()` sanitize `AuditRecord` payloads and event metadata via `sanitize_for_audit_storage()` *before* computing `compute_row_hash()` and committing rows. (Separate encrypted `AuditArtifactRecord` entries strip secrets only and are not PII-redacted; see below.)
- **External AI Egress & Fallback (`app/services/model_gateway.py`, `app/agents/investigator.py`, `app/agents/synthesizer.py`, `app/graph/nodes.py`)**: Prompts, dispute/evidence/analyzer context, reviewer guidance, tool error strings, and streamed `on_delta` chunks pass through `sanitize_structured_payload(..., context="external_llm")` / `sanitize_for_external_llm()` and `customer_id` masking before outbound `ChatOpenAI` requests and in heuristic fallback paths. Provider exceptions are scrubbed via `_sanitize_provider_error()`.
- **Observability (`app/logging.py`, `app/telemetry.py`, `app/errors.py`)**: `JsonFormatter` scrubs log messages, extra attributes, and formatted exception tracebacks; `SanitizingSpanExporter` and `record_safe_exception` strip PII, secrets, URL credentials, and query parameters from exported OpenTelemetry spans; `FastAPIInstrumentor` configures header sanitization; `/health/telemetry` strips credentials from endpoint URLs and errors; Prometheus metrics export only low-cardinality `verdict` and `status` labels.
- **Background Queues & DPO/SFT Exports (`app/services/investigations.py`, `app/api/approvals.py`, `app/api/mcp.py`, `app/services/tuning_export.py`)**: Reviewer comments/guidance are scrubbed before `schedule_resume` Redis/Arq queueing; DPO/SFT export re-scrubs prompt/chosen/rejected/metadata and masks `customer_id`.
- **Telecom Ingress & Velocity Store (`app/api/telecom.py`, `app/telecom/velocity_store.py`)**: `sender`/`recipient` are masked on feeds and escalations; `carrier` and `message` pass through `redact_sms_pii()`; Redis sliding-window velocity keys use 128-bit domain-separated keyed HMAC-SHA256 (`TELECOM_HMAC_SECRET` + `TELECOM_HMAC_KEY_ID`, fail-closed in production when unconfigured or left on non-prod defaults).

### Where Raw Data Legitimately Exists (and Controls)
- **Original Dispute Records & Evidence in Plaintext Database Storage (`DisputeRecord` & `InvestigationRecord`)**: Authorized reviewers/admins (`Role.REVIEWER | Role.ADMIN`) create case records via `POST /api/v1/disputes` containing original dispute narratives, titles, attributes, and `customer_id` needed to display the source claim and investigate fraud. Secrets are stripped at intake via `redact_secrets()` and `strip_secrets_from_value()`, and `DisputeCreateRequest` enforces `max_length` constraints (`case_code <= 32`, `narrative <= 10000`), but original dispute data and derived dispute/investigation evidence remain in **plaintext database storage** (no database-level encryption at rest). Full narrative redaction is applied when data enters LangGraph prompts, immutable `AuditRecord` metadata/payloads, Redis queues, telemetry, or exports.
- **Encrypted Audit Artifacts (`AuditArtifactRecord`) — Not PII-Redacted**: When `AUDIT_ARTIFACT_ENCRYPTION_KEY` is configured, raw prompt, output, and reasoning strings have only authentication secrets stripped via `redact_secrets()` before Fernet encryption for `Role.AUDITOR | Role.ADMIN` forensic read access (with reads logged to the audit chain). **Encryption is not redaction or sanitization**: encrypted `AuditArtifactRecord` payloads may still contain unredacted PII (for example, PII echoed in model outputs or passed prior to redaction). When `AUDIT_ARTIFACT_ENCRYPTION_KEY` is unconfigured, raw artifacts are not persisted.

---

## 4. Retention, Detection Limitations & False-Positive Trade-Offs

- **Retention & Key Lifecycle**: SentinelFlow has **no automated retention or TTL purge job** for SQLite/PostgreSQL tables (`disputes`, `investigations`, append-only `audit_records`, `audit_artifacts`, or LangGraph checkpointer tables). Telecom Redis velocity ZSETs expire automatically (15s / 90s / 3600s); keyed HMAC pseudonyms support rotation via `TELECOM_HMAC_KEY_ID`, though records generated under the same key version remain linkable (pseudonymous, not anonymous).
- **Database Storage & Endpoint Access Limitations**: There is **no database-level encryption-at-rest implementation** for SQLite or PostgreSQL tables beyond application-layer Fernet encryption of `AuditArtifactRecord`. In addition, diagnostic and demo routes (`/api/v1/health`, `/api/v1/ready`, `/api/v1/health/telemetry`, `/api/v1/disputes/reset`, `/api/v1/telecom/*`, and `/metrics`) currently remain **unauthenticated**; their responses are sanitized against secret/PII leakage, but caller authentication is not enforced on those endpoints.
- **Detection Limitations**: Regex/lexicon detection cannot reliably catch unprefixed lowercase names or single-word names in arbitrary prose, non-Latin script names, bare postal-code-like 5-digit numbers inside mixed prose without contextual cues (intentionally excluded to avoid corrupting numeric error/reference IDs like `error 50012`), arbitrary international address formats outside supported US/EU/UK patterns, or novel unstructured credential formats.
- **False-Positive Risks & Trade-Offs**: Ambiguous standalone numbers and capitalized multi-word merchant/domain phrases explicitly listed in `_NON_NAME_TERMS` are preserved to avoid corrupting fraud signals (`American Express`, `Delta Airlines`, `$4,899.00`, `error 50012`, operational dates). However, **capitalized multi-word merchant or brand names not present in `_NON_NAME_TERMS` carry a false-positive over-redaction risk**, particularly when placed after delimiters/colons or immediately adjacent to existing `[REDACTED_*]` placeholders.

---

## 5. Synthetic Evaluation Methodology & Measured Results

Measured locally via `evaluate_synthetic_corpus()` in `sentinelflow/backend/app/tests/test_pii_protection.py` across **64 independent synthetic test cases** (**44 PII/secret-positive** including 3 intentionally hard unsupported edge cases to avoid test overfitting, and **20 PII-negative** hard operational/fraud/technical texts). *These measurements reflect behavior on the synthetic evaluation corpus only and do not represent real-world production accuracy.*

| Metric / Category | Measured Result |
| :--- | :--- |
| Total cases | 64 (44 positive, 20 negative) |
| True Positives (TP) / False Negatives (FN) | 41 TP / 3 FN |
| True Negatives (TN) / False Positives (FP) | 20 TN / 0 FP |
| Precision / Recall (synthetic corpus) | **1.0000** precision / **0.9318** recall |
| `secrets` | 8 / 8 (0 FN) |
| `direct_identifiers` | 9 / 11 (2 FN: unprefixed lowercase prose name, single-word name) |
| `physical_location` | 8 / 9 (1 FN: bare unprefixed 5-digit number in prose) |
| `government_ids` | 4 / 4 (0 FN) |
| `financial_identifiers` | 8 / 8 (0 FN) |
| `personal_dates` | 4 / 4 (0 FN) |
| `hard_negatives` | 20 / 20 preserved (0 FP) |
