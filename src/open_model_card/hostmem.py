"""Host memory snapshot for the engine process on this machine.

`ps` RSS misses clean mapped weight pages on macOS, so a loaded 20 GB
model can look like a 20 MB listener. `footprint` counts those pages.
Missing tools do not fail the run.
"""

from __future__ import annotations

import platform
import re
import shutil
import subprocess


def rss_mb_for_port(port: int) -> dict:
    if not shutil.which("lsof") or not shutil.which("ps"):
        return {"available": False, "reason": "lsof or ps not on PATH"}
    try:
        listed = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "reason": str(exc)}
    pids = [line.strip() for line in listed.stdout.splitlines() if line.strip().isdigit()]
    if not pids:
        return {"available": False, "reason": f"nothing listening on {port}"}

    tree = list(pids)
    for pid in pids:
        tree.extend(_descendants(pid))
    # Preserve order, drop duplicates.
    seen: list[str] = []
    for pid in tree:
        if pid not in seen:
            seen.append(pid)

    rss_tree = _rss_sum_mb(seen)
    footprints = [n for n in (_footprint_mb(pid) for pid in seen) if n is not None]
    footprint = max(footprints) if footprints else None
    # Prefer footprint. It is the number that includes mapped weights on this Mac.
    # Fall back to the process-tree RSS sum when footprint is missing.
    if footprint is not None:
        rss_mb = max(footprint, rss_tree)
        method = "footprint"
    else:
        rss_mb = rss_tree
        method = "ps-rss-tree"
    return {
        "available": True,
        "pids": seen,
        "rss_mb": round(rss_mb, 1),
        "rss_tree_mb": round(rss_tree, 1),
        "footprint_mb": None if footprint is None else round(footprint, 1),
        "method": method,
        "platform": platform.platform(),
    }


def parse_footprint(text: str) -> float | None:
    """Parse `footprint` stdout into MB. None if the line is absent."""
    match = re.search(r"Footprint:\s+([\d.]+)\s+(KB|MB|GB)", text)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2)
    if unit == "GB":
        return number * 1024
    if unit == "KB":
        return number / 1024
    return number


def _rss_sum_mb(pids: list[str]) -> float:
    total_kb = 0
    for pid in pids:
        probed = subprocess.run(
            ["ps", "-p", pid, "-o", "rss="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        rss = probed.stdout.strip()
        if rss.isdigit():
            total_kb += int(rss)
    return total_kb / 1024


def _footprint_mb(pid: str) -> float | None:
    if not shutil.which("footprint"):
        return None
    try:
        probed = subprocess.run(
            ["footprint", "-p", pid],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_footprint(probed.stdout or "")


def _descendants(pid: str, depth: int = 3) -> list[str]:
    if depth < 0 or not shutil.which("pgrep"):
        return []
    try:
        probed = subprocess.run(
            ["pgrep", "-P", pid],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    kids = [line.strip() for line in probed.stdout.splitlines() if line.strip().isdigit()]
    out: list[str] = []
    for kid in kids:
        out.append(kid)
        out.extend(_descendants(kid, depth - 1))
    return out
