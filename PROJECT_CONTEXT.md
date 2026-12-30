# SentinelFlow & SentinelPulse: Full System Context & Technical Architecture

> **Purpose:** This document is a complete, self-contained reference of the SentinelFlow & SentinelPulse platform. You can copy and paste this entire file into any AI model or chatbot for architectural reviews, code auditing, or system design questions.

---

## 1. Executive Overview & Mission

**SentinelFlow** is a local-first portfolio multi-agent AI copilot and real-time intelligence gateway prototype built around deterministic risk/compliance workflows and trust-and-safety patterns (no demonstrated production deployment). It solves two complementary challenges:

1. **SentinelFlow (Asynchronous Complex Reasoning)**: An autonomous AI dispute investigation copilot built on **LangGraph**. It coordinates LLMs, deterministic risk engines, compliance rules, and native human-in-the-loop approval workflows with cryptographic auditability.
2. **SentinelPulse (Real-Time Synchronous Gateway)**: An ultra-low-latency traffic intelligence gateway designed to inspect inbound messaging (SMS/events) for fraud, pumping attacks, and spam toward an architectural **$< 15\text{ ms}$** p95 target using an **ONNX Runtime** CPU model (`0.067 ms p50 / 0.176 ms p95` isolated) and **Redis sorted-set sliding-window velocity counters** *(at `SF-015` 2,000-char and `SF-020` `W=4` + real Docker `redis:7-alpine`, Boundary A internal `_process_single_message()` passes `<15ms`, and Boundary B HTTP `p95` meets `<15ms` on mixed loads through `C=8` [`4.962–11.235 ms`, `666.01 RPS` sustained], whereas worker cold starts [`25.3–50.2 ms`], 100% 2k-char `C=8` [`17.44 ms`], and `C=16` oversubscription [`34.265 ms p95`] exceed `15 ms`—so a universal **end-to-end HTTP `<15ms` target is NOT ESTABLISHED**, and distributed production cloud SLOs remain unvalidated)*.

### Architectural Tenet: 100% Free, Open-Source & Local-First Stack
- **Zero Paid SaaS Dependencies**: No paid LangSmith, Datadog, Snyk, or commercial vendor lock-in.
- **Local/Self-Hosted Execution (No Demonstrated Production Deployment)**: Docker Compose spins up PostgreSQL 16, standalone Redis 7, Backend (FastAPI), Frontend (Next.js 16), Nginx, Prometheus, and Jaeger locally. The repository has **no demonstrated production deployment**; `SF-020` and `SF-021` validated local standalone Docker Redis 7 + `W=4` Uvicorn concurrency (`666.01 RPS` sustained at `C=8`, `11.235ms p95` HTTP) and clean-checkout reproducibility, whereas production Redis deployment, cloud autoscaling, and internet-scale traffic remain **unvalidated**.

---

## 2. High-Level System Architecture

```mermaid
flowchart TD
    Client["Client / User Browser / Webhook Ingress"] --> Nginx["Nginx Reverse Proxy (Port 8080)"]
    
    subgraph "Fast Path: SentinelPulse Gateway (< 15ms Target; Boundary A < 15ms)"
        Nginx -->|POST /v1/classify| FastGateway["Telecom Gateway (FastAPI)"]
        FastGateway -->|1. Sliding Window RTT ~1.5-3.6ms| RedisStore[("Redis Velocity Store<br/>10s / 60s / 1h ZSETs")]
        FastGateway -->|2. Pre-filter ~0.09ms short / ~1.6ms 2k| RegexEngine["Compiled Regex Heuristics"]
        FastGateway -->|3. CPU Inference 0.067ms p50 / 0.176ms p95| ONNX["ONNX Runtime Engine<br/>TF-IDF + Calibrated Classifier"]
        FastGateway -->|4. Decision Policy| Verdict["Verdict Engine<br/>ALLOW | FLAG | BLOCK"]
        Verdict -.->|Drift Monitoring| DriftMon["Data Drift Monitor<br/>(KS-Test & PSI Gauges)"]
    end

    subgraph "Deep Path: SentinelFlow Copilot (LangGraph)"
        Nginx -->|REST & SSE Stream| BackendAPI["SentinelFlow Backend (FastAPI)"]
        BackendAPI --> Auth["JWT / RBAC Middleware<br/>(Investigator, Reviewer, Auditor)"]
        Auth -->|W3C traceparent| Queue["Job Queue (arq + Redis)"]
        Queue --> Worker["Async Background Worker"]
        Worker --> Graph["LangGraph State Machine<br/>(intake -> investigate -> collect -> synthesize -> approval -> finalize)"]
        Graph --> PG[("PostgreSQL 16<br/>Disputes, Investigations, Checkpoints, Audit")]
        Graph --> Broadcaster["InvestigationBroadcaster<br/>(Redis Pub/Sub + Backpressure-Safe SSE Hub)"]
        Broadcaster -->|text/event-stream| Nginx
    end

    subgraph "Frontend Console & Cockpit"
        Nginx --> FE["Next.js 16 (React 19, TypeScript)<br/>Console, Time-Travel Scrubber, Diff View, Telecom Sandbox (/telecom), Auditor Cockpit (/audit)"]
    end
```

