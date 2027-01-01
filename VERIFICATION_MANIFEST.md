# SentinelFlow & SentinelPulse Verification Manifest (`SF-001`–`SF-022` / Working Tree `SF-024`–`SF-029`)

> **Authority & Snapshot Provenance:** This file is the single canonical verification and reproduction index for SentinelFlow and SentinelPulse, replacing the retired November 6, 2026 `dfdaaf64` audit snapshot archived read-only in [`docs/archive/2026-11-06-dfdaaf64/`](docs/archive/2026-11-06-dfdaaf64/).
> - **Historical Audit Baseline Commit:** `846f7ae78e8eff35640a177a5b5a9cb021b491e5` (`846f7ae`, `milestone(SF-019..SF-022): audit generalization, validate local Redis runtime, harden readiness, and gate Class C`)
> - **Baseline vs. Current `HEAD` Provenance:** `VERIFICATION_MANIFEST.md`, retired root pointers (`AUDIT_REPORT.md`, `AUDIT_MANIFEST.md`), `docs/archive/2026-11-06-dfdaaf64/`, and Table 3B's 5 remediation artifacts originated as working-tree work relative to historical baseline `846f7ae`. Table 3A records frozen `SF-018`–`SF-020` artifacts committed at `846f7ae`; Table 3B preserves immutable historical provenance relative to `846f7ae`, while `verify_manifest.py` dynamically computes current Git `HEAD` status (`committed_head_match`, `modified_vs_head`, `untracked`, or `missing`) so committing these artifacts across `SF-024`–`SF-029` does not invalidate the manifest.
> - **Automated Parity & Git `HEAD` Check:** Enforced via [`verify_manifest.py`](sentinelflow/backend/app/telecom/verify_manifest.py) and [`test_verification_manifest_sha256_digests_match_committed_artifacts`](sentinelflow/backend/app/tests/test_telecom_eval_suite.py).

---

## 1. Executive Verification Summary & Honest Scope Limits

- **Active Frozen ML Artifact (`SF-018` committed in `HEAD 846f7ae`, retained unchanged under `SF-019`):**
  - Model: `sentinelflow/backend/app/telecom/models/sms_fraud_model.onnx` (`198,496` bytes / `193.84 KB`, SHA-256 `824c6c2c254791205184efadd8f0b2dc43f22e7222b411e75c2b99c340a9604b`).
  - Pooled Nested 5-Fold OOF (`N=703`, `G=56` semantic families, `oof_predictions.json`): `ROC-AUC = 0.9563` (cluster 95% CI `[0.8657, 0.9960]`), `PR-AUC = 0.8763`, `Brier = 0.0676`, `ECE = 0.0906`, `F1 = 0.7964`; `macro_bank_2way ROC-AUC = 0.9321`. Composite Tier-2 (`tau=0.75`): `TPR = 73.75%`, `FPR = 2.39%`, `PPV@1% = 23.73%`. Provisional candidate `tau=0.85`: `TPR = 57.50%`, `FPR = 0.00%` (descriptive row Wilson upper `0.70% -> 29.14%` PPV at `0.5%`).
  - Internal `Dev/Val Benchmark (N=400, Class B, benchmark_predictions_400.json)` — previously inspected during development (**not** an external OOD holdout): `ROC-AUC = 0.9959`, `PR-AUC = 0.9960`, `Brier = 0.0380`, `ECE = 0.0965`, `Raw P>=0.50 F1 = 0.9574`; Tier-1 (`>=0.40`) Recall `100.00%` / Precision `95.24%` / FPR `5.00%`; Tier-2 (`>=0.75`) Precision `100.00%` / Recall `90.00%` / FPR `0.00%`; `400/400` ONNX vs. sklearn verdict parity (`max_prob_abs_diff = 1.15e-07`).
  - **External Class C Holdout Status:** **`UNAVAILABLE / BLOCKED`** (`SF-010`, `SF-011`, `SF-022`; `uci_sms_spam_secondary.json` is quarantined strictly for commercial spam domain-transfer checks, never fraud holdout validation; `Class D` live carrier traffic = `0` records).
