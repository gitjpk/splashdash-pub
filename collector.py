"""Tail ~/Library/Logs/Splash/server.log and persist every finished request.

Le log Splash est en append pur (pas de rotation) : lecture par byte offset croissant,
état persisté dans la table `meta` de ~/.splashdash/history.db. Grammaire des lignes
(voir FINDINGS.md §8 et docs/samples/server.log.excerpt.txt) :
  ── Starting <modèle>, <JJ Mon AAAA> at <HH:MM:SS>   → nouvelle génération, modèle courant
  HH:MM:SS Started · request N · input X · cached Y · reuse ended: … · effort E
  HH:MM:SS TTFT of request N: <ms> ms: own prefill .., claim wait .., decode .., other prefill .., unit wait .., rest ..
  HH:MM:SS Done · request N · input X · cached Y · output Z · [tools C·sig ·] TTFT 0.1s · R tok/s · C tok/cycle
  HH:MM:SS Cancelled · request N · …  (même forme que Done)
  HH:MM:SS Error · request N · <code> · …   ou   Error · <code> · POST <path>
  HH:MM:SS Retry · request N · …            (ignoré : la requête reste en attente)

Un bloc Started + TTFT + Done/Cancelled est joint par (gen, request id) ; les ids
redémarrent à 1 à chaque ── Starting, d'où la clé (génération, id).
"""

import datetime
import json
import math
import re
import threading
import time
from pathlib import Path

import store

LOG_FILE = Path.home() / "Library" / "Logs" / "Splash" / "server.log"
POLL_SEC = 1.0
# Lecture maximale par tick (premier passage sur un gros log) : évite un pic mémoire.
READ_CHUNK = 4 * 1024 * 1024
# Pending en vol : borne dure (ids uniques par génération, reste petit en pratique).
MAX_PENDING = 512

STARTING_RE = re.compile(
    r"^── Starting (.+), (\d{1,2}) ([A-Z][a-z]{2}) (\d{4}) at (\d{2}):(\d{2}):(\d{2})\s*$"
)
TIMED_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2}) (.+)$")
TTFT_RE = re.compile(
    r"^TTFT of request (\d+): ([\d.,]+) ms: own prefill ([\d.,]+), claim wait ([\d.,]+), "
    r"decode ([\d.,]+), other prefill ([\d.,]+), unit wait ([\d.,]+), rest ([\d.,]+)"
)
TOOLS_RE = re.compile(r"^tools (\d+)·([0-9a-fA-F]+)$")
TTFT_S_RE = re.compile(r"^TTFT ([\d.]+)s$")
MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}


