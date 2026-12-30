# SentinelPulse Latency Boundary & Component Audit

**Audit Type:** Evidence-Based Systems & ML Latency Audit (Zero Application Optimization / Zero Model or Behavior Changes)  
**Verified Repository Commit:** `846f7ae` (with local untracked audit harness + updated local Learning Hub)  
**Machine-Readable Raw & Summary Artifact:** [`docs/latency_boundary_audit_results.json`](latency_boundary_audit_results.json)  
**Reproducible Harness Command:**
```bash
cd sentinelflow/backend
uv run python scripts/audit_latency_boundaries.py
```

---

## 1. Exact Request Execution-Path Trace (`POST /v1/classify` and `POST /api/v1/telecom/classify`)

Every inbound classification request executes sequentially through these concrete stages (aliases wired in [`app/main.py`](../sentinelflow/backend/app/main.py#L106) and [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L730)):

| Step | Operation | Source File & Function / Symbol | Sync / Async | Network / Disk I/O | Every Request? | Measurement Boundary |
|---|---|---|---|---|---|---|
| **M1** | Request ID assignment, `Content-Length` (`MAX_REQUEST_BYTES`) guard, client IP extraction (`X-Real-IP` / `X-Forwarded-For`), `InMemoryRateLimiter.allow()` + response security headers | [`app/http.py`](../sentinelflow/backend/app/http.py#L54-L97) (`harden_requests`, `InMemoryRateLimiter`) | Async wrapper / Sync CPU | None (process-local deque) | **Yes** | Outside Boundary A / Inside Boundary B |
| **M2** | Host header check, GZip compression (`>= 1024 B`), CORS, OpenTelemetry ASGI span creation (`FastAPIInstrumentor`), Pydantic request body parsing & `max_length=2000` validation | [`app/main.py`](../sentinelflow/backend/app/main.py#L86-L95), [`app/telemetry.py`](../sentinelflow/backend/app/telemetry.py#L56-L58), [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L142-L178) (`TelecomClassifyRequest`) | Sync / ASGI | None unless OTLP exporter configured (unset in local audit) | **Yes** (skipped on malformed/oversize reject before handler) | Outside Boundary A / Inside Boundary B |
| **A0** | **Boundary A Timer Starts (`t_start = time.perf_counter()`)** | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L504) (`_process_single_message`) | Sync | None | **Yes** | Boundary A Start |
| **A1** | URL domain extraction (`extract_url_domain`), sender prefix extraction (`extract_sender_prefix`), key-versioned 128-bit **HMAC-SHA256 pseudonymization** across up to 4 namespaces (`vel_sender`, `vel_ip`, `vel_domain`, `vel_prefix`) | [`app/telecom/velocity_store.py`](../sentinelflow/backend/app/telecom/velocity_store.py#L264-L295), [`app/services/trace_safety.py`](../sentinelflow/backend/app/services/trace_safety.py#L178-L239) (`pseudonymize_telecom_identifier`) | Sync CPU inside async method | None | **Yes** (`vel_domain`/`vel_prefix` only if extracted) | **Inside Boundary A** |
| **A2** | **Sliding-window velocity lookup:** 1 non-transactional pipelined Redis round-trip (`ZREMRANGEBYSCORE`, `ZADD`, `EXPIRE`, `ZCARD` × up to 6 ZSET keys = up to 24 Redis cmds; `socket_timeout=0.050s`, `socket_connect_timeout=0.100s`), OR 30s local in-memory deque fallback if circuit open | [`app/telecom/velocity_store.py`](../sentinelflow/backend/app/telecom/velocity_store.py#L304-L386) (`RedisVelocityStore.record_and_evaluate`) | **Async** | **Network TCP I/O** to Redis when healthy (`0` I/O on fallback) | **Yes** | **Inside Boundary A** |
| **A3** | **Message normalization & Cyrillic homoglyph detection:** `normalize_heuristic_text` (ASCII fast path OR invisible-char strip + `unicodedata.normalize("NFKC")`) + `detect_and_normalize_cyrillic_homoglyphs` (24 confusables in mixed-script / isolated-confusable tokens) | [`app/telecom/onnx_engine.py`](../sentinelflow/backend/app/telecom/onnx_engine.py#L372-L443) | Sync CPU | None | Normalization **Yes**; Cyrillic token scan only if `_CYRILLIC_BLOCK_RE` matches | **Inside Boundary A** |
| **A4** | **Pre-compiled regex heuristics:** substring prerequisite check (`_RULE_PREREQ_SUBSTRINGS`) + 14 compiled rules in stdlib `re` (not third-party `regex`), using `(?>...)` atomic lookaheads + `+0.12` compound escalation | [`app/telecom/onnx_engine.py`](../sentinelflow/backend/app/telecom/onnx_engine.py#L63-L226), [`evaluate_heuristics`](../sentinelflow/backend/app/telecom/onnx_engine.py#L519-L560) | Sync CPU | None | **Yes** | **Inside Boundary A** |
| **A5** | **ONNX Runtime CPU inference (`TfidfVectorizer` -> 5× `LogisticRegression` -> 5× Platt sigmoid -> ensemble mean):** `session.run(None, {input: [[text]]})` (`intra_op=1`, `inter_op=1`, `ORT_SEQUENTIAL`, `ORT_ENABLE_ALL`) + `extract_onnx_probabilities` | [`app/telecom/onnx_engine.py`](../sentinelflow/backend/app/telecom/onnx_engine.py#L920-L971) (`predict`, `predict_proba_batch_with_status`) | Sync C++ / Python | None after startup load | **Yes** (unless ONNX session is `None` or circuit open) | **Inside Boundary A** |
| **A6** | **ML validation, gated composite scoring & threshold verdict:** `validate_ml_probability`, `compute_composite_score` (`alpha(P,H)` blend + `V` noisy-OR + `H >= 0.80` override + `0.40` degraded floor), dual thresholds (`>= 0.75 BLOCK`, `>= 0.40 FLAG`, `< 0.40 ALLOW`) | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L527-L586), [`app/telecom/onnx_engine.py`](../sentinelflow/backend/app/telecom/onnx_engine.py#L621-L716) | Sync CPU | None | **Yes** | **Inside Boundary A** |
| **A7** | **PII redaction, 2k truncation & phone masking:** `redact_sms_pii()` (calls `trace_safety.redact_text()` prompt-injection + email/IPv6/SSN/IBAN/IPv4/card/phone/JWT/API-key regexes + OTP passes), `_bound_redacted_message()`, `_mask_phone()` | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L591-L593), [`app/telecom/onnx_engine.py`](../sentinelflow/backend/app/telecom/onnx_engine.py#L1058-L1080) | Sync CPU | None | **Yes** | **Inside Boundary A** |
| **A8** | In-memory drift observation push (`deque` append + 2 regex scans for non-ASCII & `https?://`) | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L596), [`app/telecom/drift_monitor.py`](../sentinelflow/backend/app/telecom/drift_monitor.py#L200-L220) | Sync CPU | None | **Yes** | **Inside Boundary A** |
| **A9** | **Boundary A Timer Stops (`t_end = time.perf_counter()`, reported as `response.latency_ms`)** | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L598-L599) | Sync | None | **Yes** | Boundary A End |
| **B1** | **Structured Audit Logging (`JsonFormatter`):** emits `telecom_decision_audit` via `logger.info()`, calling `redact_text(raw_message)` **and** `redact_value()` recursively on **all 13 `extra` fields** (including re-scanning the 2,000-char `redacted_preview`!) | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L620-L642), [`app/logging.py`](../sentinelflow/backend/app/logging.py#L38-L60) (`JsonFormatter.format`) | Sync CPU + Stream write | Stdout / Log stream | **Yes** (if root level <= `INFO`; default in `configure_logging()`) | **Excluded from Boundary A** / Inside Boundary B |
| **B2** | **Prometheus & rolling metrics recording:** `metrics.record_event()`, Counter/Histogram `.inc()`/`.observe()` | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L644-L657), [`app/telecom/telecom_metrics.py`](../sentinelflow/backend/app/telecom/telecom_metrics.py#L112-L181) | Sync CPU | None | **Yes** | **Excluded from Boundary A** / Inside Boundary B |
| **B3** | Conditional async escalation enqueue (`req.escalate and verdict in ("FLAG", "BLOCK")`: `arq` Redis push or tracked `asyncio.Task` -> Postgres) | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L670-L689) (`_spawn_escalation_task`) | Sync enqueue / Async task | Redis (`arq`) / Postgres (background) | **Conditional** (`escalate=true` only; `false` in latency benchmarks) | Enqueue outside A (work is background) |
| **B4** | **Pydantic `TelecomClassifyResponse` instantiation + JSON serialization**, conditional SSE queue push (`if _subscribers`), ASGI/HTTP response write + TCP socket round-trip | [`app/api/telecom.py`](../sentinelflow/backend/app/api/telecom.py#L691-L727), Uvicorn / HTTP client | Async / Socket I/O | Loopback / Network TCP | SSE only if `_subscribers` non-empty; Response serialization **Yes** | **Excluded from Boundary A** / Inside Boundary B |

---

## 2. Historical Origins & 12-Dimension Audit of Existing Claims

Git archaeology (`cb64ff2`, `e12734d`, `acc7ac6`, `f561508`, `846f7ae`) and inspection of [`bench_telecom_classify_2000.py`](../sentinelflow/backend/scripts/bench_telecom_classify_2000.py) and [`SYSTEM_DESIGN.md`](../SYSTEM_DESIGN.md#L118-L121) trace **every single quoted figure** directly to its origin:

### 2.1 Historical Origin of Each Claim

1. **`Boundary A` (`_process_single_message()` internal `latency_ms`)**
   * **Starts timer:** [`telecom.py:504`](../sentinelflow/backend/app/api/telecom.py#L504) (`t_start = time.perf_counter()`).
   * **Stops timer:** [`telecom.py:598`](../sentinelflow/backend/app/api/telecom.py#L598) (`t_end = time.perf_counter()`).
   * **Includes:** HMAC pseudonymization (`A1`), velocity store call (`A2`: real Redis RTT in production/`SF-020`; mocked/in-memory in `SF-015` `bench_telecom_classify_2000.py`), normalization + Cyrillic detection + heuristics (`A3–A4`), ONNX CPU inference (`A5`), composite score + verdict (`A6`), `redact_sms_pii` + phone masking (`A7`), drift observation (`A8`).
   * **Excludes:** HTTP socket/TCP, `TrustedHost`/`GZip`/`CORSMiddleware`/`harden_requests` rate limiter (`M1–M2`), Pydantic JSON parsing & response serialization (`B4`), `JsonFormatter` audit logging + `redact_value` re-scrub (`B1`), `metrics.record_event` (`B2`), escalation enqueue (`B3`).

2. **`Boundary B` (Caller-Observed HTTP Round-Trip)**
   * **Starts timer:** Client `time.perf_counter()` immediately before `client.post("/v1/classify", ...)` ([`bench_telecom_classify_2000.py:213, 318`](../sentinelflow/backend/scripts/bench_telecom_classify_2000.py#L318), `bench_production_topology.py`, `audit_latency_boundaries.py`).
   * **Stops timer:** Client `time.perf_counter()` immediately after `POST` returns HTTP status + JSON body (`asgi_roundtrip_ms`, `loopback_http_ms`, `boundary_b_http_roundtrip_ms`).
   * **Includes:** Everything in `M1–M2` + `Boundary A (A0–A9)` + `B1–B4` + TCP/ASGI transport + client JSON decode + any event-loop or OS scheduling queuing.

3. **`< 3.5ms p95 at 2,000 chars` (Heuristic Step 3 claim)**
   * **Origin:** `cb64ff2` (`2026-11-15`) run of `bench_telecom_classify_2000.py` recorded in `SYSTEM_DESIGN.md:119`: **`evaluate_heuristics()` `p95 <= 3.477 ms`, `p99 <= 4.068 ms`, `max <= 4.163 ms`** (`N=100` sequential calls per 2,000-char payload across 11 payloads inside an in-process ASGI loop). This was rounded in Learning Hub summaries (`en.ts:37`, `en.ts:71`) as `<3.5ms p95 at 2,000 chars`.
   * **Audit Verdict:** **`HISTORICAL` / CONDITIONALLY REPRODUCED ON POOLED TRAFFIC ONLY; `INVALID` AS A HARD UPPER BOUND PER COHORT.** Today's re-run of `bench_telecom_classify_2000.py` measured `homoglyph_mixed` (`N=100`, 2,000 chars) at **`2.790 ms p95`** (fake-Redis pass) and **`3.603 ms p95`** (fallback pass — **exceeding `3.5 ms`**!). Under our cleaner isolated audit (`N=1,100`), pooled `evaluate_heuristics` was `1.627 ms p95`, ASCII fast-path payloads were `0.578 ms p95`, and `homoglyph_mixed` (`N=100`) was `1.890 ms p95` (`2.739 ms max`). Separately, the hardcoded UI chip in `LearningArchitectureSection.tsx` (`< 0.05 ms`) is **`INVALID` at 2,000 chars** (it only holds on short ~75-char messages: `p50 = 0.047 ms`, `p95 = 0.087 ms`).

4. **`Boundary A < 9ms p95 (2k chars)`**
   * **Origin:** Rounded from historical `cb64ff2` `bench_telecom_classify_2000.py` loopback `W=1` `Boundary A` `p95 = 5.488–8.815 ms` (`SYSTEM_DESIGN.md:120`). Notice `e12734d` (`1.748–3.725 ms`) and `cb64ff2` (`5.488–8.815 ms`) **both used `_FakeRedisClient` (`asyncio.sleep(0)`) or local in-memory fallback — zero real Redis network I/O!**
   * **Audit Verdict:** **`HISTORICAL` (FAKE/LOCAL REDIS ONLY) -> `INVALID` FOR 2,000-CHAR TRAFFIC WITH REAL REDIS.** When real Docker `redis:7-alpine` (`7.4.11`) is included inside `_process_single_message()` at 2,000 chars (`N=550`, `audit_latency_boundaries.py`), **Boundary A hits `9.1255 ms p95` overall** (`10.9101 ms p95` on `homoglyph_mixed`, `9.4678 ms` on `pii_card_ssn_email`, `9.8360 ms` on `pii_all_combined`), `W=1` HTTP worker `Boundary A` hits **`9.581–10.270 ms p95`**, and `W=4` sustained `C=8` hits **`9.0238 ms p95`** (`22.1605 ms p99`). It still clears the internal **`< 15 ms` Boundary A SLA** through `C=8`, but **`< 9 ms p95 at 2k chars` does not hold with real Redis.**

5. **`HTTP Boundary B p95 > 17ms at 2k chars`**
   * **Origin:** **Observed failure** in historical `cb64ff2` `bench_telecom_classify_2000.py` (`loopback_http_ms` at `W=1, C=1`: **`p95 = 17.259–17.793 ms`**; `C=4`: `60.85–61.26 ms`; `C=8`: `121.06–124.16 ms`), later adopted as a warning contrast after `e12734d` clarified HTTP vs internal boundaries. **It was never an architectural target, warning threshold, or SLA — it was a single-worker (`W=1`) local loopback measurement.**
   * **Audit Verdict:** **`REPRODUCED` ON `W=1` (`17.61–21.84 ms p95` at `C=1`; `128.74–137.74 ms p95` in shared-loop `C=8`) AND ON `W=4` SUSTAINED 2,000-CHAR LOAD WITH REAL REDIS (`17.439 ms p95` at `C=8, N=1,000`); `SUPERSEDED` ONLY ON `W=4, C=1` (`7.912 ms p95`) OR MIXED SHORT-HEAVY WORKLOADS (`11.235 ms p95` in `SF-020`).**

| Figure | Timer Start / Stop | Real Redis? | Real ONNX? | Length | Concurrency & Workers | Warmup? | Outcome / Label |
|---|---|---|---|---|---|---|---|
| **`<3.5ms p95 @ 2k`** | Pre/post `evaluate_heuristics()` | N/A | N/A | 2,000 chars | Sequential (`N=100`×11) | Yes (`N=100`) | **`HISTORICAL`** (pooled `1.63ms` today; `homoglyph_mixed` hit `2.79–3.60ms` in `bench2000`) |
| **`<9ms p95 Boundary A @ 2k`** | `telecom.py:504..598` | Historical: **No** (`_FakeRedisClient`); Audit: **Yes** (`redis:7-alpine`) | **Yes** (`824c6c2c...`) | 2,000 chars | `N=300` (`W=1`), `N=550` (`async`), `N=1000` (`W=4`) | Yes (`N=16..55`) | **`INVALID` WITH REAL REDIS** (`9.126ms` direct async; `9.58–10.27ms` `W=1`; `9.024ms` `W=4` sustained `C=8`) |
| **`>17ms p95 Boundary B @ 2k`** | Client `POST` start/end | `bench2000`: **No**; Audit: **Yes** | **Yes** (`824c6c2c...`) | 2,000 chars | `W=1` (`C=1,4,8`) & `W=4` (`C=1,8,16`) | Yes (`N=16..24`) | **`REPRODUCED` ON `W=1` & `W=4` SUSTAINED `C=8`** (`19.80–21.84ms` `W=1 C=1`; `17.44ms` `W=4 C=8`); **`SUPERSEDED` at `W=4 C=1`** (`7.91ms`) |

---

## 3. Controlled Audit Benchmark Methodology & Environment

* **Host & OS:** Windows 11 (`AMD64`), `12th Gen Intel(R) Core(TM) i5-12450H` (`12` logical CPUs, hybrid P-core + E-core architecture)
* **Runtime Versions:** Python `3.12.7`, `onnxruntime 1.31.0` (`intra_op=1, inter_op=1`), `scikit-learn 1.9.1`, `numpy 2.5.4`, `fastapi 0.141.1`, `pydantic 2.13.4`, `httpx 0.28.1`, `redis-py 5.3.1`, Docker `redis:7-alpine` (**Redis `7.4.11` standalone**)
* **Model Artifact:** `sms_fraud_model.onnx` (`824c6c2c254791205184efadd8f0b2dc43f22e7222b411e75c2b99c340a9604b`)
* **Harness Script & SHA-256:** `sentinelflow/backend/scripts/audit_latency_boundaries.py` (`c000f7b8f59c14a83737a332a1f90ad606570e41509cfcd0b289bdbedb8b149f`)
* **Rate Limiter Config (HTTP phase):** `RATE_LIMIT_REQUESTS=100000` (isolating classification from `InMemoryRateLimiter`), synthetic `X-Real-IP` spread.
* **Warm-up Policy:** Isolated components warmed up `100` calls per corpus (short & `2,000`-char payloads); HTTP workers measured cold-start requests **separately** before warming (`20–24` requests) prior to steady-state measurement.

---

## 4. Measured Component, Internal (`Boundary A`), and HTTP (`Boundary B`) Results

### 4.1 Isolated Component Benchmarks (`audit_latency_boundaries.py`, Single Process, Warmed)

| Operation | Payload Length | `N` | `min` (ms) | `p50` (ms) | `p95` (ms) | `p99` (ms) | `max` (ms) | `mean` (ms) | Key Finding |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `normalize_heuristic_text` | 2,000 chars (11-mix) | 1,100 | 0.0077 | 0.0278 | 0.0795 | 0.1040 | 0.1770 | 0.0366 | Fast ASCII path + targeted NFKC |
| `evaluate_heuristics` (short SMS) | 56–77 chars | 1,100 | 0.0111 | 0.0471 | **0.0871** | 0.1294 | 0.2707 | 0.0510 | Not `<0.05ms` at p95 even on short SMS |
| `evaluate_heuristics` (pooled 2k) | 2,000 chars | 1,100 | 0.0399 | 0.2037 | **1.6269** | 1.7734 | 2.7394 | 0.3755 | Mixed ASCII + Unicode tail dominated by homoglyphs |
| `evaluate_heuristics` (ASCII 9 payloads) | 2,000 chars | 900 | 0.0399 | 0.1740 | 0.5782 | 0.7013 | 1.2515 | 0.2611 | ASCII `.isascii()` + substring prefilter fast path |
| `evaluate_heuristics` (`homoglyph_mixed`) | 2,000 chars | 100 | 0.6947 | 1.6365 | **1.8900** | 2.3692 | 2.7394 | 1.5822 | Pure-Python Cyrillic token loop (`2.790–3.603ms` in `bench2000`) |
| `predict_proba_batch_with_status` (short SMS) | 56–77 chars | 1,100 | 0.0744 | 0.2134 | **0.3538** | 0.5361 | 0.8012 | 0.2248 | Wrapper + NumPy object array + ORT `session.run()` (`SF-020` bare `session.run()` `p95=0.176ms`) |
| `predict_proba_batch_with_status` (2k mix) | 2,000 chars | 1,100 | 0.1526 | 0.6179 | **1.0279** | 1.5231 | 2.4735 | 0.6386 | **2.9× slower** at 2,000 chars vs short SMS (`~1.03ms p95`) |
| `engine.predict()` (heuristics + ONNX + blend) | 2,000 chars | 1,100 | 0.2260 | 0.9989 | 3.1290 | 4.1593 | 15.7794 | 1.2368 | Combined synchronous Python + ONNX ML wrapper |
| `pseudonymize_telecom_identifier` (4 namespaces) | 2,000 chars | 1,100 | 0.0308 | 0.0778 | **0.0954** | 0.2086 | 0.8907 | 0.0756 | ~95 µs p95 total across 4 HMAC-SHA256 digests + extractors |
| `redact_sms_pii` + truncation cap | 2,000 chars | 1,100 | 0.3680 | 1.9244 | **3.1653** | 3.9072 | 13.0155 | 1.9534 | Up to **`3.738 ms p95`** on `pii_all_combined` — larger than ONNX + heuristics combined |
| `RedisVelocityStore` (**In-Memory Fallback**) | 2,000 chars | 550 | 0.0461 | 0.1059 | **0.1330** | 0.2309 | 0.4011 | 0.1075 | No network I/O |
| `RedisVelocityStore` (**Real Docker Redis 7.4.11**) | 2,000 chars | 550 | 1.5367 | 2.6211 | **3.6407** | 4.5923 | 6.7323 | 2.7019 | **27× slower at p95** than in-memory fallback (`degraded=false`) |
| `JsonFormatter.format()` (post-`t_end`!) | 2,000 chars | 550 | 1.3584 | 2.2840 | **3.5995** | 7.5351 | 17.3878 | 2.5225 | Re-runs `redact_text`/`redact_value` over 13 `extra` fields **after** Boundary A stops! |

> **Methodological Warning (Why Subtracting Independent Timings Is Invalid):** Independent microbenchmarks run warm in tight single-stage loops without cross-stage allocator pressure or asyncio scheduling interleaving. You cannot simply add or subtract isolated component `p95`s (`sum(p95)`) to predict composite `p95`, because tail spikes do not occur on the exact same requests across independent stages. However, direct side-by-side instrumentation cleanly identifies **where** the major latency budgets live: real Redis network I/O (`3.64ms p95`), PII redaction (`3.17ms p95`), and post-`t_end` `JsonFormatter` audit scrubbing (`3.60ms p95`) dwarf HMAC hashing (`0.095ms p95`) and short-SMS ONNX inference (`0.18–0.35ms p95`).

### 4.2 Direct Combined `Boundary A` (`_process_single_message()`) with Real Redis at 2,000 Chars (`N=550`)

* **Internal `latency_ms` (`Boundary A`):** `min=3.155 ms`, `p50=6.2565 ms`, **`p95=9.1255 ms`**, `p99=10.3185 ms`, `max=12.2190 ms`, `mean=6.3695 ms` (`redis_degraded_fallback_triggered = false`).
* **Highest Payload Cohorts inside `Boundary A`:**
  * `homoglyph_mixed`: `p95 = 10.9101 ms` (`max = 12.219 ms`)
  * `pii_all_combined`: `p95 = 9.8360 ms` (`max = 10.733 ms`)
  * `pii_card_ssn_email`: `p95 = 9.4678 ms`
  * Lowest cohort (`fraud_lockout`): `p95 = 6.7836 ms`

### 4.3 End-to-End Real-Process HTTP (`Boundary B`) + Internal (`Boundary A`) at 2,000 Chars with Real Redis

| Topology & Phase (`2,000` chars, real Docker `redis:7-alpine`) | `N` | RPS | Boundary A `p50` | Boundary A `p95` | Boundary B HTTP `p50` | Boundary B HTTP `p95` | Boundary B `p99` / `max` | Errors / Degraded Workers |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| **`W=1` Cold Start** (`warning` / `info`) | 1 ea | — | 10.12 / 9.07 | — | 806.8 / 870.2 | — | — | `0` err |
| **`W=1` Warm `C=1`** (`--log-level warning`) | 300 | 50.71 | 6.803 | **10.270** | 16.155 | **21.838** | 38.948 / 114.67 | `0` err / `0` deg |
| **`W=1` Warm `C=1`** (`--log-level info`) | 300 | 54.50 | 6.636 | **9.581** | 15.331 | **19.800** | 25.738 / 40.98 | `0` err / `0` deg |
| **`W=4` Cold Starts** (`1` req / worker) | 4 | — | 5.09–7.59 | — | 35.17–50.21 | — | — | `0` err |
| **`W=4` Warm `C=1`** | 300 | 17.18* | 2.720 | **3.814** | 5.729 | **7.912** | 12.734 / 62.87 | `0` err / `0` deg |
| **`W=4` Warm `C=8`** (`8` client procs) | 300 | 54.21 | 4.535 | **7.810** | 9.696 | **15.430** | 21.141 / 37.25 | `0` err / `0` deg |
| **`W=4` Sustained `C=8`** (`2,000` chars) | 1,000 | 67.91 | 5.315 | **9.024** | 11.478 | **17.439** | 29.501 / 44.45 | `0` err / `0` deg |
| **`W=4` Oversubscribed `C=16`** | 300 | 24.91 | 7.111 | **27.604** | 13.532 | **33.681** | 44.177 / 62.59 | `0` HTTP err / **`2/4` Redis fallback** |

*\*Note: `w4_c1_n300` `wall_seconds=17.461s` (`17.18 RPS`) includes lazy `ProcessPoolExecutor(max_workers=16)` worker process spawn on the first mapped task on Windows; per-request warm HTTP mean was `6.1929 ms`.*

---

## 5. Direct Comparison Against Historical & `SF-020` Results

Why do results differ across benchmark runs?

1. **Today's `bench_telecom_classify_2000.py` Re-Run vs Historical `cb64ff2` / `e12734d`:**
   * Today's `bench_telecom_classify_2000.py` (`inprocess_fake_redis_pipeline` / `local_memory_fallback`): `C=1` loopback HTTP `p95 = 17.609 ms` (fake Redis) / `20.271 ms` (fallback); `C=4` = `69.796 / 65.265 ms`; `C=8` = `128.736 / 137.739 ms`.
   * This **reproduces historical `cb64ff2` (`17.26–17.79 ms` @ `C=1`; `121.06–124.16 ms` @ `C=8`)** and confirms why `e12734d` (`6.23–7.63 ms` @ `C=1`) was not a stable guarantee across host CPU states (plausibly Windows 11 scheduling between P-cores and E-cores on `i5-12450H`, inferred).
   * At `C=4, 8`, `bench_telecom_classify_2000.py` **amplifies HTTP tail latency artificially** (`65–138 ms`) because client and `W=1` server share ONE Python `asyncio` event loop, queuing synchronous CPU steps sequentially behind each other.
2. **Sustained `C=8`: `SF-020` (`11.235 ms`) vs `audit_latency_boundaries.py` (`17.439 ms`):**
   * Previously recorded `SF-020` results (`sf020_runtime_benchmark.json`, verified unchanged): warm `C=8` `N=300` HTTP `p95 = 7.613–8.022 ms`, sustained `N=1,000` `C=8` HTTP `p95 = 11.235 ms` (`666.01 RPS`), `C=16` Run 1 `p95 = 34.265 ms` (tripping `4/4` degraded workers).
   * The **`+6.20 ms` gap at `C=8` sustained (`11.235 ms -> 17.439 ms`)** comes directly from **workload payload composition**: `SF-020` used an 80% short (`~50–120` chars) / 20% `2,000`-char mix (`p50=7.147 ms`), whereas our audit tested **100% worst-case `2,000`-char payloads** (`p50=11.478 ms`), triggering full `2,000`-char TF-IDF tokenization, regex scanning, PII redaction, and `JsonFormatter` re-scrubbing on every single request.

---

## 6. Consolidated Evidence Status Table

| Claim / Number | Audit Label | Exact Measured Reality |
|---|---|---|
| `<3.5 ms p95` heuristics at `2,000` chars | **`HISTORICAL`** | Pooled `N=1,100` `p95 = 1.627 ms` today, but `homoglyph_mixed` hit `1.890 ms` (isolated) up to **`3.603 ms`** (`bench2000` fallback), falsifying it as a guaranteed upper bound. |
| `<0.05 ms` regex heuristics (diagram chip) | **`INVALID` (for 2k) / `UNVERIFIED`** | Short SMS heuristics measure `p50 = 0.047 ms`, **`p95 = 0.087 ms`**; 2,000 chars measure `0.578–3.603 ms p95`. |
| `<0.05 ms` ONNX Cost Calculator chip | **`INVALID`** | Bare `session.run()` is `0.067 ms p50` / `0.176 ms p95` (short) and `0.251 ms p95` (`2,000`-char); full `predict_proba_batch_with_status` is `0.354 ms p95` (short) / `1.028 ms p95` (`2,000`-char). |
| `Redis RTT < 2 ms` (diagram chip) | **`INVALID` under load** | Real Docker `redis:7-alpine` 1-RTT pipeline + wrapper measures `2.621 ms p50` / **`3.641 ms p95`** isolated (vs `0.133 ms p95` in-memory fallback). |
| `Boundary A < 9 ms p95 (2k chars)` | **`INVALID` WITH REAL REDIS** | Only held with mocked/local fallback (`5.49–8.82 ms`). With real Redis at 2,000 chars, Boundary A hits **`9.126 ms p95`** (`10.91 ms` on homoglyphs), `9.58–10.27 ms` on `W=1`, and **`9.024 ms p95`** (`22.16 ms p99`) on `W=4` sustained `C=8`. |
| `Boundary A < 15 ms p95` internal SLA | **`VERIFIED` (local `W=4 <= C=8`)** | Holds across isolated real-Redis (`9.126 ms`), `W=4 C=1` (`3.814 ms`), and `W=4 C=8` (`7.810–9.024 ms`), but breaks under `C=16` oversubscription (`27.604 ms p95`). |
| `HTTP Boundary B > 17 ms p95 at 2k chars` | **`REPRODUCED` (`W=1` & `W=4` sustained `C=8`) / `SUPERSEDED` (`W=4 C=1`)** | Reproduced on `W=1 C=1` (`17.61–21.84 ms p95`) and `W=4` sustained `C=8` on 100% 2k-char traffic (`17.439 ms p95`); superseded only on low-concurrency `W=4 C=1` (`7.912 ms`) or short-SMS-heavy `SF-020` (`11.235 ms`). |
| Production `<15 ms` HTTP SLO / Zero GPU -> Fast System | **`UNVERIFIED` / `INVALID`** | Local Windows + Docker loopback only; no cloud multi-node deployment tested; Redis RTT + PII redaction + `JsonFormatter` dominate HTTP time regardless of GPU vs CPU ML. |
