"""jev-router adapter — read-only health, model discovery, residency.

Deliberately no unload: the router owns model residency and this adapter must
not create unload-side effects. Change routing policy is never touched.
"""

from __future__ import annotations

import json

from open_model_card.client import EndpointError, _request, server_root
from open_model_card.engines import EngineAdapter, ModelInfo, ProbeResult, UnloadResult


class JevRouterAdapter(EngineAdapter):
    name = "jev-router"
    family = "jevrouter"

    def probe(self, url: str, key: str | None, timeout: float = 5.0) -> ProbeResult:
        root = server_root(url)
        try:
            status, raw = _request(root + "/health", None, key or "", timeout)
        except EndpointError as exc:
            return ProbeResult(reachable=False, detail="health unavailable")
        if status != 200:
            return ProbeResult(reachable=False, detail=f"health HTTP {status}")
        try:
            body = json.loads(raw.decode())
        except (ValueError, UnicodeError):
            return ProbeResult(reachable=False, detail="health not JSON")
        detail = "ok" if isinstance(body, dict) and body.get("ok") else "health reported not ok"
        return ProbeResult(reachable=bool(isinstance(body, dict) and body.get("ok")), detail=detail)

    def list_models(self, url: str, key: str | None, timeout: float = 15.0) -> list[ModelInfo]:
        try:
            status, raw = _request(url.rstrip("/") + "/models", None, key or "", timeout)
            if status != 200:
                return []
            body = json.loads(raw.decode())
        except (EndpointError, ValueError, UnicodeError, OSError):
            return []
        rows = body.get("data") if isinstance(body, dict) else None
        out = []
        for row in rows or []:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
                out.append(ModelInfo(id=row["id"], extra={"owned_by": row.get("owned_by")}))
        return out

    def is_loaded(self, url: str, model_id: str, key: str | None, timeout: float = 5.0) -> bool:
        try:
            status, raw = _request(server_root(url) + "/residency", None, key or "", timeout)
            if status != 200:
                return False
            body = json.loads(raw.decode())
        except (EndpointError, ValueError, UnicodeError, OSError):
            return False
        residents = body.get("residents") if isinstance(body, dict) else None
        return any(isinstance(r, dict) and r.get("model") == model_id for r in residents or [])

    def unload(self, url: str, model_id: str, key: str | None, timeout: float = 60.0) -> UnloadResult:
        return UnloadResult(attempted=False, unloaded=False,
                            detail="jev-router owns residency; adapter never unloads")