"""Correctifs robustesse (D) : cache models, ordre _tick, deepcopy, HTTP/1.1, ioreg."""
import json
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

# --- system : _gpu restreint au bloc PerformanceStatistics (pas la 1re "model") ---
import system

fake_ioreg = (
    '"model" = "Wrong Earlier Entry"\n'
    '"PerformanceStatistics" = {"Device Utilization %"=42, "Renderer Utilization %"=7}\n'
    '"model" = "Apple M5 Ultra"\n'
)
system._run = lambda cmd, timeout=10: fake_ioreg if cmd[0] == "ioreg" else ""
gpu = system._gpu()
assert gpu["util"] == 42 and gpu["renderer"] == 7 and gpu["model"] == "Apple M5 Ultra", gpu
print("OK 1: _gpu model apres Device Utilization")

# _snapshot_uncached passe par le cache models_loaded (TTL), pas l'uncached
calls = {"n": 0}
system._models_loaded_uncached = lambda: calls.__setitem__("n", calls["n"] + 1) or [{"model": "m"}]
system._cache.clear()
system._ram = lambda: {}
system._gpu = lambda: {}
system._snapshot_uncached()
system._snapshot_uncached()
assert calls["n"] == 1, calls  # 2e appel servi par le cache TTL
print("OK 2: _snapshot_uncached via cache models_loaded")

# --- collector_splash : phases invalides -> {}, jamais d'exception ---
import collector_splash as cs

assert cs._parse_phases('{"decode": 1}') == {"decode": 1}
assert cs._parse_phases("not-json") == {}
assert cs._parse_phases("") == {}
assert cs._parse_phases(None) == {}
assert cs._parse_phases('"just-a-string"') == {}
print("OK 3: _parse_phases tolerant")

# live_summary : deepcopy — muter le retour ne touche pas _SNAPSHOT
cs._SNAPSHOT = {"ts": 1.0, "engine": {"model": "m"}}
cs._STATE = {"status": "ok", "last_ok_ts": 1.0}
out = cs.live_summary()
out["engine"]["model"] = "MUTATED"
assert cs._SNAPSHOT["engine"]["model"] == "m", cs._SNAPSHOT
print("OK 4: live_summary deepcopy isole")

# --- store : cache source_summary 5 s + isolation, metrics_latest supprime ---
import store

assert not hasattr(store, "metrics_latest")
with tempfile.TemporaryDirectory() as td:
    store.DB_PATH = pathlib.Path(td) / "t.db"
    store.init()
    store._source_summary_cache.update({"expires_at": 0.0, "value": None})
    a = store.source_summary()
    a["by_source"].append({"source": "MUTATED", "n": 99})
    b = store.source_summary()
    assert all(x["source"] != "MUTATED" for x in b["by_source"]), b
    print("OK 5: source_summary cache + isolation (metrics_latest supprime)")

# --- server : HTTP/1.1, toutes les reponses portent Content-Length ---
import server

assert server.Handler.protocol_version == "HTTP/1.1"
src = pathlib.Path(server.__file__).read_text()
assert 'send_header("Content-Length", "0")' in src
print("OK 6: Handler HTTP/1.1 + Content-Length: 0 sur 204/302")
print("ALL robustness-D tests OK")