- **Local Runtime & Concurrency (`SF-020` committed in `HEAD 846f7ae`; working-tree boundary audit in `docs/latency_boundary_audit.md`):**
  - Isolated ONNX `session.run()`: `0.067 ms p50 / 0.176 ms p95 / 0.278 ms p99`.
  - Local Windows host + `W=4` Uvicorn OS workers + standalone Docker `redis:7-alpine` (`7.4.11`): `666.01 RPS` sustained (`N=1,000, C=8`), `11.235 ms p95` HTTP (`4.962–11.235 ms` across `C=1..C=8` mixed load, `0/4` degraded workers). Exceeds `15 ms` on worker cold starts (`25.3–50.2 ms`), 100% 2,000-char `C=8` load (`17.44 ms p95`), and `C=16` CPU oversubscription (`34.265 ms p95`). Distributed production cloud SLOs, production deployment, and live carrier SLA remain unvalidated.
- **Automated Verification Test Counts (Explicitly Scoped):**
  - Backend Pytest Suite (current working tree): `293` collected backend tests (`0` failures at last verification; `uv run pytest -q` re-verifies all tests on disk).
  - Frontend Unit Suite (`node --experimental-strip-types --test`): `39` tests across the 9 test files tracked in `HEAD 846f7ae`, `43` including working-tree `tests/audit.test.js`, and `49` locally when local-only `tests/learn-i18n.test.js` (`6` tests, excluded via `.git/info/exclude`) is present.
  - AI Eval Benchmark (`app.evals.run`, heuristic baseline mode when `OPENAI_API_KEY` is unset): `8` golden cases (`EVAL-001`..`EVAL-008`, steered checks evaluated only over `2/2` steered cases; heuristic mode injects sanitized reviewer guidance verbatim rather than measuring live LLM instruction following).

---

## 2. Claim-to-Artifact Matrix (`SF-001`–`SF-022` & Working Tree `SF-024`–`SF-029`)

