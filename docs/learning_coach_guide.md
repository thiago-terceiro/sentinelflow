# SentinelPulse Learning Coach: Guide & Workflow Manual

This guide explains how to invoke and work with the `sentinelpulse-learning-coach` Antigravity Skill to explore, learn, evaluate, and maintain SentinelPulse as new tickets land.

---

## 1. Skill Overview

The `sentinelpulse-learning-coach` is an applied ML engineering mentor built directly into Antigravity for SentinelPulse. It bridges the gap between senior software engineering and applied ML by grounding every statistical concept, evaluation metric, and architecture trade-off in the actual working codebase.

### Locations
- **Skill definition**: `.agents/skills/sentinelpulse-learning-coach/SKILL.md`
- **Frontend Learning Hub (Local-Only)**: `sentinelflow/frontend/app/learn/page.tsx`
- **ML Training & ONNX Export**: `sentinelflow/backend/app/telecom/train_onnx_model.py`
- **ML Evaluation Suite**: `sentinelflow/backend/app/telecom/evaluate_model.py`
- **Canonical 400-Row Parity Artifact**: `sentinelflow/backend/app/telecom/benchmark_predictions_400.json`
- **Engineering Decisions Journal**: `docs/engineering_decisions_journal.md`

---

## 2. How to Invoke the Skill

You can ask Antigravity in plain language whenever you finish a ticket, investigate a failure, or want to learn a concept:

### A. Turning Completed Tickets into Lessons
- *"We just finished SF-023 — inspect the commit and add the lesson + engineering decision entry to the Learning Hub."*
- *"Sync the Learning Hub with our latest ml_metrics.json and git commits."*

### B. Learning ML & Systems Concepts
- *"Why does a 100% precision score on Dev/Val N=400 collapse under 0.5% carrier fraud prevalence?"*
- *"Why were all 8+12 public SMS datasets rejected as our Class C primary holdout?"*
- *"How does detect_and_normalize_cyrillic_homoglyphs catch mixed-script spoofing without breaking natural Cyrillic?"*
- *"Explain Boundary A (9.13ms p95 @ 2k real Redis) vs Boundary B (7.91–17.44ms @ W=4 up to C=8; 19.8–21.8ms @ W=1) in audit_latency_boundaries.py and bench_telecom_classify_2000.py."*

### C. Running & Interpreting ML Evaluations
- *"Verify the quarantined dataset ledgers offline (`build_quarantine_artifacts --verify --offline`) and explain Class A–D."*
- *"Run the ML evaluation suite and inspect threshold_and_base_rate_analysis + perturbation_robustness."*
- *"Compare Class A, Class B (H=0.55), and Class C (H=0.75) in the SF-007 family impersonation policy."*

---

## 3. The 8-Part Concept Pedagogy

Whenever the coach explains an ML concept, it follows an 8-part template:
1. **What is it?** (Plain language explanation)
2. **Why does it exist?** (The problem it solves)
3. **How does it work?** (Mechanics and equations with all variables defined)
4. **How does SentinelPulse use it?** (Exact files, classes, and lines of code)
5. **Concrete SMS Fraud Example** (Real comparison with telecom data)
6. **Trade-offs and Limitations** (Failure modes, alternatives, edge cases)
7. **What should an ML engineer know?** (Practical skills and diagnostic instincts)
8. **Practical Hands-on Exercise** (Runnable terminal command or calculation)

---

## 4. The 30-Step Learning Curriculum

