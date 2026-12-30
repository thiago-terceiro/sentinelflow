---
name: sentinelflow-performance-tuning
description: "Profiles and optimizes SentinelFlow and SentinelPulse for sub-15ms latency and high throughput. Use when tuning ONNX Runtime CPU inference, optimizing Redis sliding-window velocity pipelines, benchmarking LangGraph async concurrency, tuning SSE broadcaster backpressure, or profiling frontend time-travel state derivation."
argument-hint: "gateway, onnx, redis, concurrency, or scrubber"
---

# SentinelFlow Performance Tuning Skill

## When To Use
- Profiling SentinelPulse toward its architectural $< 15\text{ ms}$ p95 HTTP target (distinguishing internal `_process_single_message()` Boundary A [`9.1255 ms p95` @ 2k chars with real Redis] from caller-observed HTTP Boundary B [`W=4` `C=8` mixed `11.235 ms p95` @ `666.01 RPS`, but cold starts `25.3–50.2 ms` and `C=16` `34.265 ms p95` exceed `15 ms`—a universal `<15ms` HTTP target is NOT ESTABLISHED])
- Profiling single-thread pinned (`intra_op=1, inter_op=1`) ONNX CPU AVX-512 inference latency (`0.067 ms p50 / 0.176 ms p95` isolated)
- Verifying Redis sliding-window velocity aggregation in a single non-transactional pipeline (measured ~0.5–3.6 ms local Docker redis:7-alpine RTT; production cluster unvalidated)
- Benchmarking frontend state scrubber time-travel derivation ($< 0.03\text{ ms}$ per step)

## Procedure

### Step 1: ONNX CPU Micro-Benchmark
```bash
cd sentinelflow/backend
uv run python -c "
import time
from app.telecom.onnx_engine import get_inference_engine
engine = get_inference_engine()
text = 'Urgent: account locked. verify at https://bit.ly/test'
start = time.perf_counter()
for _ in range(500): engine.classify(text)
avg_ms = (time.perf_counter() - start) * 1000 / 500
print(f'ONNX Latency: {avg_ms:.4f} ms')
assert avg_ms < 0.2
"
```

### Step 2: Redis Pipelined Sliding Window Check
Verify that `velocity_store.py` aggregates 10s, 60s, and 1h ZSET windows in a single `pipeline.execute()` roundtrip.

### Step 3: Frontend Time-Travel Scrubber Benchmark
```bash
cd sentinelflow/frontend
node --experimental-strip-types --test
```
Confirm `deriveConsoleStateAtStep` runs 100 derivations in $< 2.8\text{ ms}$.
