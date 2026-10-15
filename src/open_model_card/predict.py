"""Per-model RAM estimate for the machine this app is running on.

The number is built from local evidence, in this order:

1. A weight file on this Mac (the engine preset path, or a file under
   that engine's model folder). This is a measurement, not a catalog.
2. A size the engine on this Mac reports (llama.cpp /props, Ollama
   /api/show, or the size already returned when models were listed).
3. A previous card from this same Mac, and only if it recorded a real
   resident size. Listener-only readings (tens of MB) are ignored.
4. A last-resort guess from the model name. That guess is labeled as
   not measured here. The comparison is still against this Mac's RAM.

Context cache is added only when two local facts are both known:
the weight file's architecture, and the cache type in this engine's
own settings. A 35B model on a server set to 262144 tokens is not the
same load as the same model on a server set to 8192.
"""

from __future__ import annotations

import json
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

from open_model_card.engines import REGISTRY


MODEL_SEARCH_ROOTS: dict[str, list[Path]] = {
    "llamacpp": [
        Path.home() / ".hermes" / "models",
        Path.home() / "models",
    ],
    "ollama": [],  # content-addressed blobs; size comes from the Ollama API
    "omlx": [
        Path.home() / ".omlx" / "models",
    ],
    "lmstudio": [
        Path.home() / ".cache" / "lm-studio" / "models",
        Path.home() / ".lmstudio" / "models",
        Path.home() / "Library" / "Application Support" / "LM Studio" / "models",
    ],
}

WEIGHT_EXTENSIONS = {".gguf", ".bin", ".safetensors"}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__"}

# llama.cpp KV cache block sizes, in bytes per element.
# q8_0 is 32 int8 values plus one fp16 scale: 34/32.
_CACHE_BPE = {
    "f32": 4.0,
    "f16": 2.0,
    "bf16": 2.0,
    "q8_0": 34 / 32,
    "q5_1": 24 / 32,
    "q5_0": 22 / 32,
    "q4_1": 20 / 32,
    "q4_0": 18 / 32,
}

# Name-only fallback. Used only when this Mac has no file and no engine size.
_QUANT_BPE = (
    (re.compile(r"q2|iq2|2[-_]?bit", re.I), 0.35, "Q2"),
    (re.compile(r"q3|iq3|3[-_]?bit", re.I), 0.45, "Q3"),
    (re.compile(r"q4|iq4|4[-_]?bit", re.I), 0.55, "Q4"),
    (re.compile(r"q5|iq5|5[-_]?bit", re.I), 0.70, "Q5"),
    (re.compile(r"q6|iq6|6[-_]?bit", re.I), 0.80, "Q6"),
    (re.compile(r"q8|iq8|8[-_]?bit", re.I), 1.0, "Q8"),
    (re.compile(r"bf16|f16|fp16|16[-_]?bit", re.I), 2.0, "F16"),
    (re.compile(r"f32|fp32|32[-_]?bit", re.I), 4.0, "F32"),
)
_PARAM_RE = re.compile(r"(?<![A-Za-z])(\d+(?:\.\d+)?)\s*[Bb]\b")

# Past cards below this recorded the listener, not the weights.
_MIN_MEASURED_RSS_MB = 512


@dataclass
class Prediction:
    """RAM cost of loading one model on this machine."""

    model_id: str
    family: str
    bytes_predicted: int | None
    source: str  # engine-api / file-size / past-report / name-estimate / none
    detail: str = ""
    confidence: str = "none"  # high / medium / low / none
    parts: dict = field(default_factory=dict)