---

## 3. Core Subsystems in Detail

### 3.1 LangGraph Multi-Agent Investigation State Machine
The investigation copilot manages autonomous research and synthesis over complex transaction disputes.

- **State Schema (`DisputeState`)**:
  - Strongly typed TypedDict utilizing explicit LangGraph reducers (`operator.add`, `add_messages`).
  - Fields include `evidence`, `analyzer_summaries`, `hypotheses`, `unresolved_questions`, `risk_assessment`, `compliance_findings`, and `timeline_events`.
- **Execution Flow**:
  1. `intake`: Ingests dispute narrative and metadata from PostgreSQL with pre-inference prompt injection guardrails.
  2. `investigate`: LLM agent formulates hypotheses and generates structured `ToolRequest` and `AnalyzerRequest` payloads while streaming live `reasoning_delta` SSE tokens via `ModelGateway.generate_structured`.
  3. `collect`: Concurrently dispatches evidence retrieval tools (`transactions`, `customer`, `device`, `merchant`) and deterministic analyzers (`fraud_pattern`, `device_fingerprint`) via `asyncio.gather` with `session_lock` serializing DB audit writes.
  4. `synthesize`: Deterministic risk scoring engine + synthesis LLM produces recommendation report (with live `reasoning_delta` streaming).
  5. `approval`: Native LangGraph `interrupt()`. Halts execution if risk exceeds policy threshold, persisting `approval_required` into `InvestigationRecord` via `persist_graph_state()`.
  6. `Human-in-the-Loop Revision Loop`: Reviewers can approve, deny, or select `request_revision` with steering guidance. Bounded to a maximum of 3 revision cycles (`MAX_REVISION_CYCLES = 3`) to prevent infinite execution loops.
  7. `finalize`: Closes dispute, writes terminal audit records, and updates database records.
- **Persistence & Distributed Tracing**:
  - Environment-aware checkpointer (`MemorySaver` in dev, `AsyncPostgresSaver` in prod) indexed by `thread_id`, coupled with `persist_graph_state()` so browser refreshes (`F5`) cold-hydrate mid-run evidence, hypotheses, and timeline events.
  - W3C `traceparent` / `tracestate` context is injected when enqueueing `arq` jobs in FastAPI and extracted by the worker (`run_investigation_job` / `run_resume_investigation_job`), linking HTTP ingress spans and background LangGraph node spans into a single distributed trace in Jaeger.

### 3.2 SentinelPulse High-Throughput Gateway
Local `SF-020` multi-worker benchmarking (`W=4` Uvicorn OS workers + real standalone Docker `redis:7-alpine`) measured **`666.01 RPS` sustained** at `C=8` (`11.235 ms p95` HTTP, `0` errors), replacing historical single-loop ~73-char microbenchmarks; distributed production-scale cloud load and multi-node Redis Cluster remain **unvalidated in production**.

