"""System snapshot: RAM, GPU (macOS) and models served by Splash."""

import http.client
import json
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

# Splash écoute uniquement sur loopback (FINDINGS.md §2) ; la clé API vit hors dépôt.
SPLASH_BASE = "http://127.0.0.1:8070"
SPLASH_KEY_FILE = Path.home() / ".splashdash" / "splash.key"

# Loopback : ignorer d'éventuelles variables http_proxy de l'environnement (même
# opener que collector_splash.py) — sinon /api/system et /api/models/loaded
# perdraient Splash dès qu'un proxy est configuré dans l'environnement.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Cache TTL court : /api/system lance 3 sous-processus (sysctl, vm_stat, ioreg) + 2 appels
# HTTP Splash et est appelé toutes les 10 s par chaque onglet ouvert.
CACHE_TTL_SEC = 3.0
_cache = {}  # name -> (expires_at_monotonic, value)
_cache_lock = threading.Lock()


def _cached(name, fn, ttl=CACHE_TTL_SEC):
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(name)
        if entry is not None and now < entry[0]:
            return entry[1]
    value = fn()
    with _cache_lock:
        _cache[name] = (time.monotonic() + ttl, value)
    return value


def _run(cmd, timeout=10):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return out.stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _ram():
    """Return {total, used, free} in GB from vm_stat + sysctl."""
    total_b = 0
    try:
        total_b = int(_run(["sysctl", "-n", "hw.memsize"]).strip() or 0)
    except ValueError:
        pass

    page_size = 4096
    pages = {}
    for line in _run(["vm_stat"]).splitlines():
        if "page size of" in line:
            try:
                page_size = int(line.split("page size of")[1].split("bytes")[0].strip())
            except (ValueError, IndexError):
                pass
            continue
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        num = rest.strip().split(".")[0]
        if not num.isdigit():
            continue
        pages[key.strip().lower()] = int(num)

    # Exact keys from vm_stat (substring matching would catch "inactive"/"reactivated").
    used = (pages.get("pages active", 0)
            + pages.get("pages wired down", 0)
            + pages.get("pages occupied by compressor", 0))
    free = pages.get("pages free", 0) + pages.get("pages inactive", 0)

    scale = page_size / 1073741824.0
    return {
        "total": round(total_b / 1073741824.0, 1),
        "used": round(used * scale, 1),
        "free": round(free * scale, 1),
    }


def _gpu():
    """Return {util, renderer, model} GPU stats via ioreg (no sudo needed).

    Reads "Device Utilization %" from the IOAccelerator registry entry
    (the "model" lookup is restricted to the text after that marker).
    Returns {} on any failure so /api/system never breaks.
    """
    out = _run(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"], timeout=3)
    if not out:
        return {}
    m = re.search(r'"Device Utilization %"?\s*=\s*(\d+)', out)
    if not m:
        return {}
    renderer = re.search(r'"Renderer Utilization %"?\s*=\s*(\d+)', out)
    # La clé "model" (ex. "Apple M5 Ultra") suit le bloc PerformanceStatistics :
    # chercher après "Device Utilization %" pour ne pas capter une autre clé
    # "model" d'une entrée voisine.
    stats_at = out.find('"Device Utilization %')
    model = re.search(r'"model"\s*=\s*"([^"]+)"', out[stats_at:] if stats_at >= 0 else out)
    return {
        "util": max(0, min(100, int(m.group(1)))),
        "renderer": int(renderer.group(1)) if renderer else None,
        "model": model.group(1) if model else "",
    }


def _splash_get(path, key="", timeout=2.0):
    req = urllib.request.Request(SPLASH_BASE + path, headers={"Accept": "application/json"})
    if key:
        req.add_header("Authorization", "Bearer " + key)
    with _OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _read_splash_key():
    try:
        return SPLASH_KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _models_loaded_uncached():
    """Return the model(s) served by Splash (GET /v1/models, auth Bearer).

    La clé API Splash est lue dans ~/.splashdash/splash.key (chmod 600, hors dépôt).
    En cas de clé absente/refusée ou serveur arrêté : liste vide, jamais d'exception.
    """
    key = _read_splash_key()
    if not key:
        return []
    try:
        data = _splash_get("/v1/models", key)
    except (OSError, ValueError, http.client.HTTPException):
        return []
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    try:
        ready = _splash_get("/ready").get("status") == "ready"
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        ready = None
    status = "ready" if ready else ("starting" if ready is False else "loaded")
    result = []
    for m in items:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        reasoning = m.get("reasoning") if isinstance(m.get("reasoning"), dict) else {}
        result.append({
            "model": m.get("id"),
            "display": m.get("id"),
            "status": status,
            "context_length": m.get("context_length") or m.get("max_model_len"),
            "vision": m.get("vision"),
            "input_modalities": m.get("input_modalities") or [],
            "efforts": reasoning.get("efforts") or [],
            "owned_by": m.get("owned_by"),
        })
    return result


def models_loaded():
    """Modèles servis par Splash (cache TTL 3 s)."""
    return _cached("models", _models_loaded_uncached)


def _snapshot_uncached():
    # Via models_loaded() (cache TTL 3 s), pas _models_loaded_uncached() :
    # sinon chaque snapshot relance 2 appels HTTP Splash et le cache est court-circuité.
    return {"ram": _ram(), "gpu": _gpu(), "models": models_loaded()}


def snapshot():
    """Snapshot système complet (cache TTL 3 s)."""
    return _cached("snapshot", _snapshot_uncached)


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))
