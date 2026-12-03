"""Identify the running build (sidebar footer and report exports) without a hand-maintained version number.

* ``build`` - a fingerprint of the application's source files (SHA-256 over every .py file outside tests, by path
  and content), so two deployments show the same build exactly when they run the same code.
* ``date``  - the newest modification time among those files (when this build's code last changed).
* ``commit`` - the git commit of the checkout, when the source lives in a git work tree (else omitted).
Computed once per process.
"""
from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime
from functools import lru_cache
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SKIP_DIRS = {"tests", "__pycache__", ".git", ".venv", "venv", "node_modules", ".claude"}


def _source_files():
    for path in sorted(_ROOT.rglob("*.py")):
        if not _SKIP_DIRS.intersection(path.relative_to(_ROOT).parts):
            yield path


def _git_commit():
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=_ROOT, capture_output=True, text=True,
                             timeout=3)
        tracked = subprocess.run(["git", "ls-files", "--error-unmatch", str(Path(__file__).name)],
                                 cwd=Path(__file__).parent, capture_output=True, text=True, timeout=3)
        # a commit identifies this build only when the app's own files are tracked in it
        return out.stdout.strip() if out.returncode == 0 and tracked.returncode == 0 else None
    except Exception:
        return None


@lru_cache(maxsize=1)
def build_info() -> dict:
    digest = hashlib.sha256()
    newest = 0.0
    for path in _source_files():
        digest.update(str(path.relative_to(_ROOT)).replace("\\", "/").encode())
        try:
            digest.update(path.read_bytes())
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return {"build": digest.hexdigest()[:8],
            "date": datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M") if newest else None,
            "commit": _git_commit()}


def build_label() -> str:
    """e.g. "Build 3f2a9c1e · 2026-11-13 12:30" (plus "· commit 72c3ac6" when available)."""
    info = build_info()
    parts = [f"Build {info['build']}"]
    if info.get("date"):
        parts.append(info["date"])
    if info.get("commit"):
        parts.append(f"commit {info['commit']}")
    return " · ".join(parts)
