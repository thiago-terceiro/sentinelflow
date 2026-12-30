# SentinelFlow & SentinelPulse Verification & Audit Report (Superseded Index)

> [!IMPORTANT]
> **Superseded by Canonical Verification Manifest:**
> This root summary replaces the stale November 6, 2026 audit snapshot (`dfdaaf64`, archived read-only at [`docs/archive/2026-11-06-dfdaaf64/AUDIT_REPORT.md`](docs/archive/2026-11-06-dfdaaf64/AUDIT_REPORT.md)). Do **not** cite pre-`SF-018` SHA-256 hashes or `dfdaaf64` metrics from the archive as current repository state.
>
> **Authoritative Single Source of Truth:** See [`VERIFICATION_MANIFEST.md`](VERIFICATION_MANIFEST.md) for current `SF-001`–`SF-029` claims, live cryptographic SHA-256 artifact digests, automated invariant test guards, and one-command reproduction recipes.

---

## Executive Overview (`SF-001` through `SF-029`)

1. **Frozen ML Model & Calibration (`SF-018`, retained under `SF-019`):**
   - Active ONNX binary: `sentinelflow/backend/app/telecom/models/sms_fraud_model.onnx` (`198,496` bytes, SHA-256 `824c6c2c254791205184efadd8f0b2dc43f22e7222b411e75c2b99c340a9604b`).
   - Nested 5-fold grouped OOF CV (`N=703`, `G=56` families): `ROC-AUC = 0.9563` (95% cluster CI `[0.8657, 0.9960]`), `PR-AUC = 0.8763`, `Brier = 0.0676`, `ECE = 0.0906`; `macro_bank_2way ROC-AUC = 0.9321`.
   - Internal `Dev/Val N=400` (`Class B` — previously inspected during development, **not** an untouched external holdout): `ROC-AUC = 0.9959`, `PR-AUC = 0.9960`, `Brier = 0.0380`, `ECE = 0.0965`, `F1 = 0.9574`; Tier-1 Recall `100.00%` / FPR `5.00%`; Tier-2 Precision `100.00%` / Recall `90.00%` / FPR `0.00%`.
   - External Holdout (`Class C`): **`UNAVAILABLE / BLOCKED`** per `SF-010`, `SF-011`, and `SF-022` (`sf022_qualification_ledger.json`).

2. **Runtime Performance & Latency Boundaries (`SF-015`, `SF-020`, `docs/latency_boundary_audit.md`):**
   - Isolated ONNX `session.run()`: `0.067 ms p50 / 0.176 ms p95` (`0.278 ms p99`).
   - Standalone Docker `redis:7-alpine` + `W=4` Uvicorn workers: `666.01 RPS` sustained (`C=8`, `N=1,000`), Boundary B HTTP `p95 = 4.962–11.235 ms` (`0/4` degraded workers). Worker cold starts (`25.3–50.2 ms`), 100% 2k-char `C=8` sustained load (`17.44 ms p95`), and `C=16` CPU oversubscription (`34.265 ms p95`) exceed `15 ms` — universal end-to-end HTTP `< 15 ms` is **NOT ESTABLISHED**.

3. **Full Proof Registry & Manifest:**
   - All verified checksums, claim-to-artifact mappings, and reproduction commands live in [`VERIFICATION_MANIFEST.md`](VERIFICATION_MANIFEST.md) and are enforced in CI by `test_verification_manifest_sha256_digests_match_committed_artifacts()`.
