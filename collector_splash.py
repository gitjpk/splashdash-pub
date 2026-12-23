"""Poll Splash GET /status and persist time-series samples (metric sampler).

Splash expose un gros JSON de télémétrie sur http://127.0.0.1:8070/status (auth par
clé API lue dans ~/.splashdash/splash.key, hors dépôt). Les compteurs de ce JSON
sont « since engine start » (cumulés depuis le démarrage du moteur) : ce collecteur
les différencie à chaque tick et stocke donc des DELTAS dans la table
`metrics_samples` de ~/.splashdash/history.db, jamais les cumuls (sauf quelques
gauges instantanés comme decode_tokens_per_second / hit_rate / octets mémoire).

Boucle : polling toutes les POLL_SEC secondes (1,5 s), timeout court, backoff
exponentiel plafonné (1,5 → 3 → 6 → 12 → 24 → 30 s) quand /status échoue. Chaque
échec est aussi écrit comme échantillon `splash_up=0` avec le message d'erreur,
pour que les graphes montrent les trous au lieu de mentir.

Détection de redémarrage moteur : /status.instance.started_at change (ou un
compteur recule) → `engine_restart=1`, deltas non calculés pour cet échantillon,
baseline réinitialisée.

Le module tient aussi un snapshot live du dernier /status (thread-safe) exposé
par server.py via /api/summary (clé `splash`) et /api/splash. Aucun secret n'est
jamais logué ni renvoyé (la clé n'est que dans l'en-tête HTTP sortant).
"""

import copy
import http.client
import json
import math
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import store

SPLASH_BASE = "http://127.0.0.1:8070"
SPLASH_KEY_FILE = Path.home() / ".splashdash" / "splash.key"

POLL_SEC = 1.5
MAX_BACKOFF_SEC = 30.0
TIMEOUT_SEC = 2.5
# /status fait ~18 Ko ; borne dure de lecture pour ne pas avaler n'importe quoi.
MAX_STATUS_BYTES = 8 * 1024 * 1024
# Purge des vieux échantillons (1,5 s → ~57 600 lignes/jour) : 14 jours.
RETENTION_SEC = 14 * 86400
PRUNE_EVERY = 256

# Loopback : ignorer d'éventuelles variables http_proxy de l'environnement.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_TTFT_PARTS = ("own_prefill", "claim_wait", "decode", "other_prefill", "unit_wait", "rest")

# État partagé entre le thread de collecte et les handlers HTTP.
_LOCK = threading.Lock()
_STATE = {
    "status": "starting",
    "poll_sec": POLL_SEC,
    "last_ok_ts": None,
    "last_sample_ts": None,
    "last_error": None,
    "last_error_ts": None,
    "failures": 0,
    "consecutive_failures": 0,
    "samples": 0,
    "db_samples": 0,
    "engine_restarts": 0,
}
_SNAPSHOT = None  # dernier snapshot live normalisé (dict) ou None


# ---------- petites aides de lecture défensive du JSON ----------

def _num(value, default=None):
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return default


def _int(value, default=None):
    num = _num(value)
    return int(num) if num is not None else default


def _get(obj, *path, default=None):
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
    return default if cur is None else cur


def _pct(value):
    """p50/p95 d'un sous-objet {p50, p95, ...} -> (p50, p95)."""
    if not isinstance(value, dict):
        return None, None
    return _num(value.get("p50")), _num(value.get("p95"))


def _sub(obj, key):
    """Sous-objet dict ou {} (jamais None : le résultat est toujours .get()-able)."""
    value = obj.get(key) if isinstance(obj, dict) else None
    return value if isinstance(value, dict) else {}


def _any_decrease(cur, prev):
    for key, value in cur.items():
        before = prev.get(key)
        if isinstance(value, (int, float)) and isinstance(before, (int, float)):
            if not isinstance(value, bool) and value < before:
                return True
    return False


def _bool_int(value):
    if value is None:
        return None
    return 1 if value else 0


