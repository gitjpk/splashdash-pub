"""Tests du collecteur de log Splash (collector.py).

Couvre le rejeu d'un chunk de log après une erreur transitoire de la base :
l'état de parsing doit être rembobiné pour que le chunk relu produise les mêmes
empreintes (dédup), sinon des lignes en double apparaissent dans `requests`.
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(repo))

tmp = tempfile.mkdtemp()
os.environ["HOME"] = tmp  # store.DB_PATH est calculé à l'import depuis Path.home()

import store      # noqa: E402
import collector  # noqa: E402

store.DB_PATH = Path(tmp) / "history.db"
store.init()

LOG = Path(tmp) / "server.log"
collector.LOG_FILE = LOG

LOG_TEXT = (
    "── Starting meta-models/Muse-Glimmer, 22 Dec 2026 at 10:00:00\n"
    "10:00:01 Started · request 1 · input 100 · cached 0 · effort low\n"
    "10:00:02 TTFT of request 1: 120.0 ms: own prefill 100.0, claim wait 0.0, "
    "decode 20.0, other prefill 0.0, unit wait 0.0, rest 0.0\n"
    "10:00:03 Done · request 1 · input 100 · cached 0 · output 50 · TTFT 0.12s · "
    "50.0 tok/s · 4.0 tok/cycle\n"
    "10:00:04 Started · request 2 · input 200 · cached 0 · effort low\n"
    "10:00:05 TTFT of request 2: 130.0 ms: own prefill 110.0, claim wait 0.0, "
    "decode 20.0, other prefill 0.0, unit wait 0.0, rest 0.0\n"
    "10:00:06 Done · request 2 · input 200 · cached 0 · output 60 · TTFT 0.13s · "
    "60.0 tok/s · 4.0 tok/cycle\n"
)
LOG.write_text(LOG_TEXT, encoding="utf-8")


def rows():
    conn = sqlite3.connect(str(store.DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT line_no, gen, request_id, prompt_tokens, completion_tokens "
            "FROM requests ORDER BY id")]
    finally:
        conn.close()


# 1) panne transitoire au milieu du chunk : aucun doublon, état rembobiné
orig = store.insert_request
state = {"n": 0}


def flaky(row):
    state["n"] += 1
    if state["n"] == 2:
        raise sqlite3.OperationalError("database is locked")
    return orig(row)


store.insert_request = flaky
c = collector.Collector()
c._load_state()
try:
    c._pump()
    raise SystemExit("le pump devait propager l'erreur au milieu du chunk")
except sqlite3.OperationalError:
    pass
assert c._offset == 0, c._offset            # offset non avancé → chunk relu
assert c._line_no == 0, c._line_no          # état de parsing rembobiné
assert c._gen == 0, c._gen
assert len(rows()) == 1, rows()             # la 1re requête était déjà insérée

store.insert_request = orig
c._pump()
got = rows()
assert len(got) == 2, got
assert [r["request_id"] for r in got] == [1, 2], got
assert all(r["gen"] == 1 for r in got), got
assert [r["line_no"] for r in got] == [4, 7], got
assert [r["prompt_tokens"] for r in got] == [100, 200], got
print("OK 1: rejeu après erreur transitoire sans doublon")

# 2) un tick supplémentaire ne réinsère rien (idempotence)
c._pump()
assert len(rows()) == 2, rows()
print("OK 2: rejeu idempotent (dédup)")

# 3) log non terminé par \n : la dernière ligne partielle est reprise au tick suivant
LOG.write_text(LOG_TEXT + "10:00:07 Started · request 3 · input 300 · cached 0 · "
                          "effort low", encoding="utf-8")
c._pump()
rows_after_partial = rows()
LOG.write_text(LOG_TEXT + "10:00:07 Started · request 3 · input 300 · cached 0 · "
                          "effort low\n"
                          "10:00:08 Done · request 3 · input 300 · cached 0 · output 10 · "
                          "TTFT 0.10s · 10.0 tok/s · 4.0 tok/cycle\n", encoding="utf-8")
c._pump()
got3 = rows()
assert len(got3) == 3, got3
assert got3[-1]["request_id"] == 3 and got3[-1]["prompt_tokens"] == 300, got3[-1]
assert got3[-1]["line_no"] == 9, got3[-1]
print("OK 3: ligne partielle reprise (chunk précédent %d lignes)" % len(rows_after_partial))

print("ALL COLLECTOR TESTS PASSED")
