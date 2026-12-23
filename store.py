"""SQLite persistence for Splash request history + performance stats.

Base : ~/.splashdash/history.db (même modèle que lmdashboard : ~/.lms-dash/history.db).
Les requêtes sont reconstruites depuis ~/Library/Logs/Splash/server.log par collector.py
(une ligne Started/TTFT/Done/Cancelled/Error par requête, jointes sur request id +
génération de démarrage). La table `meta` porte l'état du collecteur (offset de lecture
du log, génération, dernier timestamp) pour reprendre sans relire ni perdre de lignes.
"""

import contextlib
import copy
import hashlib
import sqlite3
import threading
import time
from pathlib import Path

DB_PATH = Path.home() / ".splashdash" / "history.db"

_lock = threading.Lock()
# Cache source_summary() (5 GROUP BY sur requests) : appelé à chaque tick de
# 10 s, parfois 2x par requête ; les agrégats tolèrent un stale de 5 s.
_SOURCE_SUMMARY_TTL_SEC = 5.0
_source_summary_cache = {"expires_at": 0.0, "value": None}
_source_summary_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  req_hash TEXT UNIQUE,
  line_no INTEGER,
  gen INTEGER,
  request_id INTEGER,
  ts_start REAL,
  ts_end REAL,
  model TEXT,
  prompt TEXT,
  response TEXT,
  prompt_tokens INTEGER,
  cached_tokens INTEGER,
  completion_tokens INTEGER,
  total_tokens INTEGER,
  ttft_sec REAL,
  ttft_ms REAL,
  ttft_parts TEXT,
  total_time_sec REAL,
  tokens_per_second REAL,
  tokens_per_cycle REAL,
  stop_reason TEXT,
  error_code TEXT,
  effort TEXT,
  thinking INTEGER,
  reuse_reason TEXT,
  tools_count INTEGER,
  tools_sig TEXT,
  dialect TEXT,
  source TEXT,
  endpoint TEXT,
  user_agent TEXT,
  http_status INTEGER,
  streamed INTEGER,
  thinking_tokens INTEGER,
  merged INTEGER NOT NULL DEFAULT 0,
  log_hash TEXT,
  proxy_hash TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts_end);
