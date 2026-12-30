"""Read-only verification utility for the canonical VERIFICATION_MANIFEST.md registry.

Separates historical audit-baseline provenance (against baseline commit 846f7ae) from
dynamic current Git HEAD inclusion, validates all 13 disk SHA-256 digests and byte sizes,
and enforces independently pinned frozen SF-018..SF-020 artifact checksums plus retired
root-archive integrity.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess  # nosec B404
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

PINNED_BASE_HEAD_SHA1 = "846f7ae78e8eff35640a177a5b5a9cb021b491e5"

# Independently recorded checksums of the 8 frozen SF-018..SF-020 committed artifacts.
PINNED_HEAD_COMMITTED_ARTIFACTS: dict[str, tuple[int, str]] = {
    "sentinelflow/backend/app/telecom/models/sms_fraud_model.onnx": (
        198496,
        "824c6c2c254791205184efadd8f0b2dc43f22e7222b411e75c2b99c340a9604b",
    ),
    "sentinelflow/backend/app/telecom/models/sms_fraud_metadata.json": (
        2015406,
        "5ee03cfef5895092b44766b8b32edc8e194e5a9a146b57a2674f8e90cefbad45",
    ),
    "sentinelflow/backend/app/telecom/ml_metrics.json": (
        656816,
        "f3ae07cfbae159a0c22641ab3b00af457d9f7f6cac67a002ca25e4856abfedd9",
    ),
    "sentinelflow/backend/app/telecom/benchmark_predictions_400.json": (
        240769,
        "f7bb0b9b8f5996a2b01338f9e2edae456db4d8d98e3fbc6f155d372693233bf7",
    ),
    "sentinelflow/backend/app/telecom/oof_predictions.json": (
        223671,
        "96dbbf312aeb35cc3d6813faba1b123ca207328cc1361b736a89bc31fbfefc1d",
    ),
    "sentinelflow/backend/app/telecom/dataset_inventory.json": (
        13001,
        "cf2c992e19344e5fe36a23ccda83fa559ee5b63ff863aab2a2814b03a2cc5289",
    ),
    "sentinelflow/backend/app/telecom/sf019_generalization_comparison.json": (
        79206,
        "cb0906108de2a60e0293c6f832170168be069d6f859f223d271228c1ebad91b5",
    ),
    "sentinelflow/backend/app/telecom/sf020_runtime_benchmark.json": (
        11211,
        "4fdab1fccbfd46af7a219d8af4b3f9bd67a312466aa2099ac7ef49be465b299f",
    ),
}

REQUIRED_CANONICAL_PATHS: frozenset[str] = frozenset(PINNED_HEAD_COMMITTED_ARTIFACTS) | frozenset(
    {
        "sentinelflow/backend/app/telecom/datasets/sf022_qualification_ledger.json",
        "docs/latency_boundary_audit_results.json",
        "sentinelflow/backend/app/evals/eval_report_latest.json",
        "sentinelflow/frontend/public/llms.txt",
        "sentinelflow/frontend/public/llms-full.txt",
    }
)

_MANIFEST_ROW_RE = re.compile(
    r"^\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|\s*`([0-9a-f]{64})`\s*\|\s*([^|\r\n]+?)\s*\|$",
    re.MULTILINE,
)
_BASELINE_COMMIT_SHA1_RE = re.compile(
    r"(?:Historical\s+Audit\s+Baseline|Base\s+Git\s+`?HEAD`?)\s+Commit[^\n`]*`?([0-9a-f]{40})`?",
    re.IGNORECASE,
)
_DECLARED_BASELINE_SHA_RE = re.compile(
    r"\b(?:HEAD|baseline\s+SHA)[^0-9a-f]*([0-9a-f]{64})\b",
    re.IGNORECASE,
)


class ManifestVerificationError(ValueError):
    """Raised when VERIFICATION_MANIFEST.md fails integrity or consistency checks."""

    def __init__(self, failures: list[str]) -> None:
        self.failures = tuple(failures)
        joined = "; ".join(failures)
        super().__init__(f"Manifest verification failed ({len(failures)} issue(s)): {joined}")


@dataclass(frozen=True, slots=True)
class ManifestArtifactEntry:
    rel_path: str
    size_bytes: int
    sha256: str
    baseline_provenance: str


@dataclass(frozen=True, slots=True)
class ArtifactCheckResult:
    rel_path: str
    manifest_size: int
    manifest_sha256: str
    baseline_provenance: str
    baseline_kind: str
    baseline_status: str
    baseline_sha256: str | None
    disk_match: bool
    current_git_status: str
    head_sha256: str | None


@dataclass(frozen=True, slots=True)
class ManifestVerificationReport:
    manifest_path: str
    historical_baseline_sha1: str | None
    historical_baseline_checked: bool
    historical_baseline_unavailable_reason: str | None
    verified_count: int
    pinned_committed_verified: int
    historical_working_tree_entries: int
    current_committed_entries: int
    current_modified_entries: int
    current_untracked_entries: int
    current_working_tree_entries: int
    git_head_checked: bool
    git_head_sha1: str | None
    git_unavailable_reason: str | None
    entries: tuple[ArtifactCheckResult, ...]


def _default_workspace_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_historical_baseline_sha1(manifest_text: str) -> str | None:
    """Extracts the full 40-hex historical baseline commit SHA-1 from VERIFICATION_MANIFEST.md."""
    match = _BASELINE_COMMIT_SHA1_RE.search(manifest_text)
    if match is None:
        return None
    return match.group(1).lower()


def parse_manifest_entries(manifest_text: str) -> list[ManifestArtifactEntry]:
    """Parses 4-column artifact checksum rows from VERIFICATION_MANIFEST.md."""
    entries: list[ManifestArtifactEntry] = []
    for rel_path, size_str, sha256_hex, provenance in _MANIFEST_ROW_RE.findall(manifest_text):
        entries.append(
            ManifestArtifactEntry(
                rel_path=rel_path.strip(),
                size_bytes=int(size_str),
                sha256=sha256_hex.strip().lower(),
                baseline_provenance=provenance.strip(),
            )
        )
    return entries


def _classify_baseline_kind(baseline_provenance: str) -> str | None:
    lowered = baseline_provenance.lower()
    is_modified = "modified" in lowered
    is_untracked = "untracked" in lowered
    is_committed = "committed" in lowered
    active = [
        kind
        for kind, flag in (
            ("modified", is_modified),
            ("untracked", is_untracked),
            ("committed", is_committed),
        )
        if flag
    ]
    if len(active) != 1:
        return None
    return active[0]


def _validate_safe_rel_path(workspace_root: Path, rel_path: str) -> Path | None:
    if not rel_path or rel_path.startswith(("/", "\\", "-")) or "\x00" in rel_path:
        return None
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    resolved_root = workspace_root.resolve()
    candidate = (resolved_root / rel_path).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


def _read_git_head_sha1(git_exe: str, workspace_root: Path) -> str | None:
    proc = subprocess.run(  # noqa: S603  # nosec B603
        [git_exe, "-C", str(workspace_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip().lower() or None


def _git_commit_exists(git_exe: str, workspace_root: Path, commit_sha1: str) -> bool:
    proc = subprocess.run(  # noqa: S603  # nosec B603
        [git_exe, "-C", str(workspace_root), "cat-file", "-e", f"{commit_sha1}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _git_show_blob_at_rev(
    git_exe: str, workspace_root: Path, rev: str, rel_path: str
) -> bytes | None:
    proc = subprocess.run(  # noqa: S603  # nosec B603
        [git_exe, "-C", str(workspace_root), "show", f"{rev}:{rel_path}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _check_retired_root_artifacts(workspace_root: Path, failures: list[str]) -> None:
    for retired_doc in ("AUDIT_REPORT.md", "AUDIT_MANIFEST.md"):
        doc_path = workspace_root / retired_doc
        if not doc_path.exists():
            failures.append(f"Missing retired root pointer document: {retired_doc}")
            continue
        doc_text = doc_path.read_text(encoding="utf-8")
        if "91576d80" in doc_text:
            failures.append(f"Stale dfdaaf64 hash 91576d80 found in {retired_doc}")
        if "Held-Out OOD Test Set" in doc_text:
            failures.append(f"Stale 'Held-Out OOD Test Set' claim found in {retired_doc}")
        if "VERIFICATION_MANIFEST.md" not in doc_text:
            failures.append(f"{retired_doc} missing reference to VERIFICATION_MANIFEST.md")

    stale_zip = workspace_root / "sentinelpulse_audit_bundle.zip"
    if stale_zip.exists():
        failures.append("Stale binary bundle sentinelpulse_audit_bundle.zip still exists at root")

    for archived_rel in (
        "docs/archive/2026-11-06-dfdaaf64/AUDIT_REPORT.md",
        "docs/archive/2026-11-06-dfdaaf64/AUDIT_MANIFEST.md",
    ):
        archived_path = workspace_root / archived_rel
        if not archived_path.exists():
            failures.append(f"Missing archived historical snapshot: {archived_rel}")
            continue
        if "HISTORICAL SNAPSHOT" not in archived_path.read_text(encoding="utf-8"):
            failures.append(f"Missing HISTORICAL SNAPSHOT banner in {archived_rel}")


def _verify_historical_baseline_entry(
    entry: ManifestArtifactEntry,
    baseline_kind: str,
    baseline_bytes: bytes | None,
    failures: list[str],
) -> tuple[str, str | None]:
    baseline_sha = _sha256_bytes(baseline_bytes) if baseline_bytes is not None else None
    if baseline_kind == "committed":
        if (
            baseline_bytes is None
            or len(baseline_bytes) != entry.size_bytes
            or baseline_sha != entry.sha256
        ):
            failures.append(
                f"Historical baseline bytes differ from committed entry for {entry.rel_path}"
            )
            return "baseline_mismatch", baseline_sha
        return "baseline_match", baseline_sha

    if baseline_kind == "modified":
        declared = _DECLARED_BASELINE_SHA_RE.search(entry.baseline_provenance)
        if baseline_bytes is None:
            failures.append(
                f"Manifest declares {entry.rel_path} modified vs baseline, "
                "but file is absent at historical baseline commit"
            )
            return "baseline_mismatch", baseline_sha
        if baseline_sha == entry.sha256:
            failures.append(
                f"Manifest declares {entry.rel_path} modified vs baseline, "
                "but baseline SHA-256 already equals manifest SHA-256"
            )
            return "baseline_mismatch", baseline_sha
        if declared is not None and baseline_sha != declared.group(1).lower():
            failures.append(
                f"Declared baseline SHA-256 mismatch for {entry.rel_path}: "
                f"actual={baseline_sha} vs declared={declared.group(1).lower()}"
            )
            return "baseline_mismatch", baseline_sha
        return "baseline_modified", baseline_sha

    if baseline_bytes is not None:
        failures.append(
            f"Manifest declares {entry.rel_path} untracked at baseline, "
            "but file exists in historical baseline commit"
        )
        return "baseline_mismatch", baseline_sha
    return "baseline_untracked", None


def _resolve_current_head_status(
    entry: ManifestArtifactEntry,
    baseline_kind: str,
    disk_status: str | None,
    head_bytes: bytes | None,
    failures: list[str],
) -> tuple[str, str | None]:
    head_sha = _sha256_bytes(head_bytes) if head_bytes is not None else None

    # Frozen baseline artifacts (Table 3A) must continue to match committed Git HEAD.
    if baseline_kind == "committed":
        if head_bytes is None:
            failures.append(
                f"Manifest marks {entry.rel_path} Committed at baseline, but it is absent from HEAD"
            )
            return ("missing_in_head" if disk_status is None else disk_status), None
        if len(head_bytes) != entry.size_bytes or head_sha != entry.sha256:
            failures.append(
                f"Committed HEAD bytes differ from manifest for {entry.rel_path}: "
                f"HEAD=({len(head_bytes)}, {head_sha}) vs "
                f"manifest=({entry.size_bytes}, {entry.sha256})"
            )
            return ("head_mismatch" if disk_status is None else disk_status), head_sha
        return (disk_status if disk_status is not None else "committed_head_match"), head_sha

    if disk_status is not None:
        return disk_status, head_sha

    # Table 3B entries legitimately transition from untracked/modified to committed_head_match.
    if head_bytes is None:
        return "untracked", None
    if len(head_bytes) == entry.size_bytes and head_sha == entry.sha256:
        return "committed_head_match", head_sha
    return "modified_vs_head", head_sha


def verify_manifest(
    workspace_root: Path | None = None,
    *,
    check_git_head: bool = True,
    require_git: bool = False,
    check_pinned: bool = True,
    check_retired_root_docs: bool = True,
    git_blob_loader: Callable[[Path, str], bytes | None] | None = None,
    baseline_blob_loader: Callable[[Path, str], bytes | None] | None = None,
) -> ManifestVerificationReport:
    """Validates VERIFICATION_MANIFEST.md against disk digests, baseline provenance, and HEAD."""
    root = (workspace_root or _default_workspace_root()).resolve()
    manifest_path = root / "VERIFICATION_MANIFEST.md"
    if not manifest_path.exists():
        raise ManifestVerificationError([f"Canonical manifest missing: {manifest_path}"])

    manifest_text = manifest_path.read_text(encoding="utf-8")
    parsed_entries = parse_manifest_entries(manifest_text)
    if not parsed_entries:
        raise ManifestVerificationError(
            ["No 4-column artifact SHA-256 rows found in VERIFICATION_MANIFEST.md"]
        )

    failures: list[str] = []
    historical_baseline_sha1 = parse_historical_baseline_sha1(manifest_text)
    if check_pinned and historical_baseline_sha1 != PINNED_BASE_HEAD_SHA1:
        failures.append(
            "VERIFICATION_MANIFEST.md historical baseline SHA-1 mismatch: "
            f"found={historical_baseline_sha1!r} expected={PINNED_BASE_HEAD_SHA1!r}"
        )

    entries_by_path: dict[str, ManifestArtifactEntry] = {}
    for entry in parsed_entries:
        if entry.rel_path in entries_by_path:
            failures.append(f"Duplicate artifact row in manifest: {entry.rel_path}")
        else:
            entries_by_path[entry.rel_path] = entry

    missing_required = sorted(REQUIRED_CANONICAL_PATHS - set(entries_by_path))
    if missing_required:
        failures.append(f"Manifest missing canonical artifact(s): {missing_required}")

    pinned_verified = 0
    if check_pinned:
        for rel_path, (expected_size, expected_sha) in PINNED_HEAD_COMMITTED_ARTIFACTS.items():
            pinned_entry = entries_by_path.get(rel_path)
            if pinned_entry is None:
                continue
            baseline_kind = _classify_baseline_kind(pinned_entry.baseline_provenance)
            if pinned_entry.size_bytes != expected_size or pinned_entry.sha256 != expected_sha:
                failures.append(
                    f"Pinned committed digest mismatch for {rel_path}: "
                    f"manifest=({pinned_entry.size_bytes}, {pinned_entry.sha256}) vs "
                    f"pinned=({expected_size}, {expected_sha})"
                )
            elif baseline_kind != "committed":
                failures.append(
                    f"Pinned baseline artifact {rel_path} must declare Committed provenance, "
                    f"got {pinned_entry.baseline_provenance!r}"
                )
            else:
                pinned_verified += 1

    git_head_checked = False
    historical_baseline_checked = False
    historical_baseline_unavailable_reason: str | None = None
    git_head_sha1: str | None = None
    git_unavailable_reason: str | None = None
    head_loader: Callable[[Path, str], bytes | None] | None = None
    base_loader: Callable[[Path, str], bytes | None] | None = None

    if check_git_head:
        if git_blob_loader is not None:
            git_head_checked = True
            head_loader = git_blob_loader
            if baseline_blob_loader is not None:
                historical_baseline_checked = True
                base_loader = baseline_blob_loader
            else:
                historical_baseline_unavailable_reason = "baseline blob loader not supplied"
        else:
            git_exe = shutil.which("git")
            if not (root / ".git").exists():
                git_unavailable_reason = "missing .git directory"
                historical_baseline_unavailable_reason = git_unavailable_reason
            elif git_exe is None:
                git_unavailable_reason = "git binary not found on PATH"
                historical_baseline_unavailable_reason = git_unavailable_reason
            else:
                head_sha1 = _read_git_head_sha1(git_exe, root)
                if head_sha1 is None:
                    git_unavailable_reason = "failed to resolve git HEAD"
                    historical_baseline_unavailable_reason = git_unavailable_reason
                else:
                    resolved_git_exe = git_exe
                    git_head_checked = True
                    git_head_sha1 = head_sha1

                    def _load_head_blob(ws: Path, rel: str) -> bytes | None:
                        return _git_show_blob_at_rev(resolved_git_exe, ws, "HEAD", rel)

                    head_loader = _load_head_blob
                    if not historical_baseline_sha1:
                        historical_baseline_unavailable_reason = (
                            "manifest declares no historical baseline commit SHA-1"
                        )
                    elif _git_commit_exists(
                        resolved_git_exe, root, historical_baseline_sha1
                    ):
                        historical_baseline_checked = True
                        base_rev = historical_baseline_sha1

                        def _load_baseline_blob(ws: Path, rel: str) -> bytes | None:
                            return _git_show_blob_at_rev(resolved_git_exe, ws, base_rev, rel)

                        base_loader = _load_baseline_blob
                    else:
                        historical_baseline_unavailable_reason = (
                            f"historical baseline commit {historical_baseline_sha1} is "
                            "unavailable in local Git object store "
                            "(shallow clone or missing history)"
                        )

        if require_git and not git_head_checked:
            failures.append(
                f"Git HEAD verification required but unavailable ({git_unavailable_reason})"
            )
        if require_git and git_head_checked and not historical_baseline_checked:
            reason = (
                historical_baseline_unavailable_reason
                or "historical baseline commit unavailable"
            )
            failures.append(
                "Historical baseline Git verification required (--require-git) "
                f"but unavailable ({reason})"
            )

    results: list[ArtifactCheckResult] = []
    historical_working_tree_entries = 0
    current_committed_entries = 0
    current_modified_entries = 0
    current_untracked_entries = 0

    for entry in parsed_entries:
        baseline_kind = _classify_baseline_kind(entry.baseline_provenance)
        if baseline_kind is None:
            failures.append(
                f"Ambiguous or invalid provenance label for {entry.rel_path}: "
                f"{entry.baseline_provenance!r}"
            )
            baseline_kind = "invalid"
        elif baseline_kind in ("modified", "untracked"):
            historical_working_tree_entries += 1

        artifact_path = _validate_safe_rel_path(root, entry.rel_path)
        disk_match = False
        disk_failure_status: str | None = None
        if artifact_path is None:
            failures.append(f"Unsafe or malformed manifest path: {entry.rel_path!r}")
            disk_failure_status = "invalid_path"
        elif not artifact_path.is_file():
            failures.append(f"Manifest artifact missing on disk: {entry.rel_path}")
            disk_failure_status = "missing"
        else:
            disk_bytes = artifact_path.read_bytes()
            disk_sha = _sha256_bytes(disk_bytes)
            if len(disk_bytes) != entry.size_bytes:
                failures.append(
                    f"Disk byte-size mismatch for {entry.rel_path}: "
                    f"manifest={entry.size_bytes} vs disk={len(disk_bytes)}"
                )
                disk_failure_status = "disk_mismatch"
            elif disk_sha != entry.sha256:
                failures.append(
                    f"Disk SHA-256 mismatch for {entry.rel_path}: "
                    f"manifest={entry.sha256} vs disk={disk_sha}"
                )
                disk_failure_status = "disk_mismatch"
            else:
                disk_match = True

        baseline_status = "not_checked"
        baseline_sha256: str | None = None
        if historical_baseline_checked and base_loader is not None and baseline_kind != "invalid":
            baseline_status, baseline_sha256 = _verify_historical_baseline_entry(
                entry,
                baseline_kind,
                base_loader(root, entry.rel_path),
                failures,
            )
        elif git_head_checked and historical_baseline_sha1 and not historical_baseline_checked:
            baseline_status = "baseline_commit_unavailable"

        current_git_status = disk_failure_status or "not_checked"
        head_sha256: str | None = None
        if git_head_checked and head_loader is not None and baseline_kind != "invalid":
            current_git_status, head_sha256 = _resolve_current_head_status(
                entry,
                baseline_kind,
                disk_failure_status,
                head_loader(root, entry.rel_path),
                failures,
            )
            if current_git_status == "committed_head_match":
                current_committed_entries += 1
            elif current_git_status == "modified_vs_head":
                current_modified_entries += 1
            elif current_git_status == "untracked":
                current_untracked_entries += 1

        results.append(
            ArtifactCheckResult(
                rel_path=entry.rel_path,
                manifest_size=entry.size_bytes,
                manifest_sha256=entry.sha256,
                baseline_provenance=entry.baseline_provenance,
                baseline_kind=baseline_kind,
                baseline_status=baseline_status,
                baseline_sha256=baseline_sha256,
                disk_match=disk_match,
                current_git_status=current_git_status,
                head_sha256=head_sha256,
            )
        )

    if check_retired_root_docs:
        _check_retired_root_artifacts(root, failures)

    if failures:
        raise ManifestVerificationError(failures)

    current_working_tree_entries = current_modified_entries + current_untracked_entries
    return ManifestVerificationReport(
        manifest_path=str(manifest_path),
        historical_baseline_sha1=historical_baseline_sha1,
        historical_baseline_checked=historical_baseline_checked,
        historical_baseline_unavailable_reason=historical_baseline_unavailable_reason,
        verified_count=len(results),
        pinned_committed_verified=pinned_verified,
        historical_working_tree_entries=historical_working_tree_entries,
        current_committed_entries=current_committed_entries,
        current_modified_entries=current_modified_entries,
        current_untracked_entries=current_untracked_entries,
        current_working_tree_entries=current_working_tree_entries,
        git_head_checked=git_head_checked,
        git_head_sha1=git_head_sha1,
        git_unavailable_reason=git_unavailable_reason,
        entries=tuple(results),
    )


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Verify VERIFICATION_MANIFEST.md artifact SHA-256 digests against disk, "
            "pinned committed checksums, historical baseline provenance, and current Git HEAD."
        )
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable verification report as JSON.",
    )
    parser.add_argument(
        "--require-git",
        action="store_true",
        help="Fail if Git HEAD or declared historical baseline commit inspection is unavailable.",
    )
    args = parser.parse_args(argv)

    try:
        report = verify_manifest(require_git=bool(args.require_git))
    except ManifestVerificationError as exc:
        if args.json:
            print(json.dumps({"verified": False, "failures": list(exc.failures)}, indent=2))
        else:
            print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    if args.json:
        payload = asdict(report)
        payload["verified"] = True
        print(json.dumps(payload, indent=2))
    else:
        git_info = (
            f"HEAD={report.git_head_sha1[:8]}"
            if report.git_head_checked and report.git_head_sha1
            else f"git_head_checked={report.git_head_checked} ({report.git_unavailable_reason})"
        )
        base_sha = (
            report.historical_baseline_sha1[:8]
            if report.historical_baseline_sha1
            else "none"
        )
        if report.historical_baseline_checked:
            base_info = f"baseline={base_sha} (verified)"
        else:
            skip_reason = (
                report.historical_baseline_unavailable_reason or "git history checks disabled"
            )
            base_info = f"baseline={base_sha} (historical comparison skipped: {skip_reason})"
        print(
            f"[PASS] Verified {report.verified_count} manifest entries "
            f"({base_info}; {report.pinned_committed_verified} pinned frozen SF-018..020; "
            f"current {git_info}: {report.current_committed_entries} committed, "
            f"{report.current_modified_entries} modified, "
            f"{report.current_untracked_entries} untracked)."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