def read_key():
    """Clé API Splash (jamais imprimée). Relue à chaque tick (rotation possible)."""
    try:
        return SPLASH_KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _fetch_status(key, timeout=TIMEOUT_SEC):
    req = urllib.request.Request(
        SPLASH_BASE + "/status",
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + key,
            "x-api-key": key,
        },
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read(MAX_STATUS_BYTES)
    if len(raw) >= MAX_STATUS_BYTES:
        raise ValueError("status too large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("unexpected status payload")
    return data


# ---------- extraction ----------

def extract_row(status, now):
    """Transforme un /status brut en (row, counters).

    row : colonnes gauges de metrics_samples (deltas à None).
    counters : compteurs cumulés « since engine start » pour le calcul des deltas.
    """
    metrics = status.get("metrics") if isinstance(status.get("metrics"), dict) else {}
    reqs = status.get("requests") if isinstance(status.get("requests"), dict) else {}
    cache = status.get("cache") if isinstance(status.get("cache"), dict) else {}
    mem = status.get("memory_actual") if isinstance(status.get("memory_actual"), dict) else {}
    gov = status.get("memory_governor") if isinstance(status.get("memory_governor"), dict) else {}
    kv = status.get("kv") if isinstance(status.get("kv"), dict) else {}
    sched = status.get("scheduler") if isinstance(status.get("scheduler"), dict) else {}
    transport = status.get("transport") if isinstance(status.get("transport"), dict) else {}
    gpu_share = status.get("gpu_share") if isinstance(status.get("gpu_share"), dict) else {}
    instance = status.get("instance") if isinstance(status.get("instance"), dict) else {}
    ttft_parts = metrics.get("ttft_parts_ms") if isinstance(metrics.get("ttft_parts_ms"), dict) else {}

    active = status.get("active_requests")
    active = active if isinstance(active, list) else []
    phases = {}
    for item in active:
        if isinstance(item, dict):
            phase = str(item.get("phase") or "unknown")
            phases[phase] = phases.get(phase, 0) + 1
    active_prefill = phases.get("prefill", 0) + phases.get("prefilling", 0)
    active_decode = phases.get("decode", 0) + phases.get("decoding", 0)

    row = {
        "ts": round(now, 3),
        "splash_up": 1,
        "error": None,
        "engine_started_at": _num(instance.get("started_at")),
        "engine_restart": 0,
        "ready": _bool_int(status.get("ready")),
        "schema_version": _int(status.get("schema_version")),
        "memory_pressure": status.get("memory_pressure"),
        "thermal_state": status.get("thermal_state"),
        "gpu_share_percent": _num(gpu_share.get("percent")),
        "gpu_share_paused_ms": _num(gpu_share.get("paused_ms")),

        # jauges moteur (valeurs telles que /status les donne)
        "decode_tps": _num(metrics.get("decode_tokens_per_second")),
        "prefill_tps": _num(metrics.get("prefill_tokens_per_second")),
        "draft_acceptance_rate": _num(metrics.get("draft_acceptance_rate")),
        "capacity_failures": _int(metrics.get("capacity_failures")),
        "metal_failures": _int(metrics.get("metal_failures")),
        "current_decode_batch": _int(metrics.get("current_decode_batch")),
        "current_prefill_batch": _int(metrics.get("current_prefill_batch")),

        # latences (cumulées since engine start, percentiles moteur)
        "ttft_p50_ms": _num(_sub(metrics, "ttft_ms").get("p50")),
        "ttft_p95_ms": _num(_sub(metrics, "ttft_ms").get("p95")),
        "ttft_samples": _int(_sub(metrics, "ttft_ms").get("samples")),
        "itl_p50_ms": _num(_sub(metrics, "itl_ms").get("p50")),
        "itl_p95_ms": _num(_sub(metrics, "itl_ms").get("p95")),
        "gap_p50_ms": _num(_sub(metrics, "decode_gap_ms").get("p50")),
        "gap_p95_ms": _num(_sub(metrics, "decode_gap_ms").get("p95")),
        "gap_p99_ms": _num(_sub(metrics, "decode_gap_ms").get("p99")),
        "gap_max_ms": _num(_sub(metrics, "decode_gap_ms").get("max")),
        "gap_samples": _int(_sub(metrics, "decode_gap_ms").get("samples")),

        # occupation
        "active_requests": len(active),
        "active_prefill": active_prefill,
        "active_decode": active_decode,
        "active_other": max(0, len(active) - active_prefill - active_decode),
        "active_phases": json.dumps(phases, sort_keys=True),
        "sched_queued": _int(sched.get("queued")),
        "sched_waiting_resources": _int(sched.get("waiting_resources")),
        "sched_waiting_prefix": _int(sched.get("waiting_prefix")),
        "sched_prefilling": _int(sched.get("prefilling")),
        "sched_decoding": _int(sched.get("decoding")),
        "sched_waiting_mask": _int(sched.get("waiting_mask")),

        # mémoire
        "mem_current_bytes": _int(mem.get("current_bytes")),
        "mem_peak_bytes": _int(mem.get("peak_bytes")),
        "mem_allocated_bytes": _int(mem.get("allocated_bytes")),
        "mem_limit_bytes": _int(gov.get("limit_bytes")),
        "mem_headroom_bytes": _int(gov.get("headroom_bytes")),

        # cache / KV
        "cache_hit_rate": _num(cache.get("hit_rate")),
        "cache_token_hit_rate": _num(cache.get("token_hit_rate")),
        "cache_reused_tokens": _int(cache.get("reused_tokens")),
        "cache_prompt_tokens": _int(cache.get("prompt_tokens")),
        "cache_kv_hit_tokens": _int(cache.get("kv_hit_tokens")),
        "cache_hits": _int(cache.get("hits")),
        "cache_cold_misses": _int(cache.get("cold_misses")),
        "kv_pages_active": _int(kv.get("pages_active")),
        "kv_pages_allocated": _int(kv.get("pages_allocated")),
        "kv_allocated_bytes": _int(kv.get("allocated_bytes")),
        "kv_active_bytes": _int(kv.get("active_bytes")),
        "kv_reclaimable_bytes": _int(kv.get("reclaimable_bytes")),

        # transport (pont vers le moteur natif)
        "transport_ready": _bool_int(transport.get("ready")),
        "transport_recovering": _bool_int(transport.get("recovering")),
        "transport_stopped": _bool_int(transport.get("stopped")),
        "transport_restarts": _int(transport.get("restarts")),
        "transport_pending": _int(transport.get("pending")),
        "transport_status_age_ms": _num(transport.get("status_age_ms")),

        # deltas (remplis par apply_deltas)
        "dt": None,
        "decode_tokens_delta": None,
        "decode_wall_ms_delta": None,
        "output_tokens_per_sec": None,
        "decode_tps_interval": None,
        "prefill_input_tokens_delta": None,
        "prefill_wall_ms_delta": None,
        "prefill_tps_interval": None,
        "req_submitted_delta": None,
        "req_completed_delta": None,
        "req_cancelled_delta": None,
        "req_timed_out_delta": None,
        "req_failed_delta": None,
        "requests_per_sec": None,
        "cache_hits_delta": None,
        "cache_reused_tokens_delta": None,
        "cache_prompt_tokens_delta": None,
        "drafted_tokens_delta": None,
        "accepted_draft_tokens_delta": None,
    }

    for part in _TTFT_PARTS:
        p50, p95 = _pct(ttft_parts.get(part))
        row["ttft_%s_p50_ms" % part] = p50
        row["ttft_%s_p95_ms" % part] = p95

    counters = {
        "submitted": _int(reqs.get("submitted")),
        "completed": _int(reqs.get("completed")),
        "cancelled": _int(reqs.get("cancelled")),
        "timed_out": _int(reqs.get("timed_out")),
        "failed": _int(reqs.get("failed")),
        "decode_output_tokens": _int(metrics.get("decode_output_tokens")),
        "decode_wall_ms": _num(metrics.get("decode_wall_ms")),
        "prefill_input_tokens": _int(metrics.get("prefill_input_tokens")),
        "prefill_wall_ms": _num(metrics.get("prefill_wall_ms")),
        "drafted_tokens": _int(metrics.get("drafted_tokens")),
        "accepted_draft_tokens": _int(metrics.get("accepted_draft_tokens")),
        "cache_hits": _int(cache.get("hits")),
        "cache_reused_tokens": _int(cache.get("reused_tokens")),
        "cache_prompt_tokens": _int(cache.get("prompt_tokens")),
    }
    return row, counters


def _diff(cur, prev):
    """Delta non négatif entre deux compteurs ; None si l'un manque ou recule."""
    if cur is None or prev is None:
        return None
    delta = cur - prev
    return delta if delta >= 0 else None


def apply_deltas(row, counters, prev_counters, prev_ts, now):
    """Remplit les colonnes delta/intervalle de `row` à partir de `counters`.

    `prev_*` = None pour le premier échantillon (pas de baseline) → deltas NULL.
    """
    if not prev_counters or prev_ts is None:
        return
    dt = now - prev_ts
    if dt <= 0:
        return
    row["dt"] = round(dt, 3)

    d_tokens = _diff(counters["decode_output_tokens"], prev_counters.get("decode_output_tokens"))
    d_wall = _diff(counters["decode_wall_ms"], prev_counters.get("decode_wall_ms"))
    row["decode_tokens_delta"] = d_tokens
    row["decode_wall_ms_delta"] = round(d_wall, 3) if isinstance(d_wall, float) else d_wall
    if d_tokens is not None:
        row["output_tokens_per_sec"] = round(d_tokens / dt, 2)
    if d_tokens is not None and d_wall:
        row["decode_tps_interval"] = round(d_tokens * 1000.0 / d_wall, 2)

    d_pre = _diff(counters["prefill_input_tokens"], prev_counters.get("prefill_input_tokens"))
    d_pre_wall = _diff(counters["prefill_wall_ms"], prev_counters.get("prefill_wall_ms"))
    row["prefill_input_tokens_delta"] = d_pre
    row["prefill_wall_ms_delta"] = round(d_pre_wall, 3) if isinstance(d_pre_wall, float) else d_pre_wall
    if d_pre is not None and d_pre_wall:
        row["prefill_tps_interval"] = round(d_pre * 1000.0 / d_pre_wall, 2)

    for src, col in (
        ("submitted", "req_submitted_delta"),
        ("completed", "req_completed_delta"),
        ("cancelled", "req_cancelled_delta"),
        ("timed_out", "req_timed_out_delta"),
        ("failed", "req_failed_delta"),
        ("drafted_tokens", "drafted_tokens_delta"),
        ("accepted_draft_tokens", "accepted_draft_tokens_delta"),
    ):
        row[col] = _diff(counters[src], prev_counters.get(src))
    row["cache_hits_delta"] = _diff(counters["cache_hits"], prev_counters.get("cache_hits"))
    row["cache_reused_tokens_delta"] = _diff(counters["cache_reused_tokens"], prev_counters.get("cache_reused_tokens"))
    row["cache_prompt_tokens_delta"] = _diff(counters["cache_prompt_tokens"], prev_counters.get("cache_prompt_tokens"))
    if row["req_completed_delta"] is not None:
        row["requests_per_sec"] = round(row["req_completed_delta"] / dt, 3)


def _parse_phases(raw):
    """active_phases (JSON sérialisé) -> dict ; {} si vide/invalide (jamais d'exception)."""
    try:
        parsed = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def build_snapshot(status, row, counters, now):
    """Vue live compacte du dernier /status pour /api/summary et /api/splash."""
    metrics = status.get("metrics") if isinstance(status.get("metrics"), dict) else {}
    ttft_parts = metrics.get("ttft_parts_ms") if isinstance(metrics.get("ttft_parts_ms"), dict) else {}
    parts_p50 = {}
    parts_p95 = {}
    for part in _TTFT_PARTS:
        p50, p95 = _pct(ttft_parts.get(part))
        parts_p50[part] = p50
        parts_p95[part] = p95
    instance = status.get("instance") if isinstance(status.get("instance"), dict) else {}
    started_at = _num(instance.get("started_at"))
    sched = status.get("scheduler") if isinstance(status.get("scheduler"), dict) else {}
    gov = status.get("memory_governor") if isinstance(status.get("memory_governor"), dict) else {}
    return {
        "ts": round(now, 3),
        "engine": {
            "model": instance.get("model"),
            "pid": _int(instance.get("pid")),
            "instance_id": instance.get("id"),
            "started_at": started_at,
            "uptime_sec": round(max(0.0, now - started_at), 1) if started_at else None,
            "ready": status.get("ready"),
            "schema_version": _int(status.get("schema_version")),
            "maximum_context_tokens": _int(status.get("maximum_context_tokens")),
            "memory_pressure": status.get("memory_pressure"),
            "thermal_state": status.get("thermal_state"),
        },
        "throughput": {
            "decode_tps": row["decode_tps"],
            "prefill_tps": row["prefill_tps"],
            "draft_acceptance_rate": row["draft_acceptance_rate"],
            "output_tokens_per_sec": row["output_tokens_per_sec"],
            "decode_tps_interval": row["decode_tps_interval"],
            "prefill_tps_interval": row["prefill_tps_interval"],
            "requests_per_sec": row["requests_per_sec"],
            "decode_tokens_delta": row["decode_tokens_delta"],
            "req_completed_delta": row["req_completed_delta"],
        },
        "latency": {
            "ttft_p50_ms": row["ttft_p50_ms"],
            "ttft_p95_ms": row["ttft_p95_ms"],
            "itl_p50_ms": row["itl_p50_ms"],
            "itl_p95_ms": row["itl_p95_ms"],
            "gap_p50_ms": row["gap_p50_ms"],
            "gap_p95_ms": row["gap_p95_ms"],
            "gap_p99_ms": row["gap_p99_ms"],
            "ttft_parts_p50_ms": parts_p50,
            "ttft_parts_p95_ms": parts_p95,
        },
        "activity": {
            "active_requests": row["active_requests"],
            "active_prefill": row["active_prefill"],
            "active_decode": row["active_decode"],
            "active_phases": _parse_phases(row.get("active_phases")),
            "scheduler": {
                "queued": row["sched_queued"],
                "waiting_resources": row["sched_waiting_resources"],
                "waiting_prefix": row["sched_waiting_prefix"],
                "prefilling": row["sched_prefilling"],
                "decoding": row["sched_decoding"],
                "waiting_mask": row["sched_waiting_mask"],
            },
            "requests": {
                "submitted": counters["submitted"],
                "completed": counters["completed"],
                "cancelled": counters["cancelled"],
                "timed_out": counters["timed_out"],
                "failed": counters["failed"],
            },
        },
        "memory": {
            "current_bytes": row["mem_current_bytes"],
            "peak_bytes": row["mem_peak_bytes"],
            "allocated_bytes": row["mem_allocated_bytes"],
            "limit_bytes": row["mem_limit_bytes"],
            "headroom_bytes": row["mem_headroom_bytes"],
            "pressure": row["memory_pressure"],
            "used_ratio": (round(row["mem_current_bytes"] / row["mem_limit_bytes"], 4)
                           if row["mem_current_bytes"] and row["mem_limit_bytes"] else None),
        },
        "kv": {
            "hit_rate": row["cache_hit_rate"],
            "token_hit_rate": row["cache_token_hit_rate"],
            "reused_tokens": row["cache_reused_tokens"],
            "prompt_tokens": row["cache_prompt_tokens"],
            "kv_hit_tokens": row["cache_kv_hit_tokens"],
            "allocated_bytes": row["kv_allocated_bytes"],
            "active_bytes": row["kv_active_bytes"],
            "reclaimable_bytes": row["kv_reclaimable_bytes"],
            "pages_active": row["kv_pages_active"],
            "pages_allocated": row["kv_pages_allocated"],
            "hit_rate_delta": row["cache_hits_delta"],
            "reused_tokens_delta": row["cache_reused_tokens_delta"],
        },
        "thermal": row["thermal_state"],
        "gpu_share": {
            "percent": row["gpu_share_percent"],
            "paused_ms": row["gpu_share_paused_ms"],
        },
        "transport": {
            "ready": bool(row["transport_ready"]) if row["transport_ready"] is not None else None,
            "recovering": bool(row["transport_recovering"]) if row["transport_recovering"] is not None else None,
            "stopped": bool(row["transport_stopped"]) if row["transport_stopped"] is not None else None,
            "restarts": row["transport_restarts"],
            "pending": row["transport_pending"],
            "status_age_ms": row["transport_status_age_ms"],
        },
        "memory_governor": {
            "limit_bytes": row["mem_limit_bytes"],
            "headroom_bytes": row["mem_headroom_bytes"],
            "growth_allowed": gov.get("growth_allowed"),
        },
        "warmup": status.get("warmup") if isinstance(status.get("warmup"), dict) else None,
    }


# ---------- API publique (thread-safe) ----------

def state():
    with _LOCK:
        return dict(_STATE)


def live_summary():
    """État live pour /api/summary (clé `splash`) et /api/splash."""
    with _LOCK:
        st = dict(_STATE)
        snap = copy.deepcopy(_SNAPSHOT) if _SNAPSHOT is not None else None
    now = time.time()
    out = {
        "up": st.get("status") == "ok" and snap is not None,
        "collector": st,
        "age_sec": round(now - st["last_ok_ts"], 2) if st.get("last_ok_ts") else None,
    }
    if snap:
        snap.pop("ts", None)
        out.update(snap)
    else:
        out["engine"] = None
    return out


def _record_failure(now, message):
    row = {"ts": round(now, 3), "splash_up": 0, "error": str(message)[:300]}
    try:
        store.insert_metrics_sample(row)
        with _LOCK:
            _STATE["db_samples"] = _STATE.get("db_samples", 0) + 1
    except Exception:
        pass  # la base peut être momentanément indisponible : ne pas tuer le thread
    with _LOCK:
        _STATE["status"] = "error"
        _STATE["last_error"] = str(message)[:300]
        _STATE["last_error_ts"] = round(now, 3)
        _STATE["failures"] = _STATE.get("failures", 0) + 1
        _STATE["consecutive_failures"] = _STATE.get("consecutive_failures", 0) + 1
        _STATE["last_sample_ts"] = round(now, 3)


class SplashCollector(threading.Thread):
    """Thread de polling /status → table metrics_samples."""

    def __init__(self, poll_sec=POLL_SEC):
        super().__init__(daemon=True, name="splash-status-collector")
        self._stop_event = threading.Event()
        self.poll_sec = poll_sec
        self._prev_counters = None
        self._prev_ts = None
        self._prev_started_at = None
        self._since_prune = 0

    def stop(self):
        self._stop_event.set()

    def run(self):
        try:
            with _LOCK:
                _STATE["status"] = "starting"
                _STATE["poll_sec"] = self.poll_sec
                _STATE["db_samples"] = store.metrics_count()
        except Exception:
            pass
        while not self._stop_event.is_set():
            ok = False
            try:
                ok = self._tick()
            except Exception as exc:  # le collecteur ne doit jamais mourir
                _record_failure(time.time(), "collector: %s" % exc)
            if ok:
                delay = self.poll_sec
            else:
                with _LOCK:
                    consecutive = _STATE.get("consecutive_failures", 1)
                delay = min(MAX_BACKOFF_SEC, self.poll_sec * (2 ** max(0, min(consecutive - 1, 5))))
            self._stop_event.wait(delay)
        with _LOCK:
            _STATE["status"] = "stopped"

    # ---------- un tick ----------

    def _tick(self):
        now = time.time()
        key = read_key()
        if not key:
            _record_failure(now, "no splash key (%s)" % SPLASH_KEY_FILE)
            return False
        try:
            status = _fetch_status(key)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                msg = "auth: HTTP 401 (cle Splash refusee — rafraichir %s)" % SPLASH_KEY_FILE
            else:
                msg = "http %s" % exc.code
            _record_failure(now, msg)
            return False
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", None) or exc
            _record_failure(now, "unreachable: %s" % reason)
            return False
        except ValueError as exc:
            _record_failure(now, "bad status payload: %s" % exc)
            return False

        row, counters = extract_row(status, now)
        started_at = row.get("engine_started_at")
        if self._prev_counters is not None:
            # Moteur Splash redémarré (started_at change) ou compteur qui recule :
            # la baseline est invalide → on rebase, deltas NULL pour cet échantillon.
            if started_at != self._prev_started_at or _any_decrease(counters, self._prev_counters):
                row["engine_restart"] = 1
                self._prev_counters = None
                self._prev_ts = None
            else:
                apply_deltas(row, counters, self._prev_counters, self._prev_ts, now)

        # build_snapshot() AVANT l'insert : si son json.loads(active_phases)
        # (ou autre) échoue, l'échantillon n'est pas persisté et la baseline
        # (prev_*) n'est pas avancée — avant, l'échec était enregistré après
        # une insertion orpheline. run() rattrape l'exception via _record_failure.
        snapshot = build_snapshot(status, row, counters, now)
        sample_id = store.insert_metrics_sample(row)
        self._prev_counters = counters
        self._prev_ts = now
        self._prev_started_at = started_at

        global _SNAPSHOT
        with _LOCK:
            _SNAPSHOT = snapshot
            _STATE["status"] = "ok"
            _STATE["last_ok_ts"] = round(now, 3)
            _STATE["last_sample_ts"] = row["ts"]
            _STATE["consecutive_failures"] = 0
            _STATE["samples"] = _STATE.get("samples", 0) + 1
            if sample_id:
                _STATE["db_samples"] = _STATE.get("db_samples", 0) + 1
            if row["engine_restart"]:
                _STATE["engine_restarts"] = _STATE.get("engine_restarts", 0) + 1

        self._since_prune += 1
        if self._since_prune >= PRUNE_EVERY:
            self._since_prune = 0
            try:
                store.prune_metrics(now - RETENTION_SEC)
            except Exception:
                pass
        return True


if __name__ == "__main__":
    # Sonde manuelle : un tick, affiche les colonnes clés (sans clé API).
    store.init()
    coll = SplashCollector()
    ok = coll._tick()
    print("ok=%s state=%s" % (ok, json.dumps(state(), default=str)))
    if ok and _SNAPSHOT:
        print(json.dumps(_SNAPSHOT, indent=2, default=str))
