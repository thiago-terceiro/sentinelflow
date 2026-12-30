"""Reproducible SentinelPulse Latency Boundary & Component Audit Harness.

Audits every stage of the `/v1/classify` (and `/api/v1/telecom/classify`) fast path under
consistent host conditions using real ONNX Runtime CPU inference (`sms_fraud_model.onnx`)
and a managed real standalone Docker `redis:7-alpine` instance.

Zero application source files or model/eval artifacts are modified.

Usage:
    cd sentinelflow/backend
    uv run python scripts/audit_latency_boundaries.py
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import os
import platform
import random
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fastapi
import httpx
import numpy as np
import onnxruntime as ort
import psutil
import pydantic
import redis
import sklearn

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.telecom import (  # noqa: E402
    TelecomClassifyRequest,
    _bound_redacted_message,
    _process_single_message,
)
from app.logging import JsonFormatter  # noqa: E402
from app.services.trace_safety import (  # noqa: E402
    pseudonymize_telecom_identifier,
    resolve_telecom_hmac_key_id,
)
from app.telecom.onnx_engine import (  # noqa: E402
    evaluate_heuristics,
    get_inference_engine,
    normalize_heuristic_text,
    redact_sms_pii,
)
from app.telecom.velocity_store import (  # noqa: E402
    RedisVelocityStore,
    extract_sender_prefix,
    extract_url_domain,
)

SHORT_TEXTS: list[str] = [
    "Your bank OTP verification code is 482910. Never share it with anyone.",
    "CHASE: Did you attempt a $45.00 purchase at Shell? Reply YES or NO.",
    "Hi mom, landing at 6:30 PM, can you pick me up at Terminal 2?",
    "URGENT: Your Chase account is suspended! Verify at https://bit.ly/3xYz99A now.",
    "USPS: Your parcel has unpaid customs fee ($2.99). Pay at https://usps-fee.top/pay",
]


def _pad2000(seed: str) -> str:
    repeats = (2000 // len(seed)) + 2
    out = (seed * repeats)[:2000]
    if len(out) != 2000:
        raise RuntimeError(f"Expected 2000 chars, got {len(out)}")
    return out


PAYLOADS_2000: dict[str, str] = {
    "benign_prose": _pad2000(
        "Hello team, the quarterly architecture review is scheduled "
        "for Friday at 2:30 PM in Room 402. "
    ),
    "benign_numeric": _pad2000(
        "Order #849201 shipped in 2026 for $1,240.50 EUR 89.99 GBP 45.00 with 15 items in 3 boxes. "
    ),
    "fraud_lockout": _pad2000(
        "URGENT: Your bank account has been suspended due to unauthorized "
        "login attempts! Verify immediately at https://chase-verify-alert.xyz/login. "
    ),
    "fraud_irs_tax": _pad2000(
        "FINAL NOTICE: IRS tax warrant issued for arrest due to unpaid "
        "federal tax penalty. Pay immediately via https://irs-gov-settlement.top/pay. "
    ),
    "fraud_crypto": _pad2000(
        "Guaranteed 250% daily crypto return on USDT staking pool! "
        "Claim VIP airdrop bonus at https://t.me/crypto_whale_pump_vip. "
    ),
    "homoglyph_mixed": _pad2000(
        "URGENT: Y\u043eur \u0430\u0441\u0441\u043eunt is l\u043e\u0441ked! "
        "V\u0435rify p\u0430yment at https://bit.ly/3xYz99A immediately. "
    ),
    "multilingual_pt_es": _pad2000(
        "Ol\u00e1, sua consulta m\u00e9dica foi confirmada para amanh\u00e3 \u00e0s 14h30. "
        "Hola, tu pedido estar\u00e1 listo ma\u00f1ana por la tarde. "
    ),
    "pii_otp_dense": _pad2000(
        "Security alert: Your one-time verification code is 482910 and "
        "backup PIN: 7391 or OTP 9182-7341. Do not share this code. "
    ),
    "pii_phone_dense": _pad2000(
        "Contact support at +1-800-555-0199, (415) 555-0199, 800.555.0199, "
        "or international +44 20 7946 0958 and 4155550199. "
    ),
    "pii_card_ssn_email": _pad2000(
        "Billing ref: card 4111-1111-1111-1111, SSN 123-45-6789, "
        "tax ID 123456789, email billing.support@example.com. "
    ),
    "pii_all_combined": _pad2000(
        "URGENT: Account locked! Call +1-800-555-0199 or 4155550199 with PIN 4829, "
        "SSN 123-45-6789, card 4111 1111 1111 1111, email sec.ops@example.com "
        "at https://bit.ly/claim99. "
    ),
}


def _stats(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {"count": 0, "min": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "mean": 0.0}
    arr = np.array(values, dtype=np.float64)
    return {
        "count": len(values),
        "min": round(float(np.min(arr)), 4),
        "p50": round(float(np.percentile(arr, 50)), 4),
        "p95": round(float(np.percentile(arr, 95)), 4),
        "p99": round(float(np.percentile(arr, 99)), 4),
        "max": round(float(np.max(arr)), 4),
        "mean": round(float(np.mean(arr)), 4),
    }


def _docker_bin() -> str:
    return shutil.which("docker") or "docker"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _get_cpu_model() -> str:
    if platform.system() == "Windows":
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            )
            val, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            return str(val).strip()
        except Exception:
            pass
    return platform.processor() or "unknown"


def _start_redis(container_name: str, port: int) -> None:
    docker = _docker_bin()
    subprocess.run(
        [docker, "rm", "-f", container_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    subprocess.run(
        [
            docker,
            "run",
            "-d",
            "--name",
            container_name,
            "-p",
            f"127.0.0.1:{port}:6379",
            "redis:7-alpine",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    client = redis.Redis(host="127.0.0.1", port=port, socket_timeout=1.0)
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        try:
            if client.ping():
                client.close()
                return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError("Timed out waiting for Redis container readiness.")


def _stop_redis(container_name: str) -> None:
    subprocess.run(
        [_docker_bin(), "rm", "-f", container_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _spawn_workers(count: int, redis_url: str, log_level: str = "warning") -> tuple[list[subprocess.Popen[bytes]], list[str]]:
    ports = [_free_port() for _ in range(count)]
    base_urls = [f"http://127.0.0.1:{p}" for p in ports]
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "development",
            "QUEUE_REDIS_URL": redis_url,
            "RATE_LIMIT_REQUESTS": "100000",
            "RATE_LIMIT_WINDOW_SECONDS": "60",
            "TELECOM_HMAC_KEY_ID": "sf014-v1",
            "TELECOM_HMAC_SECRET": "sf014-local-dev-benchmark-secret-0123456789abcdef",
            "SEED_DEMO_DATA": "false",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "",
        }
    )
    procs: list[subprocess.Popen[bytes]] = []
    try:
        for port in ports:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--log-level",
                    log_level,
                    "--no-access-log",
                ],
                cwd=str(BACKEND_DIR),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            procs.append(proc)

        deadline = time.monotonic() + 120.0
        with httpx.Client(timeout=3.0) as client:
            for proc, url in zip(procs, base_urls, strict=True):
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        raise RuntimeError(f"Worker {url} exited early with code {proc.returncode}")
                    try:
                        resp = client.get(f"{url}/api/v1/health")
                        if resp.status_code == 200:
                            break
                    except Exception:
                        time.sleep(0.2)
                else:
                    raise RuntimeError(f"Worker {url} failed to become healthy within 120s.")
    except Exception:
        _stop_workers(procs)
        raise
    return procs, base_urls


def _stop_workers(procs: list[subprocess.Popen[bytes]]) -> None:
    for proc in procs:
        try:
            proc.terminate()
        except Exception:
            pass
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _client_worker_task(args: tuple[str, list[tuple[str, dict[str, Any]]], int]) -> dict[str, Any]:
    url, items, timeout_s = args
    http_ms: list[float] = []
    ep_ms: list[float] = []
    degraded_count = 0
    errors = 0
    timeouts = 0
    limits = httpx.Limits(max_connections=8, max_keepalive_connections=8)
    with httpx.Client(base_url=url, limits=limits, timeout=timeout_s) as client:
        for ip, payload in items:
            t0 = time.perf_counter()
            try:
                resp = client.post("/v1/classify", headers={"X-Real-IP": ip}, json=payload)
                elapsed = (time.perf_counter() - t0) * 1000.0
                if resp.status_code != 200:
                    errors += 1
                    continue
                body = resp.json()
                http_ms.append(elapsed)
                ep_ms.append(float(body["latency_ms"]))
                sigs = body.get("signals", [])
                if any("ML:DEGRADED" in s or "ML:ENGINE_UNAVAILABLE" in s for s in sigs):
                    degraded_count += 1
            except httpx.TimeoutException:
                timeouts += 1
                errors += 1
            except Exception:
                errors += 1
    return {
        "http_ms": http_ms,
        "ep_ms": ep_ms,
        "degraded_count": degraded_count,
        "errors": errors,
        "timeouts": timeouts,
    }


def _run_http_phase(
    base_urls: list[str],
    requests_total: int,
    concurrency: int,
    warmup_requests: int = 20,
    timeout_s: int = 5,
    pool: concurrent.futures.ProcessPoolExecutor | None = None,
) -> dict[str, Any]:
    payload_items = list(PAYLOADS_2000.items())
    with httpx.Client(timeout=5.0) as client:
        for i in range(warmup_requests):
            _, msg = payload_items[i % len(payload_items)]
            url = base_urls[i % len(base_urls)]
            ip = f"203.0.113.{1 + (i % 100)}"
            client.post(
                f"{url}/v1/classify",
                headers={"X-Real-IP": ip},
                json={
                    "sender": f"+1555001{i % 200:04d}",
                    "recipient": "+14155550100",
                    "ip": ip,
                    "carrier": "Verizon Wireless",
                    "message": msg,
                },
            )

    buckets: list[list[tuple[str, dict[str, Any]]]] = [[] for _ in range(concurrency)]
    for i in range(requests_total):
        _, msg = payload_items[i % len(payload_items)]
        ip = f"198.51.{(i // 200) % 250}.{1 + (i % 200)}"
        payload = {
            "sender": f"+1555020{i % 1000:04d}",
            "recipient": "+14155550100",
            "ip": ip,
            "carrier": "Verizon Wireless",
            "message": msg,
        }
        buckets[i % concurrency].append((ip, payload))

    tasks = [(base_urls[idx % len(base_urls)], buckets[idx], timeout_s) for idx in range(concurrency)]
    t0 = time.perf_counter()
    if pool is None:
        outcomes = [_client_worker_task(t) for t in tasks]
    else:
        outcomes = list(pool.map(_client_worker_task, tasks))
    wall_s = time.perf_counter() - t0

    all_http: list[float] = []
    all_ep: list[float] = []
    errors = 0
    timeouts = 0
    degraded = 0
    for out in outcomes:
        all_http.extend(out["http_ms"])
        all_ep.extend(out["ep_ms"])
        errors += int(out["errors"])
        timeouts += int(out["timeouts"])
        degraded += int(out["degraded_count"])

    degraded_workers = 0
    with httpx.Client(timeout=2.0) as client:
        for url in base_urls:
            try:
                m = client.get(f"{url}/api/v1/telecom/metrics/summary").json()
                if m.get("velocity_degraded_mode"):
                    degraded_workers += 1
            except Exception:
                degraded_workers += 1

    return {
        "requests": requests_total,
        "worker_count": len(base_urls),
        "concurrency_processes": concurrency,
        "warmup_requests": warmup_requests,
        "wall_seconds": round(wall_s, 4),
        "throughput_rps": round(len(all_http) / max(wall_s, 1e-6), 2),
        "error_count": errors,
        "timeout_count": timeouts,
        "ml_degraded_responses": degraded,
        "workers_in_redis_degraded_fallback": degraded_workers,
        "boundary_a_app_latency_ms": _stats(all_ep),
        "boundary_b_http_roundtrip_ms": _stats(all_http),
        "raw_samples_ms": {
            "boundary_a_app_ms": [round(x, 4) for x in all_ep],
            "boundary_b_http_ms": [round(x, 4) for x in all_http],
        },
    }


async def _run_isolated_and_internal_benchmarks(redis_url: str) -> dict[str, Any]:
    engine = get_inference_engine()
    payload_items = list(PAYLOADS_2000.items())

    # Warmup ML, heuristics, PII redactor, HMAC
    for i in range(100):
        _, msg = payload_items[i % len(payload_items)]
        normalize_heuristic_text(msg)
        evaluate_heuristics(msg)
        redact_sms_pii(msg)
        engine.predict_proba_batch_with_status([msg])
    for s in SHORT_TEXTS * 20:
        evaluate_heuristics(s)
        engine.predict_proba_batch_with_status([s])

    # 1. Normalization & heuristics (2,000 chars, N=1,100 = 100 x 11 payloads)
    norm_all: list[float] = []
    heur_all: list[float] = []
    heur_ascii: list[float] = []
    heur_homoglyph: list[float] = []
    heur_multilingual: list[float] = []
    per_payload_heur: dict[str, list[float]] = {k: [] for k in PAYLOADS_2000}

    for i in range(1100):
        name, msg = payload_items[i % len(payload_items)]
        t0 = time.perf_counter()
        normalize_heuristic_text(msg)
        norm_all.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        evaluate_heuristics(msg)
        dt = (time.perf_counter() - t0) * 1000.0
        heur_all.append(dt)
        per_payload_heur[name].append(dt)
        if name == "homoglyph_mixed":
            heur_homoglyph.append(dt)
        elif name == "multilingual_pt_es":
            heur_multilingual.append(dt)
        else:
            heur_ascii.append(dt)

    # Short SMS heuristics & ONNX (N=1,100)
    short_heur: list[float] = []
    short_onnx: list[float] = []
    for i in range(1100):
        txt = SHORT_TEXTS[i % len(SHORT_TEXTS)]
        t0 = time.perf_counter()
        evaluate_heuristics(txt)
        short_heur.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        engine.predict_proba_batch_with_status([txt])
        short_onnx.append((time.perf_counter() - t0) * 1000.0)

    # 2. ONNX 2,000-char (N=1,100) + full engine.predict() 2,000-char (N=1,100)
    onnx_2000: list[float] = []
    predict_2000: list[float] = []
    for i in range(1100):
        _, msg = payload_items[i % len(payload_items)]
        t0 = time.perf_counter()
        engine.predict_proba_batch_with_status([msg])
        onnx_2000.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        engine.predict(msg)
        predict_2000.append((time.perf_counter() - t0) * 1000.0)

    # 3. HMAC pseudonymization (4 namespaces + prefix/domain helpers, N=1,100)
    hmac_4x_ms: list[float] = []
    for i in range(1100):
        _, msg = payload_items[i % len(payload_items)]
        sender = f"+1555020{i % 1000:04d}"
        ip = f"198.51.100.{1 + (i % 200)}"
        t0 = time.perf_counter()
        key_id = resolve_telecom_hmac_key_id()
        dom = extract_url_domain(msg)
        pfx = extract_sender_prefix(sender)
        pseudonymize_telecom_identifier(sender, namespace="vel_sender", length=32, key_id=key_id)
        pseudonymize_telecom_identifier(ip, namespace="vel_ip", length=32, key_id=key_id)
        if dom:
            pseudonymize_telecom_identifier(dom, namespace="vel_domain", length=32, key_id=key_id)
        if pfx:
            pseudonymize_telecom_identifier(pfx, namespace="vel_prefix", length=32, key_id=key_id)
        hmac_4x_ms.append((time.perf_counter() - t0) * 1000.0)

    # 4. PII redaction (2,000-char mix, N=1,100)
    redact_all: list[float] = []
    per_payload_redact: dict[str, list[float]] = {k: [] for k in PAYLOADS_2000}
    for i in range(1100):
        name, msg = payload_items[i % len(payload_items)]
        t0 = time.perf_counter()
        _bound_redacted_message(redact_sms_pii(msg))
        dt = (time.perf_counter() - t0) * 1000.0
        redact_all.append(dt)
        per_payload_redact[name].append(dt)

    # 5. Post-t_end JsonFormatter cost (N=550)
    formatter = JsonFormatter()
    jsonfmt_ms: list[float] = []
    sample_record = logging.LogRecord(
        name="app.api.telecom",
        level=logging.INFO,
        pathname="telecom.py",
        lineno=620,
        msg="telecom_decision_audit event_id=%s verdict=%s composite_score=%.4f",
        args=("evt_audit01", "BLOCK", 0.9912),
        exc_info=None,
    )
    sample_record.event = "telecom_decision_audit"
    sample_record.event_id = "evt_audit01"
    sample_record.model_sha256 = engine.model_sha256
    sample_record.onnx_probability = 0.9912
    sample_record.ml_signal_status = "valid"
    sample_record.ml_signal_valid = True
    sample_record.ml_error_reason = None
    sample_record.heuristic_score = 0.70
    sample_record.triggered_rules = ["RULE:HIGH_RISK_SHORTLINK"]
    sample_record.velocity_score = 0.0
    sample_record.composite_score = 0.9912
    sample_record.verdict = "BLOCK"
    sample_record.latency_ms = 2.5
    sample_record.redacted_preview = PAYLOADS_2000["pii_all_combined"]
    sample_record.message_truncated = False
    for _ in range(50):
        formatter.format(sample_record)
    for _ in range(550):
        t0 = time.perf_counter()
        formatter.format(sample_record)
        jsonfmt_ms.append((time.perf_counter() - t0) * 1000.0)

    # 6. Isolated RedisVelocityStore (real Docker Redis vs in-memory fallback, N=550 after 50 warmup)
    store_real = RedisVelocityStore(redis_url=redis_url)
    for i in range(50):
        await store_real.record_and_evaluate(
            sender=f"+1555090{i:04d}",
            ip="198.51.100.1",
            carrier="Verizon Wireless",
            message=PAYLOADS_2000["fraud_lockout"],
        )
    redis_real_ms: list[float] = []
    for i in range(550):
        _, msg = payload_items[i % len(payload_items)]
        t0 = time.perf_counter()
        await store_real.record_and_evaluate(
            sender=f"+1555091{i % 250:04d}",
            ip=f"198.51.10.{1 + (i % 100)}",
            carrier="Verizon Wireless",
            message=msg,
        )
        redis_real_ms.append((time.perf_counter() - t0) * 1000.0)
    real_degraded_check = store_real.degraded_local_fallback

    store_mem = RedisVelocityStore(redis_url=redis_url)
    store_mem._use_in_memory_fallback = True
    redis_mem_ms: list[float] = []
    for i in range(550):
        _, msg = payload_items[i % len(payload_items)]
        t0 = time.perf_counter()
        await store_mem.record_and_evaluate(
            sender=f"+1555092{i % 250:04d}",
            ip=f"198.51.11.{1 + (i % 100)}",
            carrier="Verizon Wireless",
            message=msg,
        )
        redis_mem_ms.append((time.perf_counter() - t0) * 1000.0)

    # 7. Combined Boundary A (_process_single_message()) WITH REAL REDIS at 2,000 chars (N=550)
    # Use the module velocity store temporarily pointed at the managed Redis URL, then restore.
    from app.api import telecom as telecom_mod

    orig_store = telecom_mod.get_velocity_store()
    orig_url = orig_store.redis_url
    orig_client = orig_store._client
    orig_pool = orig_store._pool
    orig_fallback = orig_store._fallback_until

    boundary_a_real_redis_ms: list[float] = []
    boundary_a_caller_coro_ms: list[float] = []
    boundary_a_per_payload: dict[str, list[float]] = {k: [] for k in PAYLOADS_2000}
    try:
        await orig_store.close()
        orig_store.redis_url = redis_url
        orig_store._fallback_until = 0.0
        for i in range(55):
            _, msg = payload_items[i % len(payload_items)]
            req = TelecomClassifyRequest(
                sender=f"+1555030{i % 50:04d}",
                recipient="+14155550100",
                ip="198.51.100.5",
                carrier="Verizon Wireless",
                message=msg,
                escalate=False,
            )
            await _process_single_message(req)
        for i in range(550):
            name, msg = payload_items[i % len(payload_items)]
            req = TelecomClassifyRequest(
                sender=f"+1555031{i % 250:04d}",
                recipient="+14155550100",
                ip=f"198.51.20.{1 + (i % 100)}",
                carrier="Verizon Wireless",
                message=msg,
                escalate=False,
            )
            t0 = time.perf_counter()
            resp = await _process_single_message(req)
            coro_dt = (time.perf_counter() - t0) * 1000.0
            boundary_a_real_redis_ms.append(float(resp.latency_ms))
            boundary_a_caller_coro_ms.append(coro_dt)
            boundary_a_per_payload[name].append(float(resp.latency_ms))
        boundary_a_redis_degraded = orig_store.degraded_local_fallback
    finally:
        await orig_store.close()
        await store_real.close()
        orig_store.redis_url = orig_url
        orig_store._client = orig_client
        orig_store._pool = orig_pool
        orig_store._fallback_until = orig_fallback

    return {
        "component_benchmarks": {
            "normalize_heuristic_text_2000_n1100": _stats(norm_all),
            "evaluate_heuristics_short_n1100": _stats(short_heur),
            "evaluate_heuristics_2000_all_n1100": _stats(heur_all),
            "evaluate_heuristics_2000_ascii_9payloads_n900": _stats(heur_ascii),
            "evaluate_heuristics_2000_homoglyph_n100": _stats(heur_homoglyph),
            "evaluate_heuristics_2000_multilingual_n100": _stats(heur_multilingual),
            "evaluate_heuristics_2000_by_payload_summary": {
                k: _stats(v) for k, v in per_payload_heur.items()
            },
            "onnx_inference_short_n1100": _stats(short_onnx),
            "onnx_inference_2000_n1100": _stats(onnx_2000),
            "engine_predict_combined_2000_n1100": _stats(predict_2000),
            "hmac_4x_and_extractors_2000_n1100": _stats(hmac_4x_ms),
            "redact_sms_pii_and_bound_2000_n1100": _stats(redact_all),
            "redact_sms_pii_2000_by_payload_summary": {
                k: _stats(v) for k, v in per_payload_redact.items()
            },
            "json_formatter_audit_record_2000_n550": _stats(jsonfmt_ms),
            "redis_velocity_store_real_docker_n550": {
                **_stats(redis_real_ms),
                "degraded_fallback_triggered": real_degraded_check,
            },
            "redis_velocity_store_in_memory_fallback_n550": _stats(redis_mem_ms),
        },
        "boundary_a_process_single_message_2000_real_redis_n550": {
            "internal_latency_ms": _stats(boundary_a_real_redis_ms),
            "caller_coroutine_total_ms": _stats(boundary_a_caller_coro_ms),
            "redis_degraded_fallback_triggered": boundary_a_redis_degraded,
            "by_payload_internal_latency_ms": {
                k: _stats(v) for k, v in boundary_a_per_payload.items()
            },
            "raw_samples_ms": {
                "internal_latency_ms": [round(x, 4) for x in boundary_a_real_redis_ms],
                "caller_coroutine_total_ms": [round(x, 4) for x in boundary_a_caller_coro_ms],
            },
        },
        "raw_component_samples_ms": {
            "evaluate_heuristics_short_n1100": [round(x, 4) for x in short_heur],
            "evaluate_heuristics_2000_all_n1100": [round(x, 4) for x in heur_all],
            "onnx_inference_short_n1100": [round(x, 4) for x in short_onnx],
            "onnx_inference_2000_n1100": [round(x, 4) for x in onnx_2000],
            "hmac_4x_2000_n1100": [round(x, 4) for x in hmac_4x_ms],
            "redact_sms_pii_2000_n1100": [round(x, 4) for x in redact_all],
            "redis_real_docker_n550": [round(x, 4) for x in redis_real_ms],
        },
    }


def main() -> None:
    container_name = "sf-latency-audit-redis"
    redis_port = 16380
    redis_url = f"redis://127.0.0.1:{redis_port}/0"
    _start_redis(container_name, redis_port)

    try:
        r_sync = redis.Redis(host="127.0.0.1", port=redis_port, socket_timeout=2.0)
        r_info = r_sync.info()
        r_sync.close()

        onnx_path = BACKEND_DIR / "app" / "telecom" / "models" / "sms_fraud_model.onnx"
        script_path = Path(__file__).resolve()
        git_sha = "unknown"
        git_bin = shutil.which("git")
        if git_bin:
            try:
                git_sha = subprocess.check_output(
                    [git_bin, "rev-parse", "--short", "HEAD"],
                    cwd=str(REPO_ROOT),
                    text=True,
                    timeout=5,
                ).strip()
            except Exception:
                pass

        env_meta = {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "command": "cd sentinelflow/backend && uv run python scripts/audit_latency_boundaries.py",
            "script_path": str(script_path.relative_to(REPO_ROOT)),
            "script_sha256": hashlib.sha256(script_path.read_bytes()).hexdigest(),
            "git_sha": git_sha,
            "os_platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "cpu_model": _get_cpu_model(),
            "cpu_cores_logical": os.cpu_count() or 1,
            "python_version": platform.python_version(),
            "onnxruntime_version": ort.__version__,
            "scikit_learn_version": sklearn.__version__,
            "numpy_version": np.__version__,
            "fastapi_version": fastapi.__version__,
            "pydantic_version": pydantic.__version__,
            "httpx_version": httpx.__version__,
            "redis_py_version": redis.__version__,
            "redis_server_version": str(r_info.get("redis_version", "unknown")),
            "redis_mode": str(r_info.get("redis_mode", "standalone")),
            "model_artifact": onnx_path.name,
            "model_sha256": hashlib.sha256(onnx_path.read_bytes()).hexdigest(),
        }

        internal_data = asyncio.run(_run_isolated_and_internal_benchmarks(redis_url))

        http_2000: dict[str, Any] = {}

        # W=1 worker HTTP 2000-char real Redis (C=1, plus INFO vs ERROR logging comparison)
        for log_lvl in ("warning", "info"):
            procs_w1, urls_w1 = _spawn_workers(1, redis_url=redis_url, log_level=log_lvl)
            try:
                # Cold start very first request on W=1
                t0 = time.perf_counter()
                with httpx.Client(timeout=10.0) as client:
                    r0 = client.post(
                        f"{urls_w1[0]}/v1/classify",
                        headers={"X-Real-IP": "198.51.100.1"},
                        json={
                            "sender": "+15550000001",
                            "recipient": "+14155550100",
                            "ip": "198.51.100.1",
                            "carrier": "Verizon Wireless",
                            "message": PAYLOADS_2000["fraud_lockout"],
                        },
                    )
                cold_http = round((time.perf_counter() - t0) * 1000.0, 4)
                cold_ep = float(r0.json()["latency_ms"])

                warm_c1 = _run_http_phase(
                    urls_w1,
                    requests_total=300,
                    concurrency=1,
                    warmup_requests=20,
                    timeout_s=10,
                    pool=None,
                )
                http_2000[f"w1_real_redis_loglevel_{log_lvl}_c1"] = {
                    "cold_start_first_request": {
                        "boundary_a_app_ms": cold_ep,
                        "boundary_b_http_ms": cold_http,
                    },
                    "warm_steady_c1_n300": warm_c1,
                }
            finally:
                _stop_workers(procs_w1)

        # W=4 workers HTTP 2000-char real Redis across C=1, C=8, Sustained C=8 (N=1,000), C=16
        procs_w4, urls_w4 = _spawn_workers(4, redis_url=redis_url, log_level="warning")
        try:
            cold_w4_http: list[float] = []
            cold_w4_ep: list[float] = []
            with httpx.Client(timeout=10.0) as client:
                for idx, url in enumerate(urls_w4):
                    t0 = time.perf_counter()
                    r = client.post(
                        f"{url}/v1/classify",
                        headers={"X-Real-IP": f"198.51.100.{10 + idx}"},
                        json={
                            "sender": f"+1555000100{idx}",
                            "recipient": "+14155550100",
                            "ip": f"198.51.100.{10 + idx}",
                            "carrier": "Verizon Wireless",
                            "message": PAYLOADS_2000["fraud_lockout"],
                        },
                    )
                    cold_w4_http.append(round((time.perf_counter() - t0) * 1000.0, 4))
                    cold_w4_ep.append(float(r.json()["latency_ms"]))

            with concurrent.futures.ProcessPoolExecutor(max_workers=16) as pool:
                w4_c1 = _run_http_phase(urls_w4, requests_total=300, concurrency=1, warmup_requests=20, pool=pool)
                w4_c8 = _run_http_phase(urls_w4, requests_total=300, concurrency=8, warmup_requests=24, pool=pool)
                w4_sustained_c8 = _run_http_phase(urls_w4, requests_total=1000, concurrency=8, warmup_requests=24, pool=pool)
                w4_c16 = _run_http_phase(urls_w4, requests_total=300, concurrency=16, warmup_requests=16, pool=pool)

            http_2000["w4_real_redis_loglevel_warning"] = {
                "cold_start_4_workers": {
                    "boundary_a_app_ms": cold_w4_ep,
                    "boundary_b_http_ms": cold_w4_http,
                },
                "warm_c1_n300": w4_c1,
                "warm_c8_n300": w4_c8,
                "sustained_c8_n1000": w4_sustained_c8,
                "oversubscribed_c16_n300": w4_c16,
            }
        finally:
            _stop_workers(procs_w4)

        report = {
            "audit_id": "SentinelPulse Latency Boundary & Component Audit",
            "environment": env_meta,
            **internal_data,
            "http_2000_char_benchmarks_real_redis": http_2000,
        }

        out_path = REPO_ROOT / "docs" / "latency_boundary_audit_results.json"
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

        summary = {
            "output_file": str(out_path.relative_to(REPO_ROOT)),
            "heur_short_p95": report["component_benchmarks"]["evaluate_heuristics_short_n1100"]["p95"],
            "heur_2000_all_p95": report["component_benchmarks"]["evaluate_heuristics_2000_all_n1100"]["p95"],
            "heur_2000_ascii_p95": report["component_benchmarks"]["evaluate_heuristics_2000_ascii_9payloads_n900"]["p95"],
            "heur_2000_homoglyph_p95": report["component_benchmarks"]["evaluate_heuristics_2000_homoglyph_n100"]["p95"],
            "onnx_short_p95": report["component_benchmarks"]["onnx_inference_short_n1100"]["p95"],
            "onnx_2000_p95": report["component_benchmarks"]["onnx_inference_2000_n1100"]["p95"],
            "hmac_4x_p95": report["component_benchmarks"]["hmac_4x_and_extractors_2000_n1100"]["p95"],
            "redact_2000_p95": report["component_benchmarks"]["redact_sms_pii_and_bound_2000_n1100"]["p95"],
            "jsonfmt_2000_p95": report["component_benchmarks"]["json_formatter_audit_record_2000_n550"]["p95"],
            "redis_real_p95": report["component_benchmarks"]["redis_velocity_store_real_docker_n550"]["p95"],
            "boundary_a_real_redis_2000_p95": report["boundary_a_process_single_message_2000_real_redis_n550"]["internal_latency_ms"]["p95"],
            "w1_warn_c1_http_p95": http_2000["w1_real_redis_loglevel_warning_c1"]["warm_steady_c1_n300"]["boundary_b_http_roundtrip_ms"]["p95"],
            "w1_info_c1_http_p95": http_2000["w1_real_redis_loglevel_info_c1"]["warm_steady_c1_n300"]["boundary_b_http_roundtrip_ms"]["p95"],
            "w4_c1_http_p95": http_2000["w4_real_redis_loglevel_warning"]["warm_c1_n300"]["boundary_b_http_roundtrip_ms"]["p95"],
            "w4_c8_http_p95": http_2000["w4_real_redis_loglevel_warning"]["warm_c8_n300"]["boundary_b_http_roundtrip_ms"]["p95"],
            "w4_sustained_c8_http_p95": http_2000["w4_real_redis_loglevel_warning"]["sustained_c8_n1000"]["boundary_b_http_roundtrip_ms"]["p95"],
            "w4_c16_http_p95": http_2000["w4_real_redis_loglevel_warning"]["oversubscribed_c16_n300"]["boundary_b_http_roundtrip_ms"]["p95"],
        }
        print(json.dumps(summary, indent=2))
    finally:
        _stop_redis(container_name)


if __name__ == "__main__":
    main()