| Scope | Evidence-Backed Claim | Repository File Paths & SHA-256 Refs | Runnable Verification Command | Expected Result / Verified Property | Material Limitations |
|---|---|---|---|---|---|
| **SF-001–SF-004** | Group-isolated training/calibration, continuous gated composite scoring, `skl2onnx` `<1e-6` parity, artifact SHA-256 tamper rejection, `NaN`/circuit-breaker fail-open | `sentinelflow/backend/app/telecom/onnx_engine.py`, `sentinelflow/backend/app/telecom/train_onnx_model.py`, `sentinelflow/backend/app/telecom/evaluate_model.py`, `sentinelflow/backend/app/telecom/models/sms_fraud_model.onnx` (`824c6c2c...`), `sentinelflow/backend/app/telecom/ml_metrics.json` (`f3ae07cf...`), `sentinelflow/backend/app/telecom/benchmark_predictions_400.json` (`f7bb0b9b...`) | `cd sentinelflow/backend && uv run pytest app/tests/test_telecom_eval_suite.py app/tests/test_telecom_gateway.py -k "not verification_manifest" -v` | Confirms `400/400` verdict parity (`1.15e-07` max prob diff), `NaN`/tamper rejection, and gateway circuit-breaker behavior without mutating frozen model weights. | Tests verify frozen artifacts and scoring logic against internal Class B (`N=400`); does **not** re-run full model training or constitute an external OOD holdout. |
| **SF-005–SF-007** | Hardened extortion lookaheads, URL-free 2FA rules (`Sample 93`), and 3-tier family impersonation heuristics (`0.55`/`0.75`) | `sentinelflow/backend/app/telecom/onnx_engine.py`, `sentinelflow/backend/app/tests/telecom_adversarial_fixtures.py`, `sentinelflow/backend/app/tests/test_telecom_adversarial_hardening.py`, `docs/heuristic_security_audit.md` | `cd sentinelflow/backend && uv run pytest app/tests/test_telecom_adversarial_hardening.py -v` | All adversarial paraphrase/impersonation/2FA test cases pass within bounded heuristic rules. | Evaluates finite authored fixtures; cannot guarantee recall against unseen real-world smishing templates. |
| **SF-008–SF-013** | 56-family `dataset_inventory.json` (`cf2c992e...`), pooled OOF `oof_predictions.json` (`96dbbf31...`), Class C quarantine block, Bayes PPV bounds, 24-char Cyrillic homoglyph & linear-time ReDoS rules (`14` rules + `RULE:HOMOGLYPH_OBFUSCATION`) | `sentinelflow/backend/app/telecom/dataset_quarantine.py`, `sentinelflow/backend/app/telecom/build_quarantine_artifacts.py`, `sentinelflow/backend/app/telecom/dataset_inventory.json`, `sentinelflow/backend/app/telecom/oof_predictions.json`, `sentinelflow/backend/app/telecom/datasets/uci_sms_spam_secondary.json`, `sentinelflow/backend/app/telecom/datasets/external_source_assessment.json` | `cd sentinelflow/backend && uv run python -m app.telecom.build_quarantine_artifacts --verify --offline` | Verifies frozen ONNX/train/dev-val checksums and offline quarantine artifact digests (`uci_canonical_content_sha256`), confirming zero Class C qualification. | Offline `--verify --offline` validates pinned local quarantine bytes (`reconstruction_verified=false`); full upstream download/rebuild requires network access to pinned UCI/IMC25 URLs. |
| **SF-014–SF-018** | Single-thread ORT pinning (`intra_op=1, inter_op=1`), 128-bit versioned HMAC keys, `redact_sms_pii`, `2,000`-char ReDoS guard, Boundary A vs. Boundary B latency measurements, `DEGRADED_REVIEW_FLOOR` | `sentinelflow/backend/app/telecom/velocity_store.py`, `sentinelflow/backend/app/services/trace_safety.py`, `sentinelflow/backend/app/telecom/onnx_engine.py`, `sentinelflow/backend/scripts/audit_latency_boundaries.py`, `docs/latency_boundary_audit.md`, `docs/latency_boundary_audit_results.json` (`dfefa37e...`, working tree) | `cd sentinelflow/backend && uv run pytest app/tests/test_trace_safety.py app/tests/test_telecom_gateway.py -v` | Enforces production HMAC fail-closed checks, PII redaction patterns, ORT threading options, and Boundary A vs. B contract invariants. | `audit_latency_boundaries.py`, `docs/latency_boundary_audit.md`, and `docs/latency_boundary_audit_results.json` are working-tree files added after `HEAD 846f7ae`; historical measurements reflect local hardware only. |
| **SF-019–SF-022** | Unseen-family no-change retention of `SF-018`, local Docker `redis:7-alpine` + `W=4` Uvicorn runtime validation (`666.01 RPS`, `11.235 ms p95`), clean-checkout readiness/smoke gates, Class C external audit blocked | `sentinelflow/backend/app/telecom/sf019_generalization_comparison.json` (`cb090610...`), `sentinelflow/backend/app/telecom/sf020_runtime_benchmark.json` (`4fdab1fc...`), `sentinelflow/backend/app/telecom/datasets/sf022_qualification_ledger.json` (`7d57c404...`), `sentinelflow/backend/app/api/health.py`, `sentinelflow/ops/demo_readiness.py`, `sentinelflow/ops/smoke_test.py`, `docs/sf019_unseen_family_generalization_report.md`, `docs/sf020_production_runtime_validation.md`, `docs/sf021_clean_checkout_readiness.md`, `docs/sf022_external_dataset_qualification_report.md` | `cd sentinelflow/backend && uv run pytest app/tests/test_health_readiness.py app/tests/test_telecom_eval_suite.py -k "health or ready or redis or sf019 or sf020 or sf022 or documentation_metric" -v` | Verifies readiness/liveness failure & recovery, doc-metric synchronization against committed `sf019`/`sf020` JSONs, and Class C `REJECTED` Phase 1 qualification ledger. | Live `W=4` Docker Redis load test (`sf020_runtime_benchmark.json`) is a historical local benchmark (`666.01 RPS`); cold starts (`25.3–50.2 ms`) & `C=16` (`34.265 ms`) exceed `15 ms`. Phase 1 Class C audit remains blocked (`0` external fraud datasets). |
| **SF-024–SF-029 (Working Tree)** | Audit ledger DPO/SFT export & write-time sanitization + semantic pair ordering, MCP RBAC/effective-role attribution, cold-boot ONNX degradation, isolated warmup telemetry, and canonical manifest verification | `VERIFICATION_MANIFEST.md`, `AUDIT_REPORT.md`, `AUDIT_MANIFEST.md`, `docs/archive/2026-11-06-dfdaaf64/*`, `sentinelflow/backend/app/telecom/verify_manifest.py`, `sentinelflow/backend/app/services/{audit,tuning_export,trace_safety}.py`, `sentinelflow/backend/app/api/{mcp,telecom}.py`, `sentinelflow/backend/app/telecom/telecom_metrics.py`, `sentinelflow/frontend/app/audit/page.tsx`, `sentinelflow/frontend/components/telecom/TelecomTelemetryCards.tsx` | `cd sentinelflow/backend && uv run python -m app.telecom.verify_manifest && uv run pytest -q` | Verifies manifest SHA-256 parity against disk + Git `HEAD 846f7ae`, audit chain & export PII/semantic tests, MCP RBAC, cold-boot/warmup isolation, and full backend test suite. | Entire `SF-024`–`SF-029` remediation delta currently resides in the local uncommitted working tree relative to `HEAD 846f7ae` (not yet committed/pushed). |

