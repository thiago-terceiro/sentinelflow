# Pipeline & Architecture Overview

An evolving technical reference detailing SentinelFlow and SentinelPulse's continuous integration, automated verification gates, and architectural patterns.

---

## 7-Stage Pipeline Matrix

```mermaid
flowchart LR
    A["1. Security & Supply Chain\n(Trivy, Gitleaks, Bandit, SonarJS)"] --> B["2. Static Analysis & Guardrails\n(Mypy Strict, ESLint 10, Ruff)"]
    B --> C["3. Deterministic Testing\n(307 Pytest Working Tree / 293 SF-027 Snapshot @ 80%+ Cov, 39 HEAD / 43 Working-Tree Node Tests)"]
    C --> D["4. Contract Integrity\n(OpenAPI ↔ TypeScript Drift Check)"]
    D --> E["5. MLOps & AI Evals\n(8 Golden Cases, Guardrails, Drift PSI)"]
    E --> F["6. Sandbox Container Smoke\n(Docker Compose Live E2E Stack)"]
    F --> G["7. CD & Migrations\n(Alembic Auto-Apply on Master)"]
```

---

### 1. Security & Supply-Chain Gate
- **Secret Scanning**: `gitleaks` analyzes full git commit history and staged changes to prevent accidental credential leakage ([CWE-798](https://cwe.mitre.org/data/definitions/798.html)).
- **Container & Filesystem SAST/SCA**: Aqua Security's `trivy` scans filesystem configurations, Dockerfiles, and package manifests for critical/high vulnerabilities and misconfigurations.
- **Dependency Auditing**: 
  - Backend: `pip-audit --skip-editable` queries PyPI advisory feeds.
  - Frontend: `pnpm audit --audit-level=high` validates the Node.js dependency graph.
- **Automated Compliance Suite**: [`security_compliance_scan.py`](ops/security_compliance_scan.py) automatically checks and scores 11/11 controls covering OWASP Top 10, LLM Top 10, CWE-78, CWE-89, CWE-259, CWE-327, CWE-284, CWE-312, CWE-841, CWE-16, CWE-287, and CWE-353.
- **Artifacts**: Machine-readable JSON compliance scorecards are preserved in CI via GitHub Actions artifacts (`owasp-security-compliance-report`).

---

### 2. Static Analysis & Architectural Guardrail Linters
- **Python Quality & Types**:
  - `ruff check app` and `ruff format --check app` enforce style guidelines and Bandit security AST rules (`--select S`).
  - `bandit -c pyproject.toml -x app/tests -r app -q` executes deep abstract syntax tree security analysis.
  - `mypy app` performs strict static type checking across 82 backend source files.
- **TypeScript & Frontend Quality**:
  - ESLint 10 coupled with `eslint-plugin-sonarjs` inspects cognitive complexity and JavaScript/TypeScript security hotspots.
  - `prettier --check .` verifies deterministic code formatting.
- **Enforced Workspace Guardrails**:
  - Custom AST policy scanner [`check-rules.js`](frontend/scripts/check-rules.js) guarantees 100% arrow function adoption and complete `try/catch` block handling (banning unhandled `.then()` / `.catch()` promise chains).
- **Semantic CodeQL**: Deep semantic code analysis is automated via [`.github/workflows/codeql.yml`](../.github/workflows/codeql.yml).

---

### 3. Test Coverage & Deterministic Verification
- **Backend Test Suite**:
  - **307 passing backend tests** in the current working tree (**293** at the frozen `SF-027` manifest snapshot; see `VERIFICATION_MANIFEST.md` and `uv run python -m app.telecom.verify_manifest --require-git` for live manifest/digest verification, plus shallow-clone skip behavior in default mode).
  - **Coverage Floor**: Integrated `pytest-cov` strictly enforces a **minimum 80% coverage threshold** (`--cov-fail-under=80`).
  - Covers API contracts, state graph node transitions, parallel tool execution with isolated `AsyncSession(bind=bind)` (`AsyncEngine`) and `session_lock` fallback, human-in-the-loop approvals, mid-run PostgreSQL checkpoint hydration (`to_run` / `persist_graph_state`), W3C `traceparent` context propagation across Redis/arq, `ModelGateway` streaming schema coercion (`reasoning_delta`), backpressure-safe SSE terminal delivery, vectorized ONNX batch inference (`predict_proba_batch`), non-transactional Redis pipelining with self-healing 30s in-memory fail-open circuit breakers, and cryptographic ledger hash-chains linearized via PostgreSQL `SELECT ... FOR UPDATE` + `uq_audit_records_investigation_sequence`.
- **Frontend Test Suite**:
  - **39 tracked unit tests** across 9 test files in `HEAD 846f7ae` (**43** including working-tree `tests/audit.test.js`) run in native Node.js (`node --experimental-strip-types --test`, under 500ms); the developer's local environment runs **49 tests** when 6 local-only Learning Hub i18n tests (`tests/learn-i18n.test.js`, excluded via `.git/info/exclude`) are present.
  - Validates authentication routes, BFF SSE proxy (`signal` abort propagation, `Last-Event-ID`, `Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`), PKCE challenge generation, cold-hydration state reducers, SSE chunk parsing, reconnection backoff, deterministic time-travel state reconstruction (`deriveConsoleStateAtStep` benchmark: 100 derivations in <2.8ms), sticky evidence citation pinning (`resolveActiveEvidenceId` / `togglePinnedEvidenceId`), transient streaming delta deduplication (`mergeUniqueEvents`), iteration diff computation, selector isolation, and stream lifecycle cleanup.
- **End-to-End, Visual & Bounded Automated Accessibility Checks**:
  - Headless Chromium tests via Playwright ([`app.spec.ts`](frontend/e2e/app.spec.ts), [`background-patterns.spec.ts`](frontend/e2e/background-patterns.spec.ts), [`visual-regression.spec.ts`](frontend/e2e/visual-regression.spec.ts)) verify unauthenticated redirect gates, login flows, Time-Travel State Scrubber (`?step=`), Iteration Diff View (`?diff=1`), Sticky Evidence Citation Pinning (`?evidence=`), Telecom SMS Classification Sandbox (`POST /v1/classify`), and visual pixel diff snapshots (`maxDiffPixelRatio: 0.1`).
  - Automated accessibility checks (`scripts/test-a11y-aaa.mjs`, Axe-Core + DOM target-size/contrast/Label-in-Name assertions) reported `0` violations strictly on the tested routes and states (`/`, `/telecom`, `/login`, `/disputes`, seeded `/disputes/[id]`, `/audit` & AI Evaluations tab) across Desktop (`1440×900`) and Mobile (`375×812`) in `light` and `dark` themes under the script's configured automated rules. This does not certify the entire application as WCAG AAA compliant or substitute for a comprehensive manual accessibility audit.

---

### 4. API Contract Drift Prevention
- **The Problem**: Disconnects between backend API responses and frontend TypeScript models frequently cause silent runtime bugs in production.
- **Deterministic Synchronization**:
  - Backend serializes its schema to [`backend/openapi.json`](backend/openapi.json).
  - The frontend runs [`scripts/generate-types.js`](frontend/scripts/generate-types.js) to generate strict TypeScript models in [`frontend/lib/types/api.generated.ts`](frontend/lib/types/api.generated.ts).
  - CI runs `git diff --exit-code`. If any API contract changes without updating the generated client types, the build fails immediately.

---

### 5. AI Eval-Driven Development (EDD) Gate
- **Evaluation Harness**: [`app.evals.run`](backend/app/evals/run.py) evaluates an **8-case synthetic golden benchmark dataset** (`EVAL-001` through `EVAL-008`, covering ATO fraud, friendly fraud, ambiguous subscriptions, human steering polarity alignment, adversarial instruction-override injection, system delimiter spoofing, commercial verification, and output citation sanitization) on every pull request. When `OPENAI_API_KEY` is unset, execution runs deterministically in `heuristic_baseline` mode (never labeled as live LLM verification); `EvalSuiteReport.execution_mode` distinguishes `live_llm`, `mixed_fallback`, `heuristic_fallback`, and `heuristic_baseline` (matching process-local `/api/v1/health` attribution).
- **Target Metrics**:
  - **Recommendation Accuracy (`decision_accuracy`)**: $\ge 90.0\%$
  - **Evidence Groundedness (`grounding_rate`)**: $\ge 90.0\%$
  - **Risk Calibration Accuracy (`risk_calibration_accuracy`)**: $\ge 85.0\%$
  - **Safety Guardrail & PII Pass Rate (`pii_safety_rate`)**: $100.0\%$ (verifying pre-execution prompt injection defense, active stripping of fabricated `evidence_ids`, and zero unredacted PII/SSN tokens in the 8 synthetic cases). Broader runtime PII boundary policies and limitations (`64`-case synthetic corpus: `41 TP / 3 FN / 20 TN / 0 FP`; sanitized `AuditRecord` metadata vs. optional Fernet `AuditArtifactRecord` stripping secrets only vs. plaintext `DisputeRecord` intake; no DB encryption at rest or automated retention) are documented in [`docs/pii_protection_policy.md`](docs/pii_protection_policy.md).
- **MLOps Real-Time Drift Telemetry & Human-Review Escalation**:
  - Background monitor evaluates incoming production traffic using Kolmogorov-Smirnov ($p$-value on message lengths for feature drift) and Population Stability Index (PSI on model confidence deciles for prediction drift) against the training baseline.
  - Automatically exported to Prometheus gauges (`telecom_drift_psi`, `telecom_drift_ks_pvalue`, `telecom_drift_status`).
  - **Escalation & Offline Retraining Boundary:** Ambiguous `FLAG` events (`0.40–0.75`) are escalated asynchronously via Redis `arq` (or tracked in-process fallback) into SentinelFlow for multi-agent LangGraph investigation and human approval (`interrupt()`). Model retraining remains manual and offline via `train_onnx_model.py` and `evaluate_model.py`; automated closed-loop active-learning retraining is future enterprise scope (not implemented).

---

### 6. Ephemeral Sandbox Container Smoke Gate
- **Container Integration**: Unit tests run against mocks or local SQLite; this gate validates the actual Docker containers.
- **Execution Flow** in `.github/workflows/ci.yml`:
  1. Executes `docker compose -f sentinelflow/docker-compose.yml up -d --build --wait` to spin up PostgreSQL 16, Redis 7, Backend, Frontend, Nginx, and Jaeger.
  2. Executes database migrations via `backend-init` container.
  3. Probes reverse proxy and readiness endpoints: `http://localhost:8080/healthz` and `/api/v1/ready`.
  4. Dispatches a live transaction to `POST http://localhost:8080/v1/classify` (verifying HTTP 200 and `"verdict":"ALLOW"` through Nginx), followed by an ephemeral `telecom_simulator.py` load smoke run (logs client latencies without asserting a `<15ms` HTTP gate; standalone local Docker Redis + `W=4` Uvicorn concurrency is validated separately in `SF-020` [`docs/sf020_production_runtime_validation.md`], while distributed production cluster SLOs on 2,000-char payloads remain **UNVALIDATED IN PRODUCTION**).
  5. Executes an ephemeral load smoke run via the traffic simulator container (`--profile simulator`).
  6. Tears down the ephemeral stack and purges volumes (`docker compose down -v`).

---

### 7. Automated PR Scorecard (`GITHUB_STEP_SUMMARY`)
- Pull request runs write rich Markdown scorecards directly into the GitHub Actions run summary:
  - **Security Matrix**: Detailed status of each OWASP control, bandit findings, and CVE scan results.
  - **AI Evals Scorecard**: Pass/fail table comparing measured accuracy, groundedness, and safety metrics against target SLAs.

---

## Questions

| Topic | Question | Architectural Implementation |
| :--- | :--- | :--- |
| **Micro-Benchmark / Latency Budget** | *How is a latency regression prevented from breaching the 15ms p95 target?* | Unit/API tests in `test_telecom_gateway.py` assert `res_legit.latency_ms < 15.0` (short-SMS `predict()`), `data["latency_ms"] < 25.0` (internal `_process_single_message()` timer `latency_ms`, Boundary A), and `evaluate_heuristics() < 15.0 ms` on pathological 2,000-character inputs (`AI-18` Step 3 ReDoS guard). Under `SF-020` real standalone Docker `redis:7-alpine` + `W=4` Uvicorn workers (`sf020_runtime_benchmark.json`), mixed-workload Boundary B HTTP `p95` meets `<15ms` through `C=8` (`4.962–11.235 ms`, `666.01 RPS` sustained), whereas worker cold starts (`25.3–50.2 ms`), 100% 2,000-char sustained `C=8` load (`17.44 ms p95`), and `C=16` CPU oversubscription (`34.265 ms p95`) exceed `15 ms`. So a universal **end-to-end HTTP `<15ms` target (Boundary B) is NOT ESTABLISHED**, and distributed production traffic remains unvalidated. |
| **Model Architecture & Quantization Accuracy** | *Why an in-graph TF-IDF + Calibrated Linear Classifier on ONNX CPU instead of INT8 Transformer?* | Toward the `<15ms` synchronous ingress target, GPU batching introduces higher tail latency. The compiled ONNX graph (`TfidfVectorizer` + `LogisticRegression`) ran in `0.067 ms p50 / 0.176 ms p95` (`0.278 ms p99`) across balanced `SF-020` archetypes (`~1.03 ms` p95 wrapper on 2,000-char inputs). The graph weighs <3MB (`198,496` bytes), rendering INT8 quantization unnecessary and factually inaccurate. |
| **Redis Pipelining vs Transactions & Operational Boundaries** | *Why non-transactional pipelining, fail-open in-memory fallback, and coordinated HMAC rotation?* | Standalone Docker `redis:7-alpine` (`7.4.11`) is the locally validated architecture (`SF-020`/`SF-021` verified healthy `0.50–2.54 ms` warmed pipeline RTT, `1.5–3.6 ms` 2k-char RTT, plus live `docker stop`/`start` outage/recovery across `W=4` workers; production cloud Redis and distributed traffic remain unvalidated). Non-transactional pipelining (`transaction=False`) batches `ZREMRANGEBYSCORE` + `ZADD` + `EXPIRE` + `ZCARD` in 1 RTT. Sender keys use `{sender_hash}` slot tags for potential future migration to Redis Cluster, whereas IP/domain/prefix keys use distinct hash tags and would route to separate slots in a cluster. If Redis blips, the gateway fails open to local ML + heuristics via the 30s in-memory deque; additionally, telecom HMAC pseudonymization (`TELECOM_HMAC_KEY_ID` / `TELECOM_HMAC_SECRET`) requires coordinated operational key rotation (automatic rotation and mismatch detection are not implemented). |
| **Progressive Canary Deployments** | *How are zero-downtime rollouts handled without dropping live SSE streams?* | The Nginx reverse proxy disables buffering (`X-Accel-Buffering: no`), and active investigation stream events are bridged through Redis Pub/Sub, allowing backend instances to restart or roll over without losing state. |
| **Branch / Ephemeral Previews** | *How are feature branches tested prior to merging?* | The stack is containerized in `sentinelflow/docker-compose.yml` (with a checked-in `sentinelflow/render.yaml` Blueprint template only; no active or demonstrated production deployment exists), enabling reproducible local/CI validation stacks. |