- **Inference Pipeline**:
  - Input: `{ sender, recipient, message, carrier, ip_address }`.
  - Step 1: 14 linear-time regex rules + `RULE:HOMOGLYPH_OBFUSCATION` (`evaluate_heuristics()`, `p95 ~ 0.09 ms` short SMS, `1.63 ms` pooled 2,000-char, `AI-18` `< 15 ms` ReDoS guard verified).
  - Step 2: Standalone Redis (`redis:7-alpine`) sliding-window velocity aggregation tracking messages sent in the last 10s, 60s, and 1h via pipelined `ZSET` commands in a single network roundtrip (`0.50–2.54 ms` warmed Docker Redis RTT in `SF-020`, `1.5–3.6 ms` at 2k chars; multi-node production Redis Cluster remains future scope with `{sender_hash}` vs. separate IP/domain/prefix slot tags).
  - Step 3: Lightweight classification model exported to **ONNX Runtime (CPU)** (`0.067 ms p50 / 0.176 ms p95` isolated `session.run()`, `~1.03 ms` wrapper p95 at 2,000 chars). Because cold starts (`25.3–50.2 ms`), sustained 100% 2k-char `C=8` (`17.44 ms p95`), and `C=16` oversubscription (`34.265 ms p95`) exceed `15 ms`, a universal end-to-end HTTP `< 15 ms` target (Boundary B) is **NOT ESTABLISHED**.
  - Composite Verdict: Evaluates combined risk signals to return `ALLOW`, `FLAG`, or `BLOCK` with execution latency tracking.
  - PII & HMAC Pseudonymization: `redact_sms_pii()` redacts sensitive patterns prior to logging/escalation, and `TELECOM_HMAC_KEY_ID` / `TELECOM_HMAC_SECRET` derive 128-bit versioned pseudonyms (key/key-ID rotation requires coordinated operational handling; no automatic rotation or mismatch detection is implemented).
- **Degraded-Mode & Circuit Breakers (`SF-017` / `SF-020`)**:
  - `RedisVelocityStore` trips a 30s local deque fallback on Redis errors/timeouts (`socket_timeout=0.050s`, `socket_connect_timeout=0.100s` per `SF-020` real-Redis timeout hardening); while ONNX remains valid (`ml_signal_status == "valid"`), low-risk 2FA/OTP messages continue returning `ALLOW`.
  - When ONNX ML signals are `"invalid"`, `"unavailable"`, or `"degraded"` (`_circuit_open` or runtime exception), `onnx_probability` is `None` (`ml_signal_valid=False`) and `DEGRADED_REVIEW_FLOOR = 0.40` (`FLAG`) applies across `/v1/classify` (including OTP-like traffic—no `ALLOW` bypass exists in degraded ML), while `H >= 0.80` or `V >= 0.75` still escalates to `BLOCK`.

### 3.3 Cryptographic Audit Ledger, PII Governance & Protocol Access
- **Tamper-Evident SHA-256 Ledger**:
  - Every agent action, prompt, reasoning trace, tool output, and human approval is cryptographically chained (`sequence_no`, `prev_hash`, `row_hash`), with corrections appended via `POST /audit/notes`.
  - Concurrent writes are serialized via per-investigation `asyncio.Lock` to eliminate race conditions and hash-tree forking.
- **Boundary-Enforced PII & Secret Sanitization ([`docs/pii_protection_policy.md`](docs/pii_protection_policy.md))**:
  - Centralized regex/heuristic and structured schema scrubbing (`trace_safety.py`) guards external LLM prompts, `AuditRecord` metadata (`sanitize_for_audit_storage`), `arq` queue payloads, structured JSON logging, OpenTelemetry spans (`SanitizingSpanExporter`), and telecom logs (`redact_sms_pii`, 64-case synthetic corpus: `41 TP / 3 FN / 20 TN / 0 FP`).
  - **Storage Distinctions & Limitations**: `AuditRecord` metadata is sanitized before DB persistence, whereas optional Fernet-encrypted `AuditArtifactRecord` strips secrets (`redact_secrets`) only and **may still contain PII** (encryption is not redaction), original `DisputeRecord` intake rows remain plaintext in PostgreSQL, database-level encryption at rest and automated retention/deletion are not implemented, and deterministic detection is not 100%-recall or GDPR-certified.
