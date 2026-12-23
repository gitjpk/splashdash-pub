import sys, tempfile, time, os
from pathlib import Path

repo = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(repo))

tmp = tempfile.mkdtemp()
os.environ["HOME"] = tmp  # store.DB_PATH is computed at import from Path.home()

import store
store.DB_PATH = Path(tmp) / "history.db"
store.init()

now = time.time()
ts = int(now) - 5


def log_row(**kw):
    row = {
        "line_no": 1, "gen": 3, "request_id": 100, "ts_start": float(ts), "ts_end": float(ts + 2),
        "model": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K", "prompt": "", "response": "",
        "prompt_tokens": 161, "cached_tokens": 128, "completion_tokens": 42, "total_tokens": 203,
        "ttft_sec": 0.1409, "ttft_ms": 140.9, "ttft_parts": '{"own_prefill_ms": 140.1}',
        "total_time_sec": 0.3, "tokens_per_second": 200.0, "tokens_per_cycle": 6.1,
        "stop_reason": "done", "error_code": None, "effort": "low", "thinking": 1,
        "reuse_reason": "prompt parts from the cache at 128", "tools_count": 2,
        "tools_sig": "a7ce722a", "dialect": None, "source": "splash_log",
    }
    row.update(kw)
    return row


def proxy_row(**kw):
    row = {
        "line_no": None, "gen": None, "request_id": None, "ts_start": ts + 0.4,
        "ts_end": ts + 2.1, "model": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",
        "prompt": "user: bonjour", "response": "salut", "prompt_tokens": 161,
        "cached_tokens": 128, "completion_tokens": 42, "total_tokens": 203,
        "ttft_sec": 0.2, "ttft_ms": 200.0, "ttft_parts": None, "total_time_sec": 1.7,
        "tokens_per_second": 28.0, "tokens_per_cycle": None, "stop_reason": "end_turn",
        "error_code": None, "effort": None, "thinking": 1, "reuse_reason": None,
        "tools_count": None, "tools_sig": None, "dialect": "anthropic_messages",
        "source": "proxy", "endpoint": "/v1/messages", "user_agent": "curl/8.7",
        "http_status": 200, "streamed": 1, "thinking_tokens": 12,
    }
    row.update(kw)
    return row


# 1) log d'abord, puis proxy -> fusion, ligne log conservée
assert store.insert_request(log_row()) is True
assert store.record_request(proxy_row()) == "merged", "proxy doit fusionner avec le log"
rows, total = store.list_requests(limit=10)
assert total == 1, total
r = rows[0]
assert r["source"] == "proxy+log" and r["merged"] == 1, r
assert r["prompt"] == "user: bonjour" and r["response"] == "salut", r
assert r["endpoint"] == "/v1/messages" and r["dialect"] == "anthropic_messages", r
assert r["ttft_ms"] == 140.9 and r["effort"] == "low" and r["request_id"] == 100, r
assert r["stop_reason"] == "end_turn", r
assert r["total_time_sec"] == 1.7 and r["tokens_per_second"] == 200.0, r
assert r["thinking_tokens"] == 12 and r["user_agent"] == "curl/8.7", r
print("OK 1: log -> proxy fusion")

# 2) proxy d'abord, puis log -> fusion aussi
assert store.record_request(proxy_row(ts_start=ts + 100.3, ts_end=ts + 102.1)) == "inserted"
assert store.insert_request(log_row(line_no=2, request_id=101, ts_start=float(ts + 100),
                                    ts_end=float(ts + 102))) is True
rows, total = store.list_requests(limit=10)
assert total == 2, total
r = [x for x in rows if x["request_id"] == 101][0]
assert r["source"] == "proxy+log" and r["prompt"] == "user: bonjour", r
print("OK 2: proxy -> log fusion")

# 3) pas de fusion si les tokens diffèrent
assert store.record_request(proxy_row(ts_start=ts + 200.2, prompt_tokens=999,
                                      completion_tokens=7, ts_end=ts + 201)) == "inserted"