def predict(
    model_id: str,
    family: str,
    url: str,
    key: str | None,
    known_size_bytes: int | None = None,
    reports_dir: Path | str | None = None,
) -> Prediction:
    """Estimate resident RAM for `model_id` on the engine at `url`, on this Mac."""
    profile = _engine_profile(family, model_id)
    weights, weight_source, weight_detail, weight_path = _weights(
        model_id, family, url, key, known_size_bytes, profile, reports_dir,
    )
    if weights is None:
        note = _unused_history_note(model_id, reports_dir)
        return Prediction(
            model_id=model_id,
            family=family,
            bytes_predicted=None,
            source="none",
            confidence="none",
            detail=(weight_detail or "no size measured on this Mac") + note,
        )

    parts: dict = {"weights_bytes": weights, "weight_path": weight_path}
    total = weights
    detail_bits = [weight_detail]

    # A past card or a loaded-server reading is already resident. Do not
    # add a formula on top of a measurement.
    already_resident = weight_source == "past-report"
    if weight_source == "engine-api" and weight_path:
        try:
            file_bytes = Path(weight_path).stat().st_size
        except OSError:
            file_bytes = 0
        if file_bytes and weights > int(file_bytes * 1.25):
            already_resident = True

    if not already_resident:
        kv = _context_cache_bytes(weight_path, profile)
        if kv:
            parts["kv_bytes"] = kv["bytes"]
            parts["ctx"] = kv["ctx"]
            parts["cache_type"] = kv["cache_type"]
            total += kv["bytes"]
            detail_bits.append(kv["detail"])
        elif profile.get("ctx") and not profile.get("cache_type"):
            detail_bits.append(
                f"this server caps context at {profile['ctx']} tokens; "
                "context cache was not added because the cache type is not recorded"
            )
        mmproj = profile.get("mmproj")
        if mmproj and Path(mmproj).is_file() and "mmproj" not in Path(weight_path or "").name.lower():
            try:
                extra = Path(mmproj).stat().st_size
            except OSError:
                extra = 0
            if extra > 0:
                parts["mmproj_bytes"] = extra
                total += extra
                detail_bits.append(f"{_gb(extra)} vision file on this Mac")
        if weight_source != "name-estimate":
            compute = _compute_allowance(weights)
            parts["compute_bytes"] = compute
            total += compute
            detail_bits.append(f"{_gb(compute)} compute allowance (not measured)")

    confidence = "low" if weight_source == "name-estimate" else "high"
    if weight_source == "file-size" and "kv_bytes" not in parts and not already_resident:
        confidence = "medium"
    return Prediction(
        model_id=model_id,
        family=family,
        bytes_predicted=total,
        source=weight_source,
        confidence=confidence,
        detail="; ".join(bit for bit in detail_bits if bit),
        parts=parts,
    )


def _weights(
    model_id: str,
    family: str,
    url: str,
    key: str | None,
    known_size_bytes: int | None,
    profile: dict,
    reports_dir: Path | str | None,
) -> tuple[int | None, str, str, str | None]:
    adapter = REGISTRY.get(family)
    if adapter is not None and hasattr(adapter, "model_size"):
        try:
            n = adapter.model_size(url, model_id, key)
        except Exception:
            n = None
        if n and n > 0:
            return int(n), "engine-api", "size reported by the server on this Mac", profile.get("model_path")

    if known_size_bytes:
        try:
            n = int(known_size_bytes)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            return n, "engine-api", "size reported when this Mac listed the model", profile.get("model_path")

    found = _find_weights(model_id, family, profile)
    if found:
        nbytes, label = found
        return nbytes, "file-size", f"{_gb(nbytes)} of weights on this Mac ({Path(label).name})", label

    past = _past_on_this_machine(model_id, reports_dir)
    if past:
        return past

    guessed = _estimate_from_name(model_id)
    if guessed:
        nbytes, detail = guessed
        return nbytes, "name-estimate", detail + ". Not measured on this Mac", None
    return None, "none", "no weight file on this Mac and the server did not report a size", None


def _find_weights(model_id: str, family: str, profile: dict) -> tuple[int, str] | None:
    explicit = profile.get("model_path")
    if explicit:
        path = Path(explicit)
        if path.is_file() and path.suffix.lower() in WEIGHT_EXTENSIONS:
            try:
                return path.stat().st_size, str(path)
            except OSError:
                pass
        if path.is_dir():
            total = _sum_weight_dir(path)
            if total:
                return total, str(path)

    roots = list(MODEL_SEARCH_ROOTS.get(family, []))
    for extra in profile.get("extra_roots") or []:
        roots.append(Path(extra))
    best: tuple[int, str] | None = None
    seen: set[Path] = set()
    for root in roots:
        root = Path(root)
        if root in seen or not root.is_dir():
            continue
        seen.add(root)
        for path in root.rglob("*"):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            if path.is_dir() and _name_match(model_id, path.name):
                total = _sum_weight_dir(path)
                if total and (best is None or total > best[0]):
                    best = (total, str(path))
            elif path.is_file() and path.suffix.lower() in WEIGHT_EXTENSIONS and _name_match(model_id, path.stem):
                if "mmproj" in path.name.lower():
                    continue
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                if best is None or size > best[0]:
                    best = (size, str(path))
    return best