---

## 3. Cryptographic SHA-256 Artifact Registry

### 3A. Frozen Baseline Artifacts Committed at Historical Baseline `846f7ae78e8eff35640a177a5b5a9cb021b491e5`

Every artifact below is frozen (`SF-018`–`SF-020`), committed at `846f7ae`, and verified byte-for-byte against BOTH the checked-out LF file on disk and current Git `HEAD`:

| Artifact Path | Size (Bytes) | SHA-256 | Baseline Provenance (vs. 846f7ae) |
|---|---:|---|---|
| `sentinelflow/backend/app/telecom/models/sms_fraud_model.onnx` | 198496 | `824c6c2c254791205184efadd8f0b2dc43f22e7222b411e75c2b99c340a9604b` | Committed at 846f7ae |
| `sentinelflow/backend/app/telecom/models/sms_fraud_metadata.json` | 2015406 | `5ee03cfef5895092b44766b8b32edc8e194e5a9a146b57a2674f8e90cefbad45` | Committed at 846f7ae |
| `sentinelflow/backend/app/telecom/ml_metrics.json` | 656816 | `f3ae07cfbae159a0c22641ab3b00af457d9f7f6cac67a002ca25e4856abfedd9` | Committed at 846f7ae |
| `sentinelflow/backend/app/telecom/benchmark_predictions_400.json` | 240769 | `f7bb0b9b8f5996a2b01338f9e2edae456db4d8d98e3fbc6f155d372693233bf7` | Committed at 846f7ae |
| `sentinelflow/backend/app/telecom/oof_predictions.json` | 223671 | `96dbbf312aeb35cc3d6813faba1b123ca207328cc1361b736a89bc31fbfefc1d` | Committed at 846f7ae |
| `sentinelflow/backend/app/telecom/dataset_inventory.json` | 13001 | `cf2c992e19344e5fe36a23ccda83fa559ee5b63ff863aab2a2814b03a2cc5289` | Committed at 846f7ae |
| `sentinelflow/backend/app/telecom/sf019_generalization_comparison.json` | 79206 | `cb0906108de2a60e0293c6f832170168be069d6f859f223d271228c1ebad91b5` | Committed at 846f7ae |
| `sentinelflow/backend/app/telecom/sf020_runtime_benchmark.json` | 11211 | `4fdab1fccbfd46af7a219d8af4b3f9bd67a312466aa2099ac7ef49be465b299f` | Committed at 846f7ae |

### 3B. Remediation Artifacts Relative to Historical Baseline `846f7ae78e8eff35640a177a5b5a9cb021b491e5`

The 5 files below were modified or untracked relative to the historical audit baseline `846f7ae` (with LF bytes on disk). Their fixed SHA-256 digests are verified against checked-out disk files, their historical provenance relative to `846f7ae` is preserved below, and `verify_manifest.py` computes current Git `HEAD` inclusion dynamically (`committed_head_match`, `modified_vs_head`, `untracked`, or `missing`):