CREATE INDEX IF NOT EXISTS idx_requests_model ON requests(model);
CREATE INDEX IF NOT EXISTS idx_requests_gen_id ON requests(gen, request_id);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
-- Séries temporelles /status (collector_splash.py). Les compteurs cumulés « since
-- engine start » sont stockés en DELTAS (colonnes *_delta) ; les gauges instantanés
-- (débit moteur, hit rates, octets mémoire, percentiles) sont stockés tels quels.
CREATE TABLE IF NOT EXISTS metrics_samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  splash_up INTEGER NOT NULL DEFAULT 1,
  error TEXT,
  engine_started_at REAL,
  engine_restart INTEGER NOT NULL DEFAULT 0,
  ready INTEGER,
  schema_version INTEGER,
  memory_pressure TEXT,
  thermal_state TEXT,
  gpu_share_percent REAL,
  gpu_share_paused_ms REAL,
  decode_tps REAL,
  prefill_tps REAL,
  draft_acceptance_rate REAL,
  capacity_failures INTEGER,
  metal_failures INTEGER,
  current_decode_batch INTEGER,
  current_prefill_batch INTEGER,
  ttft_p50_ms REAL,
  ttft_p95_ms REAL,
  ttft_samples INTEGER,
  itl_p50_ms REAL,
  itl_p95_ms REAL,
  gap_p50_ms REAL,
  gap_p95_ms REAL,
  gap_p99_ms REAL,
  gap_max_ms REAL,
  gap_samples INTEGER,
  active_requests INTEGER,
  active_prefill INTEGER,
  active_decode INTEGER,
  active_other INTEGER,
  active_phases TEXT,
  sched_queued INTEGER,
  sched_waiting_resources INTEGER,
  sched_waiting_prefix INTEGER,
  sched_prefilling INTEGER,
  sched_decoding INTEGER,
  sched_waiting_mask INTEGER,
  mem_current_bytes INTEGER,
  mem_peak_bytes INTEGER,
  mem_allocated_bytes INTEGER,
  mem_limit_bytes INTEGER,
  mem_headroom_bytes INTEGER,
  cache_hit_rate REAL,
  cache_token_hit_rate REAL,
  cache_reused_tokens INTEGER,
  cache_prompt_tokens INTEGER,
  cache_kv_hit_tokens INTEGER,
  cache_hits INTEGER,
  cache_cold_misses INTEGER,
  kv_pages_active INTEGER,
  kv_pages_allocated INTEGER,
  kv_allocated_bytes INTEGER,
  kv_active_bytes INTEGER,
  kv_reclaimable_bytes INTEGER,
  transport_ready INTEGER,
  transport_recovering INTEGER,
  transport_stopped INTEGER,
  transport_restarts INTEGER,
  transport_pending INTEGER,
  transport_status_age_ms REAL,
  dt REAL,
  decode_tokens_delta INTEGER,
  decode_wall_ms_delta REAL,
  output_tokens_per_sec REAL,
  decode_tps_interval REAL,
  prefill_input_tokens_delta INTEGER,
  prefill_wall_ms_delta REAL,
  prefill_tps_interval REAL,
  req_submitted_delta INTEGER,
  req_completed_delta INTEGER,
  req_cancelled_delta INTEGER,
  req_timed_out_delta INTEGER,
  req_failed_delta INTEGER,
  requests_per_sec REAL,
  cache_hits_delta INTEGER,
  cache_reused_tokens_delta INTEGER,
  cache_prompt_tokens_delta INTEGER,
  drafted_tokens_delta INTEGER,
  accepted_draft_tokens_delta INTEGER,
  ttft_own_prefill_p50_ms REAL,
  ttft_own_prefill_p95_ms REAL,
  ttft_claim_wait_p50_ms REAL,
  ttft_claim_wait_p95_ms REAL,
  ttft_decode_p50_ms REAL,
  ttft_decode_p95_ms REAL,
  ttft_other_prefill_p50_ms REAL,
  ttft_other_prefill_p95_ms REAL,
  ttft_unit_wait_p50_ms REAL,
  ttft_unit_wait_p95_ms REAL,
  ttft_rest_p50_ms REAL,
  ttft_rest_p95_ms REAL
);
CREATE INDEX IF NOT EXISTS idx_metrics_samples_ts ON metrics_samples(ts);
"""

# Colonnes insérables de metrics_samples (hors `id` autoincrement).
METRICS_COLUMNS = (
    "ts", "splash_up", "error", "engine_started_at", "engine_restart", "ready",
    "schema_version", "memory_pressure", "thermal_state", "gpu_share_percent",
    "gpu_share_paused_ms", "decode_tps", "prefill_tps", "draft_acceptance_rate",
    "capacity_failures", "metal_failures", "current_decode_batch",
    "current_prefill_batch", "ttft_p50_ms", "ttft_p95_ms", "ttft_samples",
    "itl_p50_ms", "itl_p95_ms", "gap_p50_ms", "gap_p95_ms", "gap_p99_ms",
    "gap_max_ms", "gap_samples", "active_requests", "active_prefill",
    "active_decode", "active_other", "active_phases", "sched_queued",
    "sched_waiting_resources", "sched_waiting_prefix", "sched_prefilling",
    "sched_decoding", "sched_waiting_mask", "mem_current_bytes", "mem_peak_bytes",
    "mem_allocated_bytes", "mem_limit_bytes", "mem_headroom_bytes",
    "cache_hit_rate", "cache_token_hit_rate", "cache_reused_tokens",
    "cache_prompt_tokens", "cache_kv_hit_tokens", "cache_hits",
    "cache_cold_misses", "kv_pages_active", "kv_pages_allocated",
    "kv_allocated_bytes", "kv_active_bytes", "kv_reclaimable_bytes",
    "transport_ready", "transport_recovering", "transport_stopped",
    "transport_restarts", "transport_pending", "transport_status_age_ms",
    "dt", "decode_tokens_delta", "decode_wall_ms_delta", "output_tokens_per_sec",
    "decode_tps_interval", "prefill_input_tokens_delta", "prefill_wall_ms_delta",
    "prefill_tps_interval", "req_submitted_delta", "req_completed_delta",
    "req_cancelled_delta", "req_timed_out_delta", "req_failed_delta",
    "requests_per_sec", "cache_hits_delta", "cache_reused_tokens_delta",
    "cache_prompt_tokens_delta", "drafted_tokens_delta",
    "accepted_draft_tokens_delta", "ttft_own_prefill_p50_ms",
    "ttft_own_prefill_p95_ms", "ttft_claim_wait_p50_ms",
    "ttft_claim_wait_p95_ms", "ttft_decode_p50_ms", "ttft_decode_p95_ms",
    "ttft_other_prefill_p50_ms", "ttft_other_prefill_p95_ms",
    "ttft_unit_wait_p50_ms", "ttft_unit_wait_p95_ms", "ttft_rest_p50_ms",
    "ttft_rest_p95_ms",
)

# Champs qui identifient une ligne de log traitée (dédup idempotente : line_no est
# un numéro de ligne monotone persisté dans meta, jamais réutilisé même après rotation).
_HASH_FIELDS = (
    "line_no", "gen", "request_id", "ts_end", "prompt_tokens", "cached_tokens",
    "completion_tokens", "stop_reason", "error_code", "dialect", "ttft_ms",
)

# Colonnes ajoutées par la carte 3 (①historique par requête / proxy-enregistreur).
# Migration idempotente : ALTER TABLE ADD COLUMN sur les bases existantes.
_REQUESTS_MIGRATIONS = (
    ("endpoint", "TEXT"),
    ("user_agent", "TEXT"),
    ("http_status", "INTEGER"),
    ("streamed", "INTEGER"),
    ("thinking_tokens", "INTEGER"),
    ("merged", "INTEGER NOT NULL DEFAULT 0"),
    ("log_hash", "TEXT"),
    ("proxy_hash", "TEXT"),
)

_REQUESTS_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_requests_endpoint ON requests(endpoint);
CREATE INDEX IF NOT EXISTS idx_requests_source ON requests(source);
CREATE INDEX IF NOT EXISTS idx_requests_dialect ON requests(dialect);
CREATE INDEX IF NOT EXISTS idx_requests_log_hash ON requests(log_hash);
CREATE INDEX IF NOT EXISTS idx_requests_proxy_hash ON requests(proxy_hash);
"""