def _sum_weight_dir(path: Path) -> int:
    total = 0
    for child in path.rglob("*"):
        if not child.is_file() or child.suffix.lower() not in WEIGHT_EXTENSIONS:
            continue
        if "mmproj" in child.name.lower():
            continue
        try:
            total += child.stat().st_size
        except OSError:
            continue
    return total


def _context_cache_bytes(weight_path: str | None, profile: dict) -> dict | None:
    ctx = profile.get("ctx")
    cache_k = profile.get("cache_k") or profile.get("cache_type")
    cache_v = profile.get("cache_v") or cache_k
    if not ctx or not cache_k or not cache_v or not weight_path:
        return None
    if not str(weight_path).lower().endswith(".gguf"):
        return None
    arch = _gguf_arch(Path(weight_path))
    if not arch:
        return None
    layers = arch.get("block_count")
    kv_heads = arch.get("head_count_kv")
    head_dim = arch.get("key_length")
    if not layers or not kv_heads or not head_dim:
        return None
    # Do not ask for more context than the file itself was built for.
    file_ctx = arch.get("context_length")
    used_ctx = min(int(ctx), int(file_ctx)) if file_ctx else int(ctx)
    nbytes = kv_bytes(used_ctx, int(layers), int(kv_heads), int(head_dim), str(cache_k), str(cache_v))
    if not nbytes:
        return None
    return {
        "bytes": nbytes,
        "ctx": used_ctx,
        "cache_type": f"{cache_k}/{cache_v}",
        "detail": (
            f"{_gb(nbytes)} context cache "
            f"({used_ctx} tokens, {cache_k} cache, from this server's settings on this Mac)"
        ),
    }


def kv_bytes(n_ctx: int, n_layers: int, n_kv_heads: int, head_dim: int, cache_k: str, cache_v: str) -> int | None:
    """KV cache bytes for one engine configuration. None if the cache type is unknown."""
    bk = _CACHE_BPE.get(cache_k.lower())
    bv = _CACHE_BPE.get(cache_v.lower())
    if bk is None or bv is None:
        return None
    per = n_ctx * n_layers * n_kv_heads * head_dim
    return int(per * bk + per * bv)


def _compute_allowance(weight_bytes: int) -> int:
    """Small labeled allowance for compute buffers. Not a measurement."""
    five_pct = int(weight_bytes * 0.05)
    floor = 256 * 1024 * 1024
    cap = 1024 * 1024 * 1024
    return max(floor, min(cap, five_pct))


def _engine_profile(family: str, model_id: str) -> dict:
    if family == "llamacpp":
        return _llamacpp_profile(model_id)
    if family == "omlx":
        return _omlx_profile()
    return {}


def _llamacpp_profile(model_id: str) -> dict:
    path = Path.home() / ".hermes" / "runtimes" / "llamacpp" / "presets.ini"
    sections = _read_ini(path)
    chosen = _match_section(sections, model_id)
    if not chosen:
        return {}
    cache_k = (chosen.get("cache-type-k") or "").strip()
    cache_v = (chosen.get("cache-type-v") or "").strip()
    return {
        "ctx": _as_int(chosen.get("ctx-size")),
        "cache_type": cache_k or cache_v or None,
        "cache_k": cache_k or None,
        "cache_v": cache_v or cache_k or None,
        "model_path": chosen.get("model") or None,
        "mmproj": chosen.get("mmproj") or None,
    }


