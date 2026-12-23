import os, stat, sys, tempfile
from pathlib import Path

repo = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(repo))
import server

def mode(p): return stat.S_IMODE(os.stat(p).st_mode)
def write(p, text): p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)

# (a) pas de config + pas de fichier -> génère, fichier 0600, réécrit
with tempfile.TemporaryDirectory() as d:
    kf, cf = Path(d)/"key", Path(d)/"config.json"
    k1 = server._load_or_generate_api_key(key_file=kf, config_file=cf)
    assert k1 and len(k1) >= 24 and kf.read_text().strip() == k1
    assert mode(kf) == 0o600 and mode(kf.parent) == 0o700, (oct(mode(kf)), oct(mode(kf.parent)))
    # config absente -> défaut false
    assert server._load_config(cf) == {"rotate_on_start": False}

# (b) fichier présent + rotate absent/false -> réutilise la même clé
with tempfile.TemporaryDirectory() as d:
    kf, cf = Path(d)/"key", Path(d)/"config.json"
    write(kf, "existing-key-123\n")
    assert server._load_or_generate_api_key(key_file=kf, config_file=cf) == "existing-key-123"
    write(cf, '{"rotate_on_start": false}\n')
    assert server._load_or_generate_api_key(key_file=kf, config_file=cf) == "existing-key-123"
    # config invalide -> défauts, ne pas planter, réutilise
    write(cf, "{not json")
    assert server._load_or_generate_api_key(key_file=kf, config_file=cf) == "existing-key-123"
    # config non-bool -> défaut false
    write(cf, '{"rotate_on_start": "yes"}')
    assert server._load_or_generate_api_key(key_file=kf, config_file=cf) == "existing-key-123"
    # fichier vide -> génère
    write(kf, "  \n"); write(cf, "{}")
    k = server._load_or_generate_api_key(key_file=kf, config_file=cf)
    assert k and k != "existing-key-123" and kf.read_text().strip() == k

# (c) rotate_on_start true -> nouvelle clé, fichier mis à jour
with tempfile.TemporaryDirectory() as d:
    kf, cf = Path(d)/"key", Path(d)/"config.json"
    write(kf, "old-key\n"); write(cf, '{"rotate_on_start": true}')
    k = server._load_or_generate_api_key(key_file=kf, config_file=cf)
    assert k and k != "old-key" and kf.read_text().strip() == k and mode(kf) == 0o600
    # second appel : encore nouvelle (rotate)
    assert server._load_or_generate_api_key(key_file=kf, config_file=cf) != k

# _write_config_file : atomique 0600, conserve les autres clés
with tempfile.TemporaryDirectory() as d:
    cf = Path(d)/"config.json"
    server._write_config_file(True, config_file=cf)
    assert cf.read_text() == '{"rotate_on_start":true}\n' and mode(cf) == 0o600
    write(cf, '{"other": 1}')
    server._write_config_file(False, config_file=cf)
    assert server._load_config(cf)["rotate_on_start"] is False
    assert "other" in cf.read_text()

print("ALL API KEY / CONFIG TESTS PASSED")