# Empreinte d'une requête vue par le proxy : tout ce qui identifie l'appel côté client
# (le même appel rejoué avec les mêmes horodatages/textes = doublon, on ignore).
_PROXY_HASH_FIELDS = (
    "ts_start", "ts_end", "endpoint", "model", "prompt_tokens", "cached_tokens",
    "completion_tokens", "total_tokens", "stop_reason", "error_code",
    "http_status", "user_agent", "prompt", "response",
)

# Fenêtre de fusion log Splash ↔ ligne proxy (le log a des timestamps à la seconde :
# on accepte un décalage de quelques secondes pour le même appel).
MATCH_WINDOW_SEC = 5.0

# Qui gagne lors de la fusion d'une ligne de log et d'une ligne proxy ?
#   - "log"   : le contrôleur Splash mesure mieux (timings fins, effort, id de requête)
#   - "proxy" : seul le proxy voit le protocole client (prompt/réponse, stop_reason réel,
#               dialecte, endpoint, user-agent, http_status, total_time_sec mesuré)
# ts_start/ts_end et les champs absents de cette table gardent la valeur de la ligne
# déjà en base (celle qui a été vue en premier).
_FIELD_PRECEDENCE = {
    "line_no": "log", "gen": "log", "request_id": "log",
    "ttft_sec": "log", "ttft_ms": "log", "ttft_parts": "log",
    "tokens_per_cycle": "log", "tokens_per_second": "log",
    "cached_tokens": "log", "effort": "log", "thinking": "log",
    "reuse_reason": "log", "tools_count": "log", "tools_sig": "log",
    "error_code": "log", "model": "log", "tokens_per_second": "log",
    "prompt": "proxy", "response": "proxy", "endpoint": "proxy",
    "user_agent": "proxy", "dialect": "proxy", "http_status": "proxy",
    "streamed": "proxy", "thinking_tokens": "proxy", "stop_reason": "proxy",
    "total_time_sec": "proxy", "prompt_tokens": "proxy",
    "completion_tokens": "proxy", "total_tokens": "proxy",
}


def _hash(row):
    payload = "|".join(str(row.get(f, "")) for f in _HASH_FIELDS)
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


def _proxy_hash(row):
    payload = "|".join(str(row.get(f, "")) for f in _PROXY_HASH_FIELDS)
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