- **Protocol & Diagnostic Boundaries**:
  - Diagnostic/demo routes (`/health`, `/ready`, `/health/telemetry`, `/disputes/reset`, `/telecom/*`, `/metrics`) are unauthenticated (with credential/PII-sanitized responses), whereas Remote MCP endpoints (`/api/v1/mcp/sse`, `/api/v1/mcp/messages`) enforce bearer/JWT RBAC (`Role.AUDITOR` excluded from `submit_review`).

### 3.4 MLOps & Real-Time Drift Monitoring
- **Data Drift (Kolmogorov-Smirnov Test)**:
  - Continuously evaluates incoming message length and token distributions against training baseline distributions ($p$-value threshold $0.05$).
- **Concept Drift (Population Stability Index - PSI)**:
  - Evaluates live model prediction score deciles against baseline distribution.
  - $\text{PSI} < 0.10$ (Stable), $0.10 \le \text{PSI} < 0.25$ (Moderate drift alert), $\text{PSI} \ge 0.25$ (Critical drift triggering retraining).
- **Telemetry**: Prometheus `/metrics` endpoint exports drift gauges (`telecom_drift_psi`, `telecom_drift_ks_pvalue`), request counts, fraud rate, and p50/p95/p99 latency histograms.

### 3.5 Full-Stack Frontend, Explainable AI Workbench & Auditor Cockpit
- **Next.js 16 App Router**: Strict TypeScript, 100% arrow function adoption, zero promise chains (full `try/catch` blocks), and route-level `loading.tsx` / `not-found.tsx` boundaries.
- **Real-Time Streaming & Cold Hydration**: Custom SSE parser with bounded exponential reconnect backoff (`500ms * 2^attempt`), live `reasoning_delta` token streaming, and full state cold-hydration on page refresh.
- **Explainable AI Workbench (`/disputes/[disputeId]`)**:
  - **Time-Travel State Scrubber (`TimeTravelScrubber.tsx`)**: Scrub through arbitrary historical event steps (`0..N-1`) in `<0.03ms` (`deriveConsoleStateAtStep`), with keyboard shortcuts (`[`, `]`, `L`) and deep-linkable URL query synchronization (`?step=`).
  - **Iteration & Revision Diff Inspector (`InvestigationDiffPanel.tsx`)**: Computes semantic diffs between agent iterations (`?diff=1`) with attribution badges (`[AI Investigator]`, `[Human Reviewer Steering]`, `[Deterministic Engine]`), hypothesis confidence shifts, and newly collected evidence IDs.
  - **Sticky Evidence Provenance Highlighting**: Clicking any citation pill in `AnalyzerPanel` or `AgentReasoningPanel` pins the citation (`?evidence=`), highlights the matching card in `EvidencePanel`, and smoothly scrolls it into view.
- **Telecom Intelligence Console (`/telecom`)**:
  - Live SSE traffic feed, throughput/latency percentile cards, KS/PSI drift gauges, and the interactive `TelecomClassifySandbox` (`POST /v1/classify`).
- **Auditor Dashboard (`/audit`)**:
  - Live cryptographic integrity verification badge (`verifyAuditIntegrity`).
  - Searchable, filterable audit event ledger table.
  - Side-by-side prompt and reasoning trace inspector.
  - Append-only auditor note modal (annotates errors without breaking the historical hash chain).
  - Development role switcher (`Investigator`, `Reviewer`, `Auditor`).

---

## 4. 7-Stage CI/CD Pipeline & Quality Gates

The project enforces a strict 7-stage automated verification pipeline:

| Stage | Name | Key Tools & Rules | Verification Metric |
| :---: | :--- | :--- | :--- |
| **1** | **Security & Supply Chain** | `gitleaks` (zero secret leaks), `trivy` (filesystem/container SCA), `pip-audit`, `pnpm audit`, `security_compliance_scan.py` | 11/11 automated local/CI security scanner checks passed (`ops/security_compliance_scan.py`; not an external OWASP/CWE certification) |
| **2** | **Static Analysis & Guardrails** | `ruff check --select S`, `bandit`, `mypy app` (strict mode across 82 files), `eslint 10` + `sonarjs`, `check-rules.js` (AST guardrails) | 0 type errors, 0 linter warnings, 100% arrow function & try/catch compliance |
| **3** | **Deterministic Testing & Bounded Checks** | `pytest --cov=app --cov-fail-under=80`, `node --test`, Playwright E2E/visual, `test-a11y-aaa.mjs`, `verify_manifest.py` | **307 passing backend tests** in the current working tree (**293** at the frozen `SF-027` manifest snapshot, **80%+ coverage floor**; `verify_manifest.py --require-git` verifies 13 pinned artifact digests while default mode skips historical baseline checks cleanly on shallow clones); **39 tracked frontend unit tests** in `HEAD 846f7ae` (**43** with working-tree `audit.test.js`, **49** locally including 6 local-only Learning Hub tests); `test-a11y-aaa.mjs` reported `0` violations strictly on tested routes/states (`1440×900` & `375×812`, `light`/`dark`, configured automated rules only—not a full-app WCAG AAA certification or manual audit) |
| **4** | **API Contract Drift Gate** | `openapi.json` $\leftrightarrow$ `generate-types.js` $\leftrightarrow$ `api.generated.ts` verified via `git diff --exit-code` | 0 contract drift |
| **5** | **AI Eval-Driven Development** | `app.evals.run` benchmark evaluating 8 synthetic golden cases across decision, grounding, risk calibration, and PII sanitization | 100% decision/grounding/PII pass in deterministic `heuristic_baseline` mode (`OPENAI_API_KEY` unset; `EvalSuiteReport` & `/health` distinguish `live_llm`, `configured_unverified`, `mixed_fallback`, `heuristic_fallback`, and `heuristic_baseline`) |
| **6** | **Sandbox Container Smoke** | `docker compose up -d --build --wait`, live `/v1/classify` transaction smoke test, traffic simulator run, `down -v` | End-to-end container stack passes in clean isolated environment |
| **7** | **Automated PR Scorecards** | `$GITHUB_STEP_SUMMARY` publishing OWASP compliance matrix and AI evaluation benchmark results on PR runs | Verified on every commit and PR |

---

## 5. Technology Stack Summary

| Layer | Technologies |
| :--- | :--- |
| **Backend** | Python 3.12+, FastAPI, LangGraph, LangChain Core, Pydantic v2, SQLAlchemy 2.0 (asyncio), Alembic, arq |
| **Machine Learning** | ONNX Runtime (CPU AVX-512), Scikit-learn, SciPy (KS-test), NumPy |
| **Data Stores** | PostgreSQL 16 (pgvector-ready), Standalone Redis 7 (`redis:7-alpine` ZSET sliding windows, `arq` job queue, pub/sub) |
| **Frontend** | Next.js 16 (App Router), React 19, TypeScript 5.9, Tailwind CSS, Lucide Icons |
| **Security & Auditing**| Cryptographic SHA-256 hash chains, Fernet symmetric encryption, Gitleaks, Bandit, Trivy, SonarJS |
| **Telemetry & Observability**| OpenTelemetry (OTel SDK + W3C TraceContext), Prometheus metrics exporter, Jaeger distributed tracing |
| **Infrastructure** | Docker multi-stage builds, Docker Compose, Nginx reverse proxy |

---

## 6. Key File & Directory Map