def _omlx_profile() -> dict:
    path = Path.home() / ".omlx" / "settings.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    raw_sampling = data.get("sampling")
    sampling = raw_sampling if isinstance(raw_sampling, dict) else {}
    raw_model = data.get("model")
    model = raw_model if isinstance(raw_model, dict) else {}
    roots: list[str] = []
    if model.get("model_dir"):
        roots.append(str(model["model_dir"]))
    for item in model.get("model_dirs") or []:
        roots.append(str(item))
    return {
        "ctx": _as_int(sampling.get("max_context_window")),
        "cache_type": None,
        "extra_roots": roots,
    }


def _read_ini(path: Path) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    sections: dict[str, dict[str, str]] = {}
    current: str | None = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, {})
            continue
        if current and "=" in line:
            key, value = line.split("=", 1)
            sections[current][key.strip()] = value.strip()
    return sections


def _match_section(sections: dict[str, dict[str, str]], model_id: str) -> dict[str, str] | None:
    target = _norm(model_id)
    if not target:
        return None
    for name, vals in sections.items():
        if _norm(name) == target:
            return vals
    for name, vals in sections.items():
        if _name_match(model_id, name):
            return vals
    return None


def _gguf_arch(path: Path) -> dict | None:
    """Read architecture fields from a local GGUF. Does not load weights."""
    try:
        handle = path.open("rb")
    except OSError:
        return None
    try:
        magic = handle.read(4)
        if magic != b"GGUF":
            return None
        version = _u32(handle)
        if version is None or version < 2:
            return None
        _u64(handle)  # tensor count
        n_kv = _u64(handle)
        if n_kv is None:
            return None
        found: dict[str, object] = {}
        for _ in range(n_kv):
            key = _gguf_string(handle)
            vtype = _u32(handle)
            if key is None or vtype is None:
                break
            value = _gguf_value(handle, vtype, keep=_gguf_keep(key))
            if value is None and vtype not in (8, 9):
                break
            if _gguf_keep(key) and value is not None:
                found[key] = value
            if _arch_ready(found):
                break
    except (OSError, struct.error):
        return None
    finally:
        handle.close()
    arch = found.get("general.architecture")
    if not isinstance(arch, str):
        return None
    prefix = arch + "."
    head_count = _as_int(found.get(prefix + "attention.head_count"))
    embedding = _as_int(found.get(prefix + "embedding_length"))
    key_length = _as_int(found.get(prefix + "attention.key_length"))
    if key_length is None and head_count and embedding and embedding % head_count == 0:
        key_length = embedding // head_count
    return {
        "architecture": arch,
        "block_count": _as_int(found.get(prefix + "block_count")),
        "head_count_kv": _as_int(found.get(prefix + "attention.head_count_kv")) or head_count,
        "key_length": key_length,
        "context_length": _as_int(found.get(prefix + "context_length")),
    }


def _arch_ready(found: dict) -> bool:
    arch = found.get("general.architecture")
    if not isinstance(arch, str):
        return False
    prefix = arch + "."
    needed = ("block_count", "attention.head_count_kv", "attention.key_length", "context_length")
    return all(prefix + name in found for name in needed)


def _gguf_keep(key: str) -> bool:
    return key == "general.architecture" or key.endswith((
        ".block_count",
        ".attention.head_count",
        ".attention.head_count_kv",
        ".attention.key_length",
        ".embedding_length",
        ".context_length",
    ))


def _u32(handle) -> int | None:
    raw = handle.read(4)
    if len(raw) != 4:
        return None
    return struct.unpack("<I", raw)[0]


def _u64(handle) -> int | None:
    raw = handle.read(8)
    if len(raw) != 8:
        return None
    return struct.unpack("<Q", raw)[0]


def _gguf_string(handle) -> str | None:
    n = _u64(handle)
    if n is None:
        return None
    if n > 50_000_000:
        if n <= 2_000_000_000:
            handle.seek(n, 1)
        return None
    raw = handle.read(n)
    if len(raw) != n:
        return None
    return raw.decode("utf-8", "replace")


