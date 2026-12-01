#!/usr/bin/env python3
"""Validate docs/self-improving/petri-bundle/ before it ships in the publication bundle.

Used as a **CI ratchet** — invoked from ``.github/workflows/ci.yml`` (PR gate,
blocks merge) and the dedicated ``.github/workflows/petri-publish.yml``
guardrail, which also runs daily and on changes to the bundle itself. The
downstream site renders the Inspect viewer; this repository ships raw logs only.

Enforces:
1. listing.json present + parses.
2. Every listing entry has status='success'.
3. Every referenced .eval file exists on disk.
4. Inside each .eval zip:
   - header.json present + parses.
   - header.status == 'success'.
   - header.results is a non-empty dict with a non-empty scores[] list.
   - Every score has a non-empty metrics field (dict or list).
   These three checks together prevent the click-time TypeError seen in
   inspect_ai #1747 — ``formatPrettyDecimal(g.metrics[i].value)`` blows up
   when ``results`` is None or ``scores[].metrics`` is empty.

Run from repo root:
    uv run python scripts/validate_petri_bundle.py

Exit codes:
    0  Bundle is publishable.
    1  Validation failed; prints all offending entries.
"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

# Petri .eval archives use zstd-compressed entries. Python 3.14 added native
# zstd support to zipfile; on 3.12/3.13 we rely on the `zipfile-zstd`
# monkey-patch shipped as a dev-group dependency. If neither is available,
# fall back to a listing-only check (catches the most common regression —
# deleted/renamed .eval files — but cannot validate archive internals).
_ZSTD_AVAILABLE: bool
try:
    import zipfile_zstd  # type: ignore[import-untyped]  # noqa: F401 — patches zipfile

    _ZSTD_AVAILABLE = True
except ImportError:
    _ZSTD_AVAILABLE = sys.version_info >= (3, 14)

BUNDLE_DIR = Path("docs/self-improving/petri-bundle")
LISTING = BUNDLE_DIR / "logs" / "listing.json"


def _check_eval_archive(path: Path) -> list[str]:
    """Return a list of failure messages for a single .eval archive (empty if OK)."""
    failures: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            try:
                with zf.open("header.json") as fh:
                    header = json.load(fh)
            except KeyError:
                return [f"{path.name}: header.json missing inside archive"]
            except json.JSONDecodeError as exc:
                return [f"{path.name}: header.json is not valid JSON ({exc})"]

            if not isinstance(header, dict):
                return [f"{path.name}: header.json is not a JSON object"]

            status = header.get("status")
            if status != "success":
                failures.append(f"{path.name}: header.status={status!r} (expected 'success')")

            results = header.get("results")
            if not isinstance(results, dict) or not results:
                failures.append(
                    f"{path.name}: header.results missing/empty — "
                    "would trigger TypeError on row click",
                )
                return failures  # downstream checks meaningless without results

            scores = results.get("scores")
            if not isinstance(scores, list) or not scores:
                failures.append(f"{path.name}: header.results.scores is missing or empty")
                return failures

            for idx, score in enumerate(scores):
                if not isinstance(score, dict):
                    failures.append(f"{path.name}: scores[{idx}] is not an object")
                    continue
                metrics = score.get("metrics")
                if metrics is None or (hasattr(metrics, "__len__") and len(metrics) == 0):
                    name = score.get("name") or score.get("scorer") or f"#{idx}"
                    failures.append(
                        f"{path.name}: scores[{idx}] ({name}) has empty metrics "
                        "— viewer renders 0 columns",
                    )
    except zipfile.BadZipFile:
        return [f"{path.name}: file is not a valid zip archive"]
    except OSError as exc:
        return [f"{path.name}: could not read archive ({exc})"]
    return failures


def _reject_constant(token: str) -> object:
    """Refuse ``NaN`` and ``Infinity``: strict JSON parsers cannot read them."""
    raise ValueError(f"non-finite number token {token!r}")


def main() -> int:
    if not LISTING.exists():
        print(f"FAIL: {LISTING} missing", file=sys.stderr)
        return 1

    try:
        data: dict[str, dict[str, object]] = json.loads(
            LISTING.read_text(), parse_constant=_reject_constant
        )
    except ValueError as exc:
        print(f"FAIL: {LISTING} is not valid JSON: {exc}", file=sys.stderr)
        return 1

    failures: list[str] = []

    skipped_deep = False
    for name, entry in data.items():
        status = entry.get("status")
        if status != "success":
            failures.append(f"{name}: listing.status={status!r} (only 'success' is publishable)")
            continue
        file_path = BUNDLE_DIR / "logs" / name
        if not file_path.exists():
            failures.append(
                f"{name}: listing.status=success but file missing on disk ({file_path})"
            )
            continue
        if _ZSTD_AVAILABLE:
            failures.extend(_check_eval_archive(file_path))
        else:
            skipped_deep = True

    if skipped_deep:
        print(
            "NOTICE: zstd backend unavailable — skipped archive-internal checks. "
            "Install `zipfile-zstd` (dev group) or run on Python 3.14+ for full validation.",
            file=sys.stderr,
        )

    if failures:
        print(f"FAIL: petri-bundle validation — {len(failures)} issue(s):")
        for f in failures:
            print(f"  - {f}")
        print()
        print("Fix paths:")
        print(
            "  - Remove offending entries from docs/self-improving/petri-bundle/logs/listing.json"
        )
        print("    and the .eval files from docs/self-improving/petri-bundle/logs/.")
        print("  - Partial/error/empty-results archives trigger click-time TypeError")
        print("    (inspect_ai #1747 pattern).")
        return 1

    # CSP-14 (2026-05-23) — also count literature snapshots under
    # docs/self-improving/petri-bundle/literature/. Empty dir = 0; the surface is
    # opt-in (max_papers must be ≥ 1 for the literature_review phase
    # to write anything) so 0 is a normal state, not a failure.
    lit_count = 0
    lit_dir = BUNDLE_DIR / "literature"
    if lit_dir.is_dir():
        lit_count = sum(1 for path in lit_dir.glob("*.json") if path.name != "listing.json")

    # CSP-14 (2026-05-23) — also count synced seed runs under
    # docs/self-improving/petri-bundle/seeds/<run_id>/. Each run is a subdirectory
    # containing state.json (+ optional survivors.json + meta_review.json
    # + candidates/). bundle_sync (evals/seed_generation/bundle_sync.py)
    # auto-copies on Pipeline.arun finalization; 0 runs is a normal
    # state on a fresh clone.
    seeds_count = 0
    seeds_dir = BUNDLE_DIR / "seeds"
    if seeds_dir.is_dir():
        seeds_count = sum(
            1
            for child in seeds_dir.iterdir()
            if child.is_dir() and (child / "state.json").is_file()
        )

    print(
        f"OK: {len(data)} archive(s), {lit_count} literature snapshot(s), "
        f"{seeds_count} seed run(s) — listing + zip header + scores all valid.",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