| Step | Module | Difficulty | Focus |
|:---:|---|:---:|---|
| 1 | SentinelPulse Architecture & Request Lifecycle | `FOUNDATIONS` | Fast ingress, ONNX CPU inference, Boundary A/B latency, fallback |
| 2 | Binary Classification Fundamentals | `FOUNDATIONS` | Features, labels, decision boundaries, 0 vs 1 |
| 3 | Text Vectorization & Logistic Regression | `FOUNDATIONS` | TF-IDF (`token_pattern`, `max_features=2500`), N-grams, sigmoid |
| 4 | Dataset Hygiene & Dev/Val Provenance | `MID-LEVEL` | Class A–D taxonomy, quarantined Class C block, OOF CV vs Dev/Val |
| 5 | Data Leakage & Grouped Validation | `MID-LEVEL` | Exact-string vs template-family vs semantic leakage (`StratifiedGroupKFold`) |
| 6 | Confusion Matrix Anatomy | `FOUNDATIONS` | TP, FP, TN, FN, Accuracy, Error types |
| 7 | Precision, Recall & Operational Trade-offs | `MID-LEVEL` | Specificity, FPR, FNR, F1-Score |
| 8 | ROC-AUC vs. PR-AUC Under Imbalance | `MID-LEVEL` | Threshold independence, precision-recall dynamics |
| 9 | Probability Calibration & Platt Scaling | `MID-LEVEL` | In-graph sigmoid fitting, Brier score (`0.0380` Dev/Val / `0.0676` OOF), 10-bin ECE (`0.0965` Dev/Val / `0.0906` OOF) |
| 10 | Operational Threshold Engineering | `SENIOR` | Dual-tier routing (Tier 1 Escalation vs Tier 2 Wire Drop) |
| 11 | Heuristic & ML Gated Blending | `SENIOR` | Monotonic non-decreasing bounds, continuous gating, $H=0.65$ proof |
| 12 | Component Ablation Studies | `SENIOR` | Isolating ML vs Heuristics vs Velocity contributions |
| 13 | Diagnostic Error Analysis | `SENIOR` | How Sample 93 (`SF-006`) & Sample 184 (`SF-005`) hit 0 Tier 2 FP + residual Tier 1 errors |
| 14 | Distribution Shift & Drift Monitoring | `SENIOR` | Kolmogorov-Smirnov test, Population Stability Index (PSI) |
| 15 | Low-Latency CPU Inference & Benchmarking | `STAFF/ADVANCED` | ONNX Runtime, AVX-512, ASGI vs HTTP Boundary A/B honesty |
| 16 | ONNX Graph Patching & Numerical Parity | `SENIOR` | `skl2onnx` dead-bigram + `1+ln(tf)` fixes, idempotency, 12 edge cases (`SF-002`) |
| 17 | Deterministic Export, SHA-256 & Env Locking | `SENIOR` | `PYTHONHASHSEED` invariance, runtime SHA-256 verification (`SF-003`), `uv.lock`, Docker locale |
| 18 | Defensive Scoring Boundaries & Degraded Matrix | `SENIOR` | `_clamp_unit_signal` (`NaN`/`±inf`), 4-decimal rounding boundaries, dead-Redis fail-open (`SF-004`) |
| 19 | ReDoS-Safe Heuristics & Cross-Artifact Invariants | `SENIOR` | Flat `O(N)` extortion lookaheads (`SF-005`), NFKC/zero-width normalization, atomic artifact publish & delta checks (`SF-005B`) |
| 20 | Structural Cohort Diversity & 3-Tier Policy Design | `SENIOR` | Broadening URL-free OTP cohorts (`SF-006`) & 3-tier family impersonation policy `H=0.55/0.75` (`SF-007`) |
| 21 | Dataset Inventory, Zero-Leakage OOF & Cluster CIs | `SENIOR` | `56` families (`703` samples), nested inner-split TF-IDF, 10-bin ECE, Wilson vs cluster bootstrap & macro sensitivity (`SF-008`, `SF-009`) |
| 22 | External Holdout Governance, Confounding & Power | `SENIOR` | Class C qualification 7 gates (`UNAVAILABLE_BLOCKED`), `UCI #228` secondary quarantine, LF determinism, Wilson $n_+/n_-$ `DEFF` (`SF-010`, `SF-011`) |
| 23 | Bayes Base-Rate PPV Collapse & Cost Sensitivity | `SENIOR` | $\text{PPV}(\pi)$ collapse under carrier skew, OOF family concentration, `B=10000` bootstrap stability, 72-ratio cost caveats (`SF-012`) |
| 24 | Perturbation Robustness, Homoglyphs & Atomic ReDoS | `SENIOR` | 6-family adversarial suite (`N=70`), mixed-script `CYRILLIC_CONFUSABLE_MAP`, atomic `(?>...)` groups & substring prefilter (`SF-013`) |
| 25 | HMAC Privacy, Thread Pinning & Boundary A/B Latency | `STAFF/ADVANCED` | Fail-closed ONNX thread pinning (`intra_op=1, inter_op=1`), `/api/v1/telecom/health` Redis telemetry, 128-bit versioned HMAC & Boundary A vs B HTTP benchmark (`SF-014`, `SF-015`, `SF-020`) |
| 26 | Strict ML Signal Validation & Degraded Fail-Open | `SENIOR` | `MLSignalStatus`, `InvalidMLSignalError`, `DEGRADED_REVIEW_FLOOR=0.40`, online fail-open vs offline fail-loud (`SF-017`) |
| 27 | Deterministic Cross-Platform TF-IDF Tie-Breaking | `SENIOR` | `DeterministicTfidfVectorizer._limit_features` canonical `(-tf, utf8)` sort eliminating `np.argsort` OS drift, `824c6c2c...` (`SF-018`) |
| 28 | Unseen-Family Audits & Justified NO-CHANGE Calls | `STAFF/ADVANCED` | Fold-4 `bank_12` root causes (`40/40` FPs), why `NoFin SGKF` broke `C12` + `SF-007` Class B, preserving frozen weights (`SF-019`) |
| 29 | Real-Redis W=4 Topology, Timer Ticks & Budget Audits | `STAFF/ADVANCED` | Windows `15.625ms` timer-tick trap (`0.050s`/`0.100s` fix), `666.01 RPS` @ `C=8`, component `p95` non-additivity (`SF-020`, latency audit) |
| 30 | Clean-Checkout Readiness & Phase-1 Class C Gate | `SENIOR` | `/health` vs `/ready` `503` codes, `305`-file `demo_readiness.py` flow, 27-route external Class C `UNAVAILABLE_BLOCKED` (`SF-021`, `SF-022`) |

