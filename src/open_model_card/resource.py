"""System resource state — RAM, memory pressure, top consumers.

This is the macOS-first version. Other OSes return "unavailable" with a
clear reason. The values here feed the SYSTEM region of the UI and the
resource-guard decisions before each test.
"""

from __future__ import annotations

import platform
import re
import shutil
import subprocess
from dataclasses import dataclass


@dataclass
class SystemState:
    """A snapshot of the machine's resource state."""

    available: bool
    total_ram_mb: float | None = None
    free_ram_mb: float | None = None
    pressure: str = "unknown"  # "normal" / "warn" / "critical" / "unknown"
    swap_used_mb: float | None = None
    reason: str = ""
    platform: str = platform.platform()
    page_size: int | None = None


def _run(cmd: list[str], timeout: float = 5.0) -> tuple[int, str]:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return out.returncode, (out.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def _sysctl_int(name: str) -> int | None:
    code, out = _run(["sysctl", "-n", name])
    if code != 0 or not out.isdigit():
        return None
    return int(out)


def _page_size() -> int:
    """Page size of this machine. Apple Silicon is 16384; a hardcoded 4096 under-counts RAM 4x."""
    code, out = _run(["sysctl", "-n", "hw.pagesize"])
    if code == 0 and out.isdigit():
        return int(out)
    return 16384 if platform.machine() in {"arm64", "aarch64"} else 4096


def pages_to_mb(pages: int, page_size: int) -> float:
    return round(pages * page_size / (1024 * 1024), 1)


def _reclaimable_pages(vm_stat_text: str) -> int:
    """Pages this Mac can give a model: free + inactive + speculative.

    Purgeable is not added. It is already inside the other lists.
    """
    total = 0
    for line in vm_stat_text.splitlines():
        if any(label in line for label in ("Pages free:", "Pages inactive:", "Pages speculative:")):
            digits = "".join(ch for ch in line if ch.isdigit())
            if digits:
                total += int(digits)
    return total


def _vm_stat_free_mb() -> float | None:
    code, out = _run(["vm_stat"])
    if code != 0:
        return None
    page_size = _page_size()
    header = re.search(r"page size of (\d+) bytes", out)
    if header:
        page_size = int(header.group(1))
    pages = _reclaimable_pages(out)
    if not pages:
        return None
    return pages_to_mb(pages, page_size)


def collect() -> SystemState:
    """Snapshot the current machine state."""
    if not shutil.which("sysctl"):
        return SystemState(available=False, reason="sysctl not on PATH")

    total_mb = _sysctl_int("hw.memsize")
    if total_mb is not None:
        total_mb = round(total_mb / (1024 * 1024), 1)
    page_size = _page_size()
    free_mb = _vm_stat_free_mb()

    pressure_raw = _sysctl_int("kern.memorystatus_vm_pressure_level")
    pressure = _pressure_label(pressure_raw)

    swap_used = None
    code, out = _run(["sysctl", "vm.swapusage"])
    if code == 0 and "used = " in out:
        # "used = 1234M" — parse it.
        try:
            chunk = out.split("used = ", 1)[1].split(",")[0].strip()
            if chunk.endswith("M"):
                swap_used = int(chunk[:-1])
            elif chunk.endswith("G"):
                swap_used = int(float(chunk[:-1]) * 1024)
            elif chunk.endswith("K"):
                swap_used = round(int(chunk[:-1]) / 1024, 1)
        except (ValueError, IndexError):
            pass

    if total_mb is None and free_mb is None:
        return SystemState(available=False, reason="could not read memory sizes")

    return SystemState(
        available=True,
        total_ram_mb=total_mb,
        free_ram_mb=free_mb,
        pressure=pressure,
        swap_used_mb=swap_used,
        page_size=page_size,
        reason=f"available = free + inactive + speculative pages at {page_size} bytes",
    )


def _pressure_label(level: int | None) -> str:
    """Translate the kern.memorystatus_vm_pressure_level integer to a label.

    Levels (from xnu/osfmk/kern/memorystatus.c):
        1 — normal
        2 — warning
        4 — critical
    """
    if level is None:
        return "unknown"
    if level >= 4:
        return "critical"
    if level >= 2:
        return "warn"
    return "normal"


def top_consumers(limit: int = 5) -> list[dict]:
    """List the top RSS-using user processes. Best-effort."""
    if not shutil.which("ps"):
        return []
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,rss=,comm=", "-r"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows: list[dict] = []
    for line in out.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        rows.append({"pid": int(parts[0]), "rss_mb": round(int(parts[1]) / 1024, 1), "name": parts[2]})
        if len(rows) >= limit:
            break
    return rows
