import os
import sys
from pathlib import Path

repo = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(repo))

# L'adresse de démarrage doit suivre la configuration, même hors réseau.
from unittest.mock import patch
with patch.dict(os.environ, {"SPLASHDASH_PUBLIC_IP": "203.0.113.8"}):
    import server
    assert server.PUBLIC_IP == "203.0.113.8", server.PUBLIC_IP

# CSP présente dans les en-têtes envoyés sur toutes les réponses
# (Handler.end_headers, point de passage unique).
headers = dict(server.SECURITY_HEADERS)
assert headers["Content-Security-Policy"] == (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'self'"), headers.get("Content-Security-Policy")

# Vérifier aussi la détection sans dépendre des interfaces du poste.
with patch.dict(os.environ, {"SPLASHDASH_PUBLIC_IP": ""}), patch.object(
        server.subprocess, "run") as run:
    run.return_value.stdout = "en0: flags=1\n    inet 192.0.2.7 netmask 0xffffff00\n"
    assert server._detect_public_ip() == "192.0.2.7"

# Anti-bruteforce : _LOCK_MAX_FAILURES (5) échecs dans la fenêtre -> verrou.
# Échecs 1..4 : pas de verrou (handlers -> 401) ; 5e : verrou (handlers -> 429).
server._LOGIN_FAILURES.clear()
server._LOGIN_LOCKED_UNTIL.clear()
ip = "198.51.100.23"
for n in range(1, server._LOCK_MAX_FAILURES):
    assert server._record_login_failure(ip) is False, n
    assert not server._login_locked(ip), n
assert server._record_login_failure(ip) is True, "5e échec doit verrouiller"
assert server._login_locked(ip)
assert server._record_login_failure(ip) is True  # 6e échec : toujours verrouillé
server._clear_login_failures(ip)
assert not server._login_locked(ip) and ip not in server._LOGIN_FAILURES
assert server._record_login_failure(ip) is False  # compteur repart de zéro

print("ALL LOGIN LOCK / SECURITY TESTS PASSED")