def _connect():
    DB_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _migrate(conn):
    """Ajoute les colonnes de la carte 3 aux bases créées par le socle (idempotent)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(requests)")}
    for name, decl in _REQUESTS_MIGRATIONS:
        if name not in cols:
            conn.execute("ALTER TABLE requests ADD COLUMN %s %s" % (name, decl))


def init():
    # PRAGMA journal_mode=WAL est persistant (stocké dans le fichier DB) : exécuté une fois.
    with _lock, contextlib.closing(_connect()) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executescript(_REQUESTS_INDEXES)
        conn.commit()


_COLUMNS = (
    "req_hash", "line_no", "gen", "request_id", "ts_start", "ts_end", "model",
    "prompt", "response", "prompt_tokens", "cached_tokens", "completion_tokens",
    "total_tokens", "ttft_sec", "ttft_ms", "ttft_parts", "total_time_sec",
    "tokens_per_second", "tokens_per_cycle", "stop_reason", "error_code",
    "effort", "thinking", "reuse_reason", "tools_count", "tools_sig",
    "dialect", "source", "endpoint", "user_agent", "http_status", "streamed",
    "thinking_tokens", "merged", "log_hash", "proxy_hash",
)


def _insert(conn, row):
    conn.execute(
        "INSERT INTO requests (%s) VALUES (%s)"
        % (", ".join(_COLUMNS), ", ".join("?" for _ in _COLUMNS)),
        tuple(row.get(c) for c in _COLUMNS),
    )


def _update(conn, row_id, row):
    cols = [c for c in _COLUMNS if c != "req_hash"]
    conn.execute(
        "UPDATE requests SET %s WHERE id = ?"
        % ", ".join("%s = ?" % c for c in cols),
        tuple(row.get(c) for c in cols) + (row_id,),
    )


def _merge(existing, log_row, proxy_row):
    """Fusionne la ligne `existing` (déjà en base) avec les champs log + proxy."""
    out = dict(existing)
    out.pop("id", None)
    for field, who in _FIELD_PRECEDENCE.items():
        if who == "log":
            prim, sec = log_row, proxy_row
        else:
            prim, sec = proxy_row, log_row
        val = prim.get(field)
        if val is None:
            val = sec.get(field)
        if val is not None:
            out[field] = val
    # champs hors préférence (ts_start/ts_end, source, hash...) : ceux de `existing`
    for field in ("source", "line_no", "gen", "request_id", "ts_start", "ts_end"):
        if field not in _FIELD_PRECEDENCE and existing.get(field) is not None:
            out[field] = existing.get(field)
    return out


def _tokens_match(log_row, proxy_row):
    """Les deux vues décrivent-elles le même appel ? (tokens d'usage comparables)."""
    pairs = (
        (log_row.get("prompt_tokens"), proxy_row.get("prompt_tokens")),
        (log_row.get("completion_tokens"), proxy_row.get("completion_tokens")),
        (log_row.get("total_tokens"), proxy_row.get("total_tokens")),
    )
    compared, agreed = 0, 0
    for a, b in pairs:
        if a is None or b is None:
            continue
        compared += 1
        if int(a) == int(b):
            agreed += 1
    return compared > 0 and agreed == compared


def _find_match(conn, row, want):
    """Cherche la ligne "de l'autre source" décrivant le même appel.

    want='log'   → on a une ligne proxy, on cherche la ligne de log non fusionnée.
    want='proxy' → on a une ligne de log, on cherche la ligne proxy non fusionnée.
    """
    if want == "log":
        sql = ("SELECT * FROM requests WHERE log_hash IS NOT NULL AND proxy_hash IS NULL "
               "AND merged = 0 AND ts_end BETWEEN ? AND ?")
    else:
        sql = ("SELECT * FROM requests WHERE proxy_hash IS NOT NULL AND log_hash IS NULL "
               "AND merged = 0 AND ts_end BETWEEN ? AND ?")
    ts = row.get("ts_start") or row.get("ts_end") or 0
    candidates = conn.execute(
        sql, (ts - MATCH_WINDOW_SEC, (row.get("ts_end") or ts) + MATCH_WINDOW_SEC)
    ).fetchall()
    best = None
    for cand in candidates:
        cand_d = dict(cand)
        if want == "log":
            ok = _tokens_match(cand_d, row)
        else:
            ok = _tokens_match(row, cand_d)
        if not ok:
            continue
        delta = abs((cand_d.get("ts_start") or 0) - ts)
        if delta > MATCH_WINDOW_SEC:
            continue
        if best is None or delta < best[0]:
            best = (delta, cand_d)
    return best[1] if best else None


def insert_request(row):
    """Enregistre une requête reconstruite depuis server.log.

    Dédup par empreinte de la ligne de log. Si le proxy a déjà enregistré le même
    appel (mêmes tokens, à quelques secondes près), les deux vues fusionnent en une
    seule ligne `source='proxy+log'` (prompt/réponse/dialecte du proxy, timings du log).

    Returns True when the log line was applied (inserted or merged), False if duplicate.
    """
    row = dict(row)
    lh = _hash(row)
    with _lock, contextlib.closing(_connect()) as conn:
        dup = conn.execute(
            "SELECT 1 FROM requests WHERE log_hash = ? OR req_hash = ? LIMIT 1", (lh, lh)
        ).fetchone()
        if dup is not None:
            return False
        match = _find_match(conn, row, "proxy")
        if match is not None:
            merged = _merge(match, row, match)
            merged["source"] = "proxy+log"
            merged["merged"] = 1
            merged["log_hash"] = lh
            _update(conn, match["id"], merged)
            conn.commit()
            return True
        row["req_hash"] = lh
        row["log_hash"] = lh
        row["proxy_hash"] = None
        row["merged"] = 0
        if not row.get("source"):
            row["source"] = "splash_log"
        _insert(conn, row)
        conn.commit()
        return True


def record_request(row):
    """Enregistre une requête vue par le proxy-enregistreur (dialecte, prompt, réponse).

    Dédup idempotente par empreinte proxy. Si le log Splash a déjà produit la ligne
    du même appel, fusion (source='proxy+log'). Sinon insertion `source='proxy'`.

    Returns 'inserted', 'merged' or 'duplicate'.
    """
    row = dict(row)
    ph = _proxy_hash(row)
    with _lock, contextlib.closing(_connect()) as conn:
        dup = conn.execute(
            "SELECT 1 FROM requests WHERE proxy_hash = ? OR req_hash = ? LIMIT 1", (ph, ph)
        ).fetchone()
        if dup is not None:
            return "duplicate"
        match = _find_match(conn, row, "log")
        if match is not None:
            merged = _merge(match, match, row)
            merged["source"] = "proxy+log"
            merged["merged"] = 1
            merged["proxy_hash"] = ph
            _update(conn, match["id"], merged)
            conn.commit()
            return "merged"
        row["req_hash"] = ph
        row["proxy_hash"] = ph
        row["log_hash"] = None
        row["merged"] = 0
        if not row.get("source"):
            row["source"] = "proxy"
        _insert(conn, row)
        conn.commit()
        return "inserted"


def get_meta(key, default=None):
    with _lock, contextlib.closing(_connect()) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta_many(updates):
    with _lock, contextlib.closing(_connect()) as conn:
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [(str(k), str(v)) for k, v in updates.items()],
        )
        conn.commit()