| Artifact Path | Size (Bytes) | SHA-256 | Baseline Provenance (vs. 846f7ae) |
|---|---:|---|---|
| `sentinelflow/backend/app/telecom/datasets/sf022_qualification_ledger.json` | 7139 | `7d57c404a667e7b49971bf921261055b320c0339de6b501b10b412a79870868b` | Modified vs 846f7ae (baseline SHA 525bed0ba57996c597d91902180b63937b8abce0714c5a5da1b4a98d707a39c3) |
| `docs/latency_boundary_audit_results.json` | 232894 | `dfefa37edfef572cc65fc24732308a4c829a12d5f990dfa3f807ca07e9b03589` | Untracked at 846f7ae |
| `sentinelflow/backend/app/evals/eval_report_latest.json` | 7748 | `955028800faefe4b69b3528841deb9294d5846dd508a9f2d41f812e4cc31acfc` | Modified vs 846f7ae (baseline SHA b3430624dee9326045e75fbd295192279655158d73a1bdb30efea693266a84e) |
| `sentinelflow/frontend/public/llms.txt` | 4500 | `4551c1607fb895fc1bbbcd34b69bc00ca4347978ba74d58a8429a80dcc43c666` | Modified vs 846f7ae (baseline SHA b9094a06ee08dcba1b97181af604d8d2bbe261ef6ea24ccbbb7b4c3717c9fac5) |
| `sentinelflow/frontend/public/llms-full.txt` | 9780 | `e3146817cec70c20e581b227d79cf32fd0fd7e00698f19132672305cb206aa31` | Modified vs 846f7ae (baseline SHA 4e9c357adf5936d41fef9f59d81193503d5e764c31e30edb3572e8a76826d810) |

---

## 4. Verification & Reproduction Commands (Scoped Honestly)

```bash
# 1. Read-only Canonical Manifest, Historical Baseline & Dynamic Git HEAD Verification
#    Verifies all 13 disk digests, checks the 8 pinned SF-018..SF-020 artifacts against Git HEAD,
#    verifies Table 3B provenance vs. baseline 846f7ae while dynamically reporting current HEAD inclusion,
#    and asserts retired root audit docs/ZIP state.
cd sentinelflow/backend && uv run python -m app.telecom.verify_manifest --require-git

# 2. Focused Manifest, Doc-Mirror, Quarantine & Historical Artifact Consistency Checks (Read-Only)
cd sentinelflow/backend && uv run pytest app/tests/test_telecom_eval_suite.py -k "verification_manifest or documentation_metric or sf019 or sf020 or sf022" -v && uv run python -m app.telecom.build_quarantine_artifacts --verify --offline

# 3. Full Backend Verification Suite & Static/Security Checks (Read-Only on Committed Files)
cd sentinelflow/backend && uv run pytest -q && uv run ruff check app && uv run bandit -c pyproject.toml -x app/tests -r app -q

# 4. Read-Only AI Eval Regression Suite (Warning: `uv run python -m app.evals.run` overwrites eval_report_latest.json
#    and defaults to heuristic_fallback when OPENAI_API_KEY is unset)
cd sentinelflow/backend && uv run pytest app/tests/test_evals.py -v

# 5. Frontend Static Guardrails, Unit Tests & Production Build
#    (Note: `node scripts/generate-types.js` regenerates contract files; `node scripts/pre-push-verify.mjs` runs Axe AAA + Playwright E2E)
cd sentinelflow/frontend && node scripts/check-rules.js && node node_modules/typescript/bin/tsc --noEmit && pnpm test && pnpm build
```

**Explicit Non-Reproducible / External Claims (Cannot Be Reproduced Standalone Offline):**
- **Frozen `SF-018` model retraining & synthetic dataset acquisition:** Manifest checks verify frozen model/prediction hashes rather than regenerating `sms_fraud_model.onnx` from raw upstream corpora (`reconstruction_verified=false` under `--verify --offline`).
- **External Class C Fraud Holdout:** `UNAVAILABLE / BLOCKED` (`SF-010`, `SF-011`, `SF-022`). No command in this repository creates or validates an external OOD fraud holdout.
- **Production Cloud SLO / Multi-Worker Redis Topology:** `sf020_runtime_benchmark.json` (`666.01 RPS`) and `docs/latency_boundary_audit_results.json` were measured locally against standalone Docker `redis:7-alpine`; running pytest offline uses mocked/circuit-breaker Redis checks unless a live Redis service is running.
- **Live OpenAI Model Evals:** Running `app.evals.run` without `OPENAI_API_KEY` runs in deterministic `heuristic_fallback` mode and mutates `eval_report_latest.json`.