def _gguf_value(handle, vtype: int, keep: bool):
    fixed = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    if vtype == 8:
        return _gguf_string(handle)
    if vtype == 9:
        et = _u32(handle)
        count = _u64(handle)
        if et is None or count is None:
            return None
        if et == 8:
            for _ in range(count):
                if _gguf_string(handle) is None and handle.tell() == 0:
                    return None
            return None
        size = fixed.get(et)
        if size is None:
            return None
        handle.seek(count * size, 1)
        return None
    size = fixed.get(vtype)
    if size is None:
        return None
    raw = handle.read(size)
    if len(raw) != size:
        return None
    if not keep:
        return True
    fmt = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<B", 10: "<Q", 11: "<q", 12: "<d"}[vtype]
    return struct.unpack(fmt, raw)[0]


def _past_on_this_machine(model_id: str, reports_dir: Path | str | None) -> tuple[int, str, str, None] | None:
    if not reports_dir:
        return None
    root = Path(reports_dir)
    if not root.is_dir():
        return None
    try:
        from open_model_card.report import machine_fingerprint
        host = machine_fingerprint().get("hostname_hash")
    except Exception:
        host = None
    if not host:
        return None
    best: tuple[str, int] | None = None
    for path in sorted(root.glob("*.json")):
        if path.name in {"bundle.json"}:
            continue
        try:
            card = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(card, dict):
            continue
        if (card.get("machine") or {}).get("hostname_hash") != host:
            continue
        mid = (card.get("model") or {}).get("id") or ""
        if mid and not _name_match(model_id, str(mid)):
            continue
        if not mid and _norm(model_id) not in _norm(path.stem):
            continue
        rss = (card.get("memory") or {}).get("rss_mb")
        if not isinstance(rss, (int, float)) or rss < _MIN_MEASURED_RSS_MB:
            continue
        stamp = path.name
        nbytes = int(rss * 1024 * 1024)
        if best is None or stamp > best[0]:
            best = (stamp, nbytes)
    if not best:
        return None
    return best[1], "past-report", f"measured {_gb(best[1])} resident on this Mac in {best[0]}", None


def _unused_history_note(model_id: str, reports_dir: Path | str | None) -> str:
    if not reports_dir or not Path(reports_dir).is_dir():
        return ""
    for path in Path(reports_dir).glob("*.json"):
        if model_id and _norm(model_id) in _norm(path.stem):
            return " Saved cards on this Mac did not record a usable resident size."
    return ""


def _estimate_from_name(model_id: str) -> tuple[int, str] | None:
    found = [float(n) for n in _PARAM_RE.findall(model_id)]
    if not found:
        return None
    params_b = max(found)
    bpe, label = _quant_from_name(model_id)
    nbytes = int(params_b * 1_000_000_000 * bpe)
    quant_bit = label if label != "Q4 assumed" else "quant not in the name, assumed Q4"
    return nbytes, f"guessed from the name ({params_b:g}B, {quant_bit})"


def _quant_from_name(model_id: str) -> tuple[float, str]:
    for pattern, bpe, label in _QUANT_BPE:
        if pattern.search(model_id):
            return bpe, label
    return 0.55, "Q4 assumed"


def _name_match(model_id: str, candidate: str) -> bool:
    a = _norm(model_id)
    b = _norm(candidate)
    if len(a) < 6 or len(b) < 6:
        return False
    return a == b or a in b or b in a


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _as_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    try:
        return int(float(text))
    except ValueError:
        return None


def _gb(nbytes: int | None) -> str:
    if not nbytes:
        return "?"
    return f"{nbytes / 1024 ** 3:.1f} GB"


def os_cushion_mb(total_mb: float | None) -> float:
    """RAM to leave for the OS, scaled to this machine. About 8%, clamped."""
    if not total_mb or total_mb <= 0:
        return 4096
    return max(1024, min(6144, total_mb * 0.08))


def fits(predicted_bytes: int | None, free_mb: float | None, headroom_mb: float = 4096) -> dict:
    """Decide whether a test should be allowed to run.

    Returns {ok, reason, predicted_mb, headroom_mb}.
    """
    if predicted_bytes is None:
        return {"ok": False, "reason": "don't know the size; cannot decide", "predicted_mb": None, "headroom_mb": headroom_mb}
    if free_mb is None:
        return {"ok": False, "reason": "don't know free RAM; cannot decide", "predicted_mb": round(predicted_bytes / 1048576, 1), "headroom_mb": headroom_mb}
    predicted_mb = predicted_bytes / 1048576
    required = predicted_mb + headroom_mb
    if free_mb < required:
        gap = required - free_mb
        return {"ok": False, "reason": f"need {required:.0f} MB free, have {free_mb:.0f} MB (short {gap:.0f} MB)", "predicted_mb": round(predicted_mb, 1), "headroom_mb": headroom_mb}
    spare = free_mb - required
    verdict = "ok" if spare > 4096 else "tight"
    return {"ok": True, "reason": verdict, "predicted_mb": round(predicted_mb, 1), "headroom_mb": headroom_mb, "spare_mb": round(spare, 1)}