def _like_escape(text):
    """Échappe les jokers LIKE (`%`, `_`) et l'échappement lui-même (`\\`)."""
    return (text.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_"))


# Borne des corps dans la liste /api/requests : le détail complet vit dans
# GET /api/requests/<id> (get_request). 2048 caractères + « … » par champ.
REQUEST_TEXT_PREVIEW_CHARS = 2048


def _truncate_preview(value):
    """Renvoie (texte tronqué ou None, tronqué?). None/texte court inchangé."""
    if not isinstance(value, str) or len(value) <= REQUEST_TEXT_PREVIEW_CHARS:
        return value, False
    return value[:REQUEST_TEXT_PREVIEW_CHARS] + " …", True


def list_requests(model=None, limit=200, offset=0, since=None, until=None, q=None,
                  source=None, endpoint=None, dialect=None):
    clauses, args = [], []
    if model:
        clauses.append("model = ?")
        args.append(model)
    if source:
        clauses.append("source = ?")
        args.append(source)
    if endpoint:
        clauses.append("endpoint = ?")
        args.append(endpoint)
    if dialect:
        clauses.append("dialect = ?")
        args.append(dialect)
    if since is not None:
        clauses.append("ts_end >= ?")
        args.append(since)
    if until is not None:
        clauses.append("ts_end <= ?")
        args.append(until)
    if q:
        # LIKE ... ESCAPE '\' : `q=100%` cherche littéralement « 100% ».
        clauses.append(
            "(prompt LIKE ? ESCAPE '\\' OR response LIKE ? ESCAPE '\\' "
            "OR error_code LIKE ? ESCAPE '\\')"
        )
        pattern = "%" + _like_escape(q) + "%"
        args.extend([pattern, pattern, pattern])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with _lock, contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            f"SELECT * FROM requests{where} ORDER BY ts_end DESC, id DESC LIMIT ? OFFSET ?",
            args + [int(limit), int(offset)],
        ).fetchall()
        total = conn.execute(f"SELECT COUNT(*) AS n FROM requests{where}", args).fetchone()["n"]
    out = []
    for r in rows:
        d = dict(r)
        for field in ("prompt", "response"):
            text, truncated = _truncate_preview(d.get(field))
            d[field] = text
            if truncated:
                d[field + "_truncated"] = True
        out.append(d)
    return out, total