rows, total = store.list_requests(limit=10)
assert total == 3, total
print("OK 3: pas de faux appariement")

# 4) dédup idempotente
assert store.insert_request(log_row()) is False
assert store.record_request(proxy_row(ts_start=ts + 200.2, prompt_tokens=999,
                                      completion_tokens=7, ts_end=ts + 201)) == "duplicate"
rows, total = store.list_requests(limit=10)
assert total == 3, total
print("OK 4: dédup")

# 5) filtres
rows, total = store.list_requests(source="proxy+log")
assert total == 2, total
rows, total = store.list_requests(q="bonjour")
assert total == 3, total  # les 2 fusions + la ligne proxy seule
rows, total = store.list_requests(endpoint="/v1/messages")
assert total == 3, total
rows, total = store.list_requests(model="meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K")
assert total == 3, total
rows, total = store.list_requests(since=ts + 50)
assert total == 2, total
rows, total = store.list_requests(limit=1, offset=1)
assert len(rows) == 1 and total == 3, (rows, total)
ss = store.source_summary()
assert {x["source"]: x["n"] for x in ss["by_source"]} == {"proxy+log": 2, "proxy": 1}, ss
print("OK 5: filtres + source_summary")

# 5b) carte 4 : summary filtré par période + comparaison par dimension
s = store.global_summary()
assert s["requests"] == 3, s
s = store.global_summary(since=ts + 50)
assert s["requests"] == 2, s
s = store.global_summary(since=ts + 50, until=ts + 150)
assert s["requests"] == 1, s
g = store.compare_groups("prompt_size")
assert [x["group"] for x in g] == ["< 1k"], g  # 161 et 999 tokens < 1k
assert sum(x["requests"] for x in g) == 3, g
assert abs(g[0]["avg_tps"] - (200.0 + 200.0 + 28.0) / 3) < 1e-6, g
g = store.compare_groups("source")
assert {x["group"]: x["requests"] for x in g} == {"proxy+log": 2, "proxy": 1}, g
g = store.compare_groups("dialect")
assert sum(x["requests"] for x in g) == 3 and g[0]["group"] == "anthropic_messages", g
assert sum(x["requests"] for x in store.compare_groups("period")) == 3
assert sum(x["requests"] for x in store.compare_groups("endpoint")) == 3
assert sum(x["requests"] for x in store.compare_groups("stop_reason")) == 3
for d in store.COMPARE_DIMS:
    assert isinstance(store.compare_groups(d), list), d
try:
    store.compare_groups("model; DROP TABLE requests")
    raise SystemExit("compare_groups doit refuser une dimension inconnue")
except ValueError:
    pass
print("OK 5b: summary période + compare_groups")

# 6) migration d'une base ancienne (sans les colonnes carte 3)
import sqlite3
old = Path(tmp) / "old.db"
conn = sqlite3.connect(str(old))
conn.executescript("""CREATE TABLE requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, req_hash TEXT UNIQUE, line_no INTEGER, gen INTEGER,
  request_id INTEGER, ts_start REAL, ts_end REAL, model TEXT, prompt TEXT, response TEXT,
  prompt_tokens INTEGER, cached_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
  ttft_sec REAL, ttft_ms REAL, ttft_parts TEXT, total_time_sec REAL, tokens_per_second REAL,
  tokens_per_cycle REAL, stop_reason TEXT, error_code TEXT, effort TEXT, thinking INTEGER,
  reuse_reason TEXT, tools_count INTEGER, tools_sig TEXT, dialect TEXT, source TEXT);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);""")
conn.commit(); conn.close()
store.DB_PATH = old
store.init()
cols = {r["name"] for r in store._connect().execute("PRAGMA table_info(requests)")}
for c in ("endpoint", "user_agent", "http_status", "streamed", "thinking_tokens", "merged"):
    assert c in cols, c
assert store.insert_request(log_row()) is True
print("OK 6: migration ALTER TABLE")
print("ALL STORE TESTS PASSED")