def assess(
    pred: Prediction,
    *,
    total_mb: float | None,
    free_mb: float | None,
    pressure: str = "unknown",
    page_size: int | None = None,
) -> dict:
    """Fit verdict for this machine. The message cites local numbers only."""
    cushion = os_cushion_mb(total_mb)
    base = fits(pred.bytes_predicted, free_mb, headroom_mb=cushion)
    predicted_mb = None if pred.bytes_predicted is None else pred.bytes_predicted / 1048576
    machine = _machine_clause(total_mb, free_mb, pressure)
    if pred.bytes_predicted is None:
        verdict = "unknown"
        message = (
            f"{machine} This model was not measured on this Mac. "
            "No weight file matched the name, and the server did not report a size. "
            "Go anyway to load it once — the next result will record real memory use here."
        )
    else:
        need = _gb(pred.bytes_predicted)
        how = pred.detail or "size source not recorded"
        required = (predicted_mb or 0) + cushion
        if total_mb is not None and required > total_mb:
            verdict = "wont_fit"
            message = (
                f"Will not fit on this Mac. Needs about {need} ({how}). "
                f"{machine} That is more than this Mac has, even with other apps closed."
            )
        elif free_mb is None:
            verdict = "unknown"
            message = (
                f"Needs about {need} ({how}). {machine} "
                "Available memory could not be read, so fit was not decided."
            )
        elif free_mb < required:
            gap_gb = (required - free_mb) / 1024
            verdict = "needs_room"
            if pred.confidence == "low":
                message = (
                    f"Likely does not fit in the memory free right now. "
                    f"The name suggests about {need} ({how}). {machine} "
                    "That guess is not a measurement on this Mac."
                )
            else:
                message = (
                    f"Does not fit in the memory free right now. Needs about {need} ({how}). "
                    f"{machine} Short about {gap_gb:.1f} GB after leaving {cushion / 1024:.1f} GB for the system. "
                    "It can still fit on this Mac if other apps release that memory."
                )
        else:
            spare = free_mb - required
            verdict = "tight" if spare <= cushion else "fits"
            lead = "Fits, but tight." if verdict == "tight" else "Fits on this Mac right now."
            if pred.confidence == "low":
                lead = "Likely fits, but the size was guessed from the name, not measured on this Mac."
            message = f"{lead} Needs about {need} ({how}). {machine}"
    if pred.confidence == "low" and verdict == "wont_fit":
        message = (
            f"The name suggests this will not fit on this Mac ({pred.detail}). {machine} "
            "That size was not measured here."
        )
    base.update({
        "verdict": verdict,
        "message": message,
        "source": pred.source,
        "confidence": pred.confidence,
        "detail": pred.detail,
        "page_size": page_size,
        "total_ram_mb": total_mb,
        "free_ram_mb": free_mb,
        "pressure": pressure,
        "cushion_mb": round(cushion, 1),
        "parts": pred.parts,
    })
    # A guess must not look like a measured pass/fail.
    if pred.confidence == "low":
        base["ok"] = False
        base["reason"] = "name guess only; not measured on this Mac"
    return base


def _machine_clause(total_mb: float | None, free_mb: float | None, pressure: str) -> str:
    total = f"{total_mb / 1024:.0f} GB" if total_mb else "an unknown amount of RAM"
    free = f"{free_mb / 1024:.1f} GB available now" if free_mb is not None else "available memory unknown"
    pressure_bit = ""
    if pressure in {"warn", "critical"}:
        pressure_bit = f", memory pressure {pressure}"
    return f"This Mac has {total}, {free}{pressure_bit}."