def get_request(request_id):
    """Détail complet d'une requête (prompt/response entiers). None si absent."""
    with _lock, contextlib.closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM requests WHERE id = ?", (int(request_id),)
        ).fetchone()
    return dict(row) if row else None


def get_models():
    with _lock, contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT model, COUNT(*) AS n FROM requests GROUP BY model ORDER BY model"
        ).fetchall()
    return [dict(r) for r in rows]


def global_summary(model=None, since=None, until=None):
    """Agrégats globaux, optionnellement restreints à un modèle et/ou une période.

    `since` / `until` = bornes epoch (secondes) sur `ts_end` (mêmes conventions que
    `list_requests`) : c'est ce qui permet le filtre période de l'Aperçu.
    """
    clauses, args = [], []
    if model:
        clauses.append("model = ?")
        args.append(model)
    if since is not None:
        clauses.append("ts_end >= ?")
        args.append(since)
    if until is not None:
        clauses.append("ts_end <= ?")
        args.append(until)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = """SELECT COUNT(*) AS requests,
                      AVG(tokens_per_second) AS avg_tps,
                      MIN(tokens_per_second) AS min_tps,
                      MAX(tokens_per_second) AS max_tps,
                      AVG(ttft_sec) AS avg_ttft,
                      AVG(total_time_sec) AS avg_total,
                      AVG(prompt_tokens) AS avg_prompt,
                      AVG(completion_tokens) AS avg_completion
               FROM requests""" + where
    with _lock, contextlib.closing(_connect()) as conn:
        row = conn.execute(sql, args).fetchone()
    return dict(row) if row else {}


# Dimensions du Comparatif (carte 4). Splash ne sert qu'UN modèle : comparer par
# modèle n'a pas de sens → on compare par taille de prompt, par protocole (dialecte),
# par période (jour), par endpoint, par stop_reason ou par source d'enregistrement.
_COMPARE_DIMS = {
    "prompt_size": """CASE WHEN COALESCE(prompt_tokens, 0) < 1000 THEN '< 1k'
                            WHEN prompt_tokens < 16000 THEN '1k – 16k'
                            WHEN prompt_tokens < 64000 THEN '16k – 64k'
                            ELSE '≥ 64k' END""",
    "dialect": "COALESCE(dialect, 'unknown')",
    "period": "strftime('%Y-%m-%d', ts_end, 'unixepoch', 'localtime')",
    "endpoint": "COALESCE(endpoint, 'unknown')",
    "stop_reason": "COALESCE(stop_reason, 'unknown')",
    "source": "COALESCE(source, 'unknown')",
}
COMPARE_DIMS = ("prompt_size", "dialect", "period", "endpoint", "stop_reason", "source")