def _float(raw):
    """'64,186' / '138.611' -> float fini, sinon None."""
    if raw is None:
        return None
    try:
        value = float(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _int(raw):
    value = _float(raw)
    return int(value) if value is not None else None


class Collector(threading.Thread):
    """Suit le log Splash en continu et écrit chaque requête terminée dans SQLite."""

    def __init__(self):
        super().__init__(daemon=True, name="splash-collector")
        self._stop_event = threading.Event()
        self.status = "starting"
        self.last_error = None
        self.requests_seen = 0
        self._loaded = False
        self._offset = 0
        self._inode = None
        self._gen = 0
        self._model = None
        self._last_ts = 0.0
        self._line_no = 0
        self._cur_date = None  # datetime.date ancrée par la ligne ── Starting
        self._pending = {}  # (gen, request_id) -> dict

    def stop(self):
        self._stop_event.set()

    def run(self):
        while not self._stop_event.is_set():
            try:
                self._pump()
            except Exception as exc:  # keep the collector alive
                self.last_error = str(exc)
                self.status = f"error: {exc}"
            if self._stop_event.is_set():
                break
            self._stop_event.wait(POLL_SEC)
        self.status = "stopped"

    # ---------- état persisté (meta) ----------

    def _load_state(self):
        self._offset = int(_float(store.get_meta("collector_offset", 0)) or 0)
        inode = _int(store.get_meta("collector_inode", ""))
        self._inode = inode if inode else None
        self._gen = _int(store.get_meta("collector_gen", 0)) or 0
        self._model = store.get_meta("collector_model", None) or None
        self._last_ts = _float(store.get_meta("collector_last_ts", 0)) or 0.0
        self._line_no = _int(store.get_meta("collector_line_no", 0)) or 0
        if self._last_ts:
            self._cur_date = datetime.date.fromtimestamp(self._last_ts)
        self._loaded = True

    def _save_state(self):
        store.set_meta_many({
            "collector_offset": self._offset,
            "collector_inode": self._inode if self._inode is not None else "",
            "collector_gen": self._gen,
            "collector_model": self._model or "",
            "collector_last_ts": round(self._last_ts, 3),
            "collector_line_no": self._line_no,
        })

    # ---------- boucle de lecture ----------

    def _pump(self):
        if not self._loaded:
            self._load_state()
        try:
            st = LOG_FILE.stat()
        except OSError:
            self.status = "waiting-for-log"
            return
        if self._inode is None:
            self._inode = st.st_ino
        elif st.st_ino != self._inode:
            # Fichier remplacé/roté : on repart du début du nouveau fichier.
            self._inode = st.st_ino
            self._offset = 0
            self._pending.clear()
        if st.st_size < self._offset:
            # Troncature : idem. line_no continue (hash unique), gen suit les Starting.
            self._offset = 0
            self._pending.clear()

        if st.st_size == self._offset:
            self.status = "tailing"
            self._save_state()
            return

        with LOG_FILE.open("rb") as fh:
            fh.seek(self._offset)
            chunk = fh.read(READ_CHUNK)
        if not chunk:
            self.status = "tailing"
            return

        # Lignes complètes uniquement : si le chunk ne finit pas par \n, le dernier
        # élément est une ligne partielle (reprise au tick suivant, offset non avancé).
        parts = chunk.split(b"\n")[:-1]
        # Si une ligne échoue en cours de chunk (ex. SQLite « database is locked »),
        # l'offset n'est pas avancé et le chunk sera relu au tick suivant : on rembobine
        # donc l'état de parsing (n° de ligne, génération, modèle, date, pending) pour
        # que le rejeu recalcule exactement les mêmes empreintes → dédup, pas de doublon.
        saved = (self._line_no, self._gen, self._model, self._last_ts, self._cur_date,
                 {key: dict(val) for key, val in self._pending.items()})
        consumed = 0
        try:
            for raw in parts:
                consumed += len(raw) + 1
                text = raw.decode("utf-8", "replace").rstrip("\r")
                self._line_no += 1
                self._process_line(text)
        except Exception:
            (self._line_no, self._gen, self._model, self._last_ts, self._cur_date,
             self._pending) = saved
            raise
        self._offset += consumed
        self.status = "tailing"
        self.last_error = None
        self._save_state()

    # ---------- parsing d'une ligne ----------

    def _ts_for(self, h, mi, s):
        if self._cur_date is None:
            # Pas encore de ── Starting vu (ex. reprise en cours de fichier) : date du fichier.
            try:
                self._cur_date = datetime.date.fromtimestamp(LOG_FILE.stat().st_mtime)
            except OSError:
                self._cur_date = datetime.date.today()
        cur = self._cur_date
        ts = time.mktime((cur.year, cur.month, cur.day, h, mi, s, 0, 0, -1))
        if self._last_ts and ts < self._last_ts - 43200:
            # Passage de minuit : la ligne horodatée appartient au lendemain.
            cur = cur + datetime.timedelta(days=1)
            self._cur_date = cur
            ts = time.mktime((cur.year, cur.month, cur.day, h, mi, s, 0, 0, -1))
        return ts

    def _process_line(self, text):
        m = STARTING_RE.match(text)
        if m:
            month = MONTHS.get(m.group(3))
            if month:
                self._cur_date = datetime.date(int(m.group(4)), month, int(m.group(2)))
                ts = time.mktime((self._cur_date.year, self._cur_date.month,
                                  self._cur_date.day, int(m.group(5)),
                                  int(m.group(6)), int(m.group(7)), 0, 0, -1))
            else:
                ts = self._last_ts
            self._model = m.group(1)
            self._gen += 1
            self._last_ts = ts
            self._pending.clear()
            return

        m = TIMED_RE.match(text)
        if not m:
            return
        h, mi, s, body = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
        ts = self._ts_for(h, mi, s)
        self._last_ts = ts

        if body.startswith("Started · request "):
            self._on_started(body, ts)
        elif body.startswith("TTFT of request "):
            self._on_ttft(body)
        elif body.startswith("Done · request "):
            self._finalize(body, ts, "done")
        elif body.startswith("Cancelled · request "):
            self._finalize(body, ts, "cancelled")
        elif body.startswith("Error · "):
            self._on_error(body, ts)
        # Retry · request N et lignes de cycle de vie : ignorés (pending conservé).

    @staticmethod
    def _parse_fields(body):
        """Découpe `Kind · champs …` (séparateur « · » = U+00B7) en dict."""
        out = {
            "req_id": None, "input": None, "cached": None, "output": None,
            "reuse": None, "effort": None, "tools_count": None, "tools_sig": None,
            "ttft_s": None, "tps": None, "tpc": None, "thinking": None,
        }
        for seg in body.split(" · ")[1:]:
            seg = seg.strip()
            if seg.startswith("request "):
                out["req_id"] = _int(seg[len("request "):])
            elif seg.startswith("input "):
                out["input"] = _int(seg[len("input "):])
            elif seg.startswith("cached "):
                out["cached"] = _int(seg[len("cached "):])
            elif seg.startswith("output "):
                out["output"] = _int(seg[len("output "):])
            elif seg.startswith("reuse ended: "):
                out["reuse"] = seg[len("reuse ended: "):]
            elif seg.startswith("effort "):
                out["effort"] = seg[len("effort "):]
            elif seg.startswith("tools "):
                mt = TOOLS_RE.match(seg)
                if mt:
                    out["tools_count"] = int(mt.group(1))
                    out["tools_sig"] = mt.group(2)
            elif seg.startswith("TTFT "):
                mt = TTFT_S_RE.match(seg)
                if mt:
                    out["ttft_s"] = _float(mt.group(1))
            elif seg.endswith(" tok/s"):
                out["tps"] = _float(seg[:-len(" tok/s")])
            elif seg.endswith(" tok/cycle"):
                out["tpc"] = _float(seg[:-len(" tok/cycle")])
            elif seg == "thinking on":
                out["thinking"] = 1
            elif seg == "thinking off":
                out["thinking"] = 0
            elif seg == "enable_thinking true":
                out["thinking"] = 1
            elif seg == "enable_thinking false":
                out["thinking"] = 0
        return out

    def _pending_slot(self, req_id):
        key = (self._gen, req_id)
        if key not in self._pending and len(self._pending) >= MAX_PENDING:
            # Purge du plus ancien (dict ordonné par insertion).
            self._pending.pop(next(iter(self._pending)), None)
        return key, self._pending.setdefault(key, {})

    def _on_started(self, body, ts):
        f = self._parse_fields(body)
        if f["req_id"] is None:
            return
        _, slot = self._pending_slot(f["req_id"])
        slot.update({
            "ts_start": ts,
            "ts_hms": time.strftime("%H:%M:%S", time.localtime(ts)),
            "input": f["input"],
            "cached": f["cached"],
            "effort": f["effort"],
            "thinking": f["thinking"],
            "reuse": f["reuse"],
        })

    def _on_ttft(self, body):
        m = TTFT_RE.match(body)
        if not m:
            return
        req_id = int(m.group(1))
        _, slot = self._pending_slot(req_id)
        slot["ttft_ms"] = _float(m.group(2))
        slot["ttft_parts"] = {
            "own_prefill_ms": _float(m.group(3)),
            "claim_wait_ms": _float(m.group(4)),
            "decode_ms": _float(m.group(5)),
            "other_prefill_ms": _float(m.group(6)),
            "unit_wait_ms": _float(m.group(7)),
            "rest_ms": _float(m.group(8)),
        }

    def _finalize(self, body, ts, status):
        f = self._parse_fields(body)
        if f["req_id"] is None:
            return
        key = (self._gen, f["req_id"])
        p = self._pending.pop(key, None) or {}

        prompt_tokens = f["input"] if f["input"] is not None else (p.get("input") or 0)
        cached_tokens = f["cached"] if f["cached"] is not None else (p.get("cached") or 0)
        completion_tokens = f["output"] if f["output"] is not None else 0
        ttft_ms = p.get("ttft_ms")
        ttft_sec = (ttft_ms / 1000.0) if ttft_ms is not None else (f["ttft_s"] or 0.0)
        tps = f["tps"] or 0.0
        tpc = f["tpc"]
        if tps > 0 and completion_tokens is not None:
            total_time = ttft_sec + completion_tokens / tps
        elif p.get("ts_start") is not None:
            total_time = max(0.0, ts - p["ts_start"])
        else:
            total_time = 0.0
        ts_start = p.get("ts_start")
        if ts_start is None:
            ts_start = max(0.0, ts - total_time)

        thinking = p.get("thinking")
        if f["thinking"] is not None:
            thinking = f["thinking"]
        parts = p.get("ttft_parts")
        row = {
            "line_no": self._line_no,
            "gen": self._gen,
            "request_id": f["req_id"],
            "ts_start": ts_start,
            "ts_end": ts,
            "model": self._model,
            "prompt": "",
            "response": "",
            "prompt_tokens": int(prompt_tokens),
            "cached_tokens": int(cached_tokens),
            "completion_tokens": int(completion_tokens),
            "total_tokens": int(prompt_tokens + completion_tokens),
            "ttft_sec": round(ttft_sec, 4),
            "ttft_ms": ttft_ms,
            "ttft_parts": json.dumps(parts) if parts else None,
            "total_time_sec": round(total_time, 4),
            "tokens_per_second": tps,
            "tokens_per_cycle": tpc,
            "stop_reason": status,
            "error_code": None,
            "effort": p.get("effort"),
            "thinking": thinking,
            "reuse_reason": p.get("reuse"),
            "tools_count": f["tools_count"],
            "tools_sig": f["tools_sig"],
            "dialect": None,
            "source": "splash_log",
        }
        if store.insert_request(row):
            self.requests_seen += 1

    def _on_error(self, body, ts):
        parts = body.split(" · ")
        req_id = None
        error_code = None
        dialect = None
        if len(parts) >= 3 and parts[1].startswith("request "):
            req_id = _int(parts[1][len("request "):])
            error_code = parts[2].strip() or None
        else:
            error_code = parts[1].strip() if len(parts) > 1 else None
            dialect = " · ".join(parts[2:]).strip() or None
        p = {}
        if req_id is not None:
            p = self._pending.pop((self._gen, req_id), None) or {}
        ttft_ms = p.get("ttft_ms")
        ts_start = p.get("ts_start")
        if ts_start is None:
            ts_start = ts
        row = {
            "line_no": self._line_no,
            "gen": self._gen,
            "request_id": req_id,
            "ts_start": ts_start,
            "ts_end": ts,
            "model": self._model,
            "prompt": "",
            "response": "",
            "prompt_tokens": p.get("input"),
            "cached_tokens": p.get("cached"),
            "completion_tokens": None,
            "total_tokens": p.get("input"),
            "ttft_sec": (ttft_ms / 1000.0) if ttft_ms is not None else None,
            "ttft_ms": ttft_ms,
            "ttft_parts": None,
            "total_time_sec": (round(max(0.0, ts - ts_start), 4) if req_id is not None else 0.0),
            "tokens_per_second": None,
            "tokens_per_cycle": None,
            "stop_reason": "error",
            "error_code": error_code,
            "effort": p.get("effort"),
            "thinking": p.get("thinking"),
            "reuse_reason": p.get("reuse"),
            "tools_count": None,
            "tools_sig": None,
            "dialect": dialect,
            "source": "splash_log",
        }
        if store.insert_request(row):
            self.requests_seen += 1


if __name__ == "__main__":
    # Rattrapage manuel : draine le log dans la base puis rend la main.
    import sys
    store.init()
    c = Collector()
    c._load_state()
    c._pump()
    print(f"requests={c.requests_seen} status={c.status} offset={c._offset} gen={c._gen} line={c._line_no}")
    sys.exit(0)
