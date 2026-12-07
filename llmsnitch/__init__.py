"""llmsnitch — local-only tracing and health auditing for AI coding agents.

Own reimplementation of the ideas in luoyuctl/agenttrace (session health gates),
Siddhant-K-code/agent-trace (hook-based tool-call capture), and tensorstax/agenttrace
(usage telemetry) — all MIT, none vendored. Zero network code by design: grep the
package, there is no urllib/socket/http import anywhere.
"""

__version__ = "0.1.0"

UNKNOWN_BUILD = "unknown"

_builds = {}


def build_id(roots=None):
    """First 12 hex of a SHA-256 over every source file of the shipped packages
    (path and bytes, sorted by path; bytecode caches excluded). `roots` defaults
    to the installed `llmsnitch` and `fs_coil`; computed once per process.
    Never raises: a package that cannot be read in full (missing directory,
    dangling symlink, unreadable file) has no build, so the answer is `UNKNOWN_BUILD`."""
    import hashlib
    import os
    from pathlib import Path
    if roots is None:
        here = Path(__file__).resolve().parent
        roots = [here, here.parent / "fs_coil"]
    key = tuple(str(r) for r in roots)
    if key not in _builds:
        try:
            h = hashlib.sha256()
            for root in roots:
                root = Path(root)
                if not root.is_dir():
                    raise FileNotFoundError(root)
                files = []
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                    files += [Path(dirpath) / f for f in filenames
                              if not f.endswith((".pyc", ".pyo"))]
                for p in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
                    h.update(f"{root.name}/{p.relative_to(root).as_posix()}\0".encode())
                    h.update(p.read_bytes())
            _builds[key] = h.hexdigest()[:12]
        except Exception:   # noqa: BLE001 — "never raises" is this function's contract
            _builds[key] = UNKNOWN_BUILD
    return _builds[key]