def compare_groups(dim="prompt_size"):
    """Agrégats comparatifs groupés par `dim` (cf. COMPARE_DIMS).

    Renvoie [{group, requests, avg_tps, min_tps, max_tps, avg_ttft, avg_duration,
    max_duration, avg_prompt, avg_completion, total_tokens}]. `dim` est validé contre
    COMPARE_DIMS (jamais interpolé depuis l'entrée client)."""
    expr = _COMPARE_DIMS.get(dim)
    if expr is None:
        raise ValueError("unknown compare dim: %r" % (dim,))
    if dim == "prompt_size":
        order = "MIN(COALESCE(prompt_tokens, 0))"
    elif dim == "period":
        order = "1"
    else:
        order = "requests DESC, 1"
    with _lock, contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            f"""SELECT {expr} AS "group",
                       COUNT(*) AS requests,
                       AVG(tokens_per_second) AS avg_tps,
                       MIN(tokens_per_second) AS min_tps,
                       MAX(tokens_per_second) AS max_tps,
                       AVG(ttft_sec) AS avg_ttft,
                       AVG(total_time_sec) AS avg_duration,
                       MAX(total_time_sec) AS max_duration,
                       AVG(prompt_tokens) AS avg_prompt,
                       AVG(completion_tokens) AS avg_completion,
                       SUM(COALESCE(total_tokens, 0)) AS total_tokens
                FROM requests GROUP BY 1 ORDER BY {order}"""
        ).fetchall()
    return [dict(r) for r in rows]


def per_model_summary():
    with _lock, contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            """SELECT model,
                      COUNT(*) AS requests,
                      AVG(tokens_per_second) AS avg_tps,
                      MIN(tokens_per_second) AS min_tps,
                      MAX(tokens_per_second) AS max_tps,
                      AVG(ttft_sec) AS avg_ttft,
                      AVG(total_time_sec) AS avg_total,
                      MAX(total_time_sec) AS max_total,
                      AVG(prompt_tokens) AS avg_prompt,
                      AVG(completion_tokens) AS avg_completion
               FROM requests GROUP BY model ORDER BY model"""
        ).fetchall()
    return [dict(r) for r in rows]


def source_summary():
    """Répartition de l'historique par source / dialecte / endpoint (carte 3).

    `by_source` distingue les lignes reconstruites du log Splash (`splash_log`),
    celles vues par le proxy-enregistreur (`proxy`) et les appels fusionnés
    (`proxy+log`, le cas nominal quand un client passe par 127.0.0.1:8071).
    Résultat mis en cache 5 s (5 GROUP BY) ; copie profonde à chaque appel
    pour qu'un appelant ne mute pas le cache.
    """
    with _source_summary_lock:
        if (_source_summary_cache["value"] is not None
                and time.monotonic() < _source_summary_cache["expires_at"]):
            return copy.deepcopy(_source_summary_cache["value"])
    result = _source_summary_uncached()
    with _source_summary_lock:
        _source_summary_cache["value"] = result
        _source_summary_cache["expires_at"] = time.monotonic() + _SOURCE_SUMMARY_TTL_SEC
    return copy.deepcopy(result)