```text
sentinelflow/
├── backend/
│   ├── app/
│   │   ├── agents/          # Investigator and Synthesizer LLM agents (with live astream delta callbacks)
│   │   ├── api/             # FastAPI routers (/disputes, /approvals, /telecom, /health, /evals)
│   │   ├── db/              # SQLAlchemy models (Dispute, Investigation, Audit, Artifact)
│   │   ├── evals/           # AI evaluation benchmark dataset, scorers, runner
│   │   ├── graph/           # LangGraph StateGraph, nodes, pure reducers, routing, prompts
│   │   ├── schemas/         # Pydantic v2 validation contracts
│   │   ├── services/        # Deterministic risk engine, audit ledger, broadcaster, model gateway, trace safety
│   │   ├── telecom/         # ONNX inference engine, Redis velocity store, drift monitor
│   │   ├── tools/           # Evidence collection tools (transactions, customer, device, merchant)
│   │   └── main.py          # FastAPI lifespan, middleware onion, CORS
│   └── pyproject.toml       # Dependencies, ruff, mypy, bandit, pytest-cov configurations
├── frontend/
│   ├── app/                 # Next.js 16 App Router pages (disputes/[id], telecom, audit, auth, loading/not-found)
│   ├── components/          # Console, TimeTravelScrubber, InvestigationDiffPanel, RiskPanel, AgentReasoningPanel, telecom/
│   ├── hooks/               # useSentinelAgent hook managing SSE stream, time-travel, and console state
│   ├── lib/                 # Typed API client, SSE stream parser, deterministic state derivation, generated API schemas
│   └── scripts/             # AST check-rules.js, generate-types.js
├── ops/
│   ├── nginx/default.conf   # Nginx reverse proxy, buffering disable for SSE, rate limiting
│   └── security_compliance_scan.py # 11/11 OWASP Top 10 & CWE automated scanner
├── OVERVIEW.md              # 7-stage CI/CD pipeline matrix, test coverage, and architectural FAQ
├── SYSTEM_DESIGN.md         # Telecom ML gateway 1k -> 100k RPS scaling, ONNX vs LLM trade-offs
├── README.md                # Project setup, local development, and zero-cost stack guidelines
└── docker-compose.yml       # Local stack orchestration (PostgreSQL, Redis, Backend, Frontend, Nginx)
```

---

## 7. Common Technical & Interview Inquiries

### Q: Why ONNX Runtime on CPU instead of a larger Transformer on GPU for the gateway?
At gateway ingress, telecom architectures target sub-15ms p95 response times. As an illustrative capacity comparison, an 8-core CPU node running compiled linear ONNX targets high throughput (>12,000 raw short-SMS inferences/sec projection at `0.067 ms p50 / 0.176 ms p95` isolated latency and low CPU compute cost; projected capacity not measured in CI), whereas a 12-layer Transformer on GPU typically bottlenecks at lower throughput with higher tail latency and GPU cost. *(Measured local status: `evaluate_heuristics()`, Boundary A internal `_process_single_message()`, and `SF-020` `W=4` mixed-load HTTP `C=1..C=8` [`4.962–11.235 ms p95`, `666.01 RPS`] pass `<15ms` against real Docker `redis:7-alpine`, whereas cold starts [`25.3–50.2 ms`], 100% 2k-char `C=8` [`17.44 ms p95`], and `C=16` oversubscription [`34.265 ms p95`] exceed `15 ms`—so a universal **end-to-end HTTP `<15ms` guarantee (Boundary B) is NOT ESTABLISHED**, and distributed production traffic remains unvalidated.)*

### Q: How is state maintained safely across human approval pauses in LangGraph?
When the risk engine flags a dispute for human oversight, LangGraph executes `interrupt()`. The state is serialized and persisted to PostgreSQL by `AsyncPostgresSaver` keyed by `thread_id`, and `persist_graph_state()` writes the mid-run snapshot and `approval_required` timeline event to `InvestigationRecord`. The HTTP worker returns immediately. When a reviewer submits their decision via `POST /investigations/{id}/resume`, the graph resumes from its exact checkpoint using `Command(resume=...)`.

### Q: How do you prevent tampering in AI audit trails?
Every audit record seals all 8 canonical ledger fields into an append-only SHA-256 hash chain (`compute_row_hash` in `services/audit.py`), linking `prev_hash` across sequence numbers:
$$\text{RowHash} = \text{SHA256}(\text{canonical\_json}(\text{investigation\_id},\ \text{dispute\_id},\ \text{sequence\_no},\ \text{prev\_hash},\ \text{actor\_id},\ \text{actor\_role},\ \text{event\_name},\ \text{payload}))$$
Modifying any row invalidates all subsequent hashes. An auditor verification endpoint validates the entire chain from genesis ($0$) to head in real time.