---

## 5. Evaluation & Verification Commands

Run full evaluation & export JSON + Markdown + 400-row parity + delta report:
```bash
cd sentinelflow/backend
uv run python -m app.telecom.evaluate_model --all
```

Verify SF-010/SF-011/SF-022 external quarantine ledgers offline, run W=4 real-Redis production topology & 2,000-char boundary audits, and exercise clean-checkout demo readiness:
```bash
cd sentinelflow/backend
uv run python -m app.telecom.build_quarantine_artifacts --verify --offline
uv run python scripts/audit_latency_boundaries.py
uv run python scripts/bench_production_topology.py --manage-redis
uv run python ../ops/demo_readiness.py --backend-url http://127.0.0.1:8000 --frontend-url http://127.0.0.1:3000
```

Run all telecom gateway, readiness, adversarial hardening, trace safety & eval invariant tests:
```bash
cd sentinelflow/backend
uv run pytest app/tests/test_health_readiness.py app/tests/test_telecom_gateway.py app/tests/test_telecom_eval_suite.py app/tests/test_telecom_adversarial_hardening.py app/tests/test_trace_safety.py
```

Verify local Learning Hub dictionary parity & build:
```bash
cd sentinelflow/frontend
node scripts/check-rules.js
node node_modules/typescript/bin/tsc --noEmit
node --test tests/learn-i18n.test.js
```

---

## 6. Strict Local-Only Mandate

**CRITICAL RULE**: The Learning Hub UI is strictly a local educational environment.
- **NEVER** stage or push the following paths to remote Git:
  - `sentinelflow/frontend/app/learn/**`
  - `sentinelflow/frontend/components/learn/**`
  - `sentinelflow/frontend/lib/i18n/**`
  - `sentinelflow/frontend/tests/learn-i18n.test.js`
  - `/learn` navigation entry in `NavbarLinks.tsx`
- Protected locally via `.git/info/exclude`. Always verify with `git status`.