def _source_summary_uncached():
    with _lock, contextlib.closing(_connect()) as conn:
        by_source = conn.execute(
            """SELECT COALESCE(source, 'unknown') AS source, COUNT(*) AS n,
                      SUM(prompt_tokens) AS prompt_tokens,
                      SUM(completion_tokens) AS completion_tokens,
                      AVG(ttft_sec) AS avg_ttft,
                      AVG(tokens_per_second) AS avg_tps
               FROM requests GROUP BY 1 ORDER BY n DESC"""
        ).fetchall()
        by_dialect = conn.execute(
            """SELECT COALESCE(dialect, 'unknown') AS dialect, COUNT(*) AS n
               FROM requests GROUP BY 1 ORDER BY n DESC"""
        ).fetchall()
        by_endpoint = conn.execute(
            """SELECT COALESCE(endpoint, 'unknown') AS endpoint, COUNT(*) AS n
               FROM requests GROUP BY 1 ORDER BY n DESC"""
        ).fetchall()
        by_stop = conn.execute(
            """SELECT COALESCE(stop_reason, 'unknown') AS stop_reason, COUNT(*) AS n
               FROM requests GROUP BY 1 ORDER BY n DESC"""
        ).fetchall()
        row = conn.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN prompt IS NOT NULL AND prompt != '' THEN 1 ELSE 0 END) AS with_prompt,
                      SUM(CASE WHEN endpoint IS NOT NULL THEN 1 ELSE 0 END) AS with_endpoint,
                      SUM(CASE WHEN merged = 1 THEN 1 ELSE 0 END) AS merged,
                      MIN(ts_end) AS first_ts, MAX(ts_end) AS last_ts
               FROM requests"""
        ).fetchone()
    return {
        "total": row["total"] if row else 0,
        "with_prompt": row["with_prompt"] if row else 0,
        "with_endpoint": row["with_endpoint"] if row else 0,
        "merged": row["merged"] if row else 0,
        "first_ts": row["first_ts"] if row else None,
        "last_ts": row["last_ts"] if row else None,
        "by_source": [dict(r) for r in by_source],
        "by_dialect": [dict(r) for r in by_dialect],
        "by_endpoint": [dict(r) for r in by_endpoint],
        "by_stop_reason": [dict(r) for r in by_stop],
    }


def recent_series(model=None, limit=50):
    sql = """SELECT ts_end, model, tokens_per_second, ttft_sec,
                    total_time_sec, prompt_tokens, completion_tokens
             FROM requests"""
    args = []
    if model:
        sql += " WHERE model = ?"
        args.append(model)
    sql += " ORDER BY ts_end DESC, id DESC LIMIT ?"
    args.append(int(limit))
    with _lock, contextlib.closing(_connect()) as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in reversed(rows)]


# ---------- séries temporelles /status (collector_splash.py) ----------

def insert_metrics_sample(row):
    """Insère un échantillon /status ; renvoie l'id inséré (lève en cas d'échec SQLite)."""
    # Seules les colonnes fournies : les échantillons d'échec (splash_up=0) sont
    # partiels, et les DEFAULT du schéma (engine_restart=0...) doivent s'appliquer.
    cols = [c for c in METRICS_COLUMNS if c in row]
    values = tuple(row.get(c) for c in cols)
    with _lock, contextlib.closing(_connect()) as conn:
        cur = conn.execute(
            "INSERT INTO metrics_samples (%s) VALUES (%s)"
            % (", ".join(cols), ", ".join("?" for _ in cols)),
            values,
        )
        conn.commit()
        return cur.lastrowid


# Projection de /api/series/metrics : `ts` + les 17 colonnes consommées par
# CHART_DEFS (static/index.html). SELECT * ramenait ~94 colonnes (~12 Mo pour
# limit=5000) ; cette projection doit rester alignée avec CHART_DEFS.
METRICS_CHART_COLUMNS = (
    "ts", "decode_tps", "output_tokens_per_sec", "active_requests",
    "active_prefill", "active_decode", "mem_current_bytes", "mem_peak_bytes",
    "kv_allocated_bytes", "cache_hit_rate", "cache_token_hit_rate",
    "gap_p50_ms", "gap_p95_ms", "gap_p99_ms", "ttft_p50_ms", "ttft_p95_ms",
    "ttft_own_prefill_p50_ms", "splash_up",
)


def metrics_series(since=None, until=None, limit=300):
    """Échantillons les plus récents (bornés par `limit`), renvoyés en ordre chronologique.

    Projection restreinte à METRICS_CHART_COLUMNS (voir ci-dessus) : pas de
    SELECT * — la réponse JSON ne porte que ce que les graphiques lisent.
    """
    clauses, args = [], []
    if since is not None:
        clauses.append("ts >= ?")
        args.append(since)
    if until is not None:
        clauses.append("ts <= ?")
        args.append(until)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with _lock, contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            f"SELECT {', '.join(METRICS_CHART_COLUMNS)} FROM metrics_samples{where} "
            "ORDER BY ts DESC, id DESC LIMIT ?",
            args + [int(limit)],
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def metrics_count():
    with _lock, contextlib.closing(_connect()) as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM metrics_samples").fetchone()
    return row["n"] if row else 0


def metrics_span():
    """(premier ts, dernier ts) — MIN/MAX sur l'index ts, O(1) même avec 800k lignes."""
    with _lock, contextlib.closing(_connect()) as conn:
        row = conn.execute(
            "SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM metrics_samples"
        ).fetchone()
    return dict(row) if row else {"first_ts": None, "last_ts": None}


def prune_metrics(cutoff_ts):
    """Supprime les échantillons antérieurs à cutoff_ts ; renvoie le nombre supprimé."""
    with _lock, contextlib.closing(_connect()) as conn:
        cur = conn.execute("DELETE FROM metrics_samples WHERE ts < ?", (cutoff_ts,))
        conn.commit()
        return cur.rowcount
