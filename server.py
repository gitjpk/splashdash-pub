"""HTTP server + JSON API for the Splash performance dashboard (splashdash).

Authentication: a persistent API key (secrets.token_urlsafe(24)) stored
(chmod 600) in ~/.splashdash/key and reused across restarts, so sessions
survive a restart by default. Setting "rotate_on_start": true in
~/.splashdash/config.json (or the Settings toggle) generates a fresh key
on each start, invalidating all sessions. The key is NEVER printed in
the log; the log itself is tightened to 0600 at every start.
Browsers use a session cookie (HMAC-SHA256 of the key); API clients may
send ``Authorization: Bearer <key>`` instead. Every response carries
Content-Security-Policy (default-src 'none', inline autorisé pour le
script/style du front et de /login, aucun tiers), X-Content-Type-Options:
nosniff, X-Frame-Options: DENY and Referrer-Policy: no-referrer. See README.
"""

import collector
import collector_splash
import proxy_recorder
import gzip
import hashlib
import hmac
import html
import json
import os
import ipaddress
import secrets
import signal
import socket
import subprocess
import threading
import time
import traceback
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import store
import system

STATIC_DIR = Path(__file__).parent / "static"
HOST = "0.0.0.0"
PORT = 8090
def _detect_public_ip():
    """IP LAN affichée dans l'URL « Login: » au démarrage.

    Priorité : SPLASHDASH_PUBLIC_IP (IPv4 explicite) ; sinon première IPv4
    non-loopback/non-link-local hors de l'interface de la route par défaut
    (pour privilégier le réseau local sur un hôte multiréseau) ;
    sinon la première IPv4 détectée ; sinon
    l'IP d'interface sortante (socket UDP vers 192.0.2.1, sans trafic) ;
    sinon 127.0.0.1. Jamais d'IP codée en dur. Best effort : ne lève pas.
    """
    env_ip = os.environ.get("SPLASHDASH_PUBLIC_IP", "").strip()
    if env_ip:
        try:
            if ipaddress.ip_address(env_ip).version == 4:
                return env_ip
        except ValueError:
            pass
    try:
        out = subprocess.run(["ifconfig", "-a"], capture_output=True,
                             text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    found = []  # (interface, ip) dans l'ordre d'énumération
    iface = None
    for line in out.splitlines():
        if line and not line[0].isspace() and ":" in line and line.split(":", 1)[0].isalnum():
            iface = line.split(":", 1)[0]
        elif iface and line.lstrip().startswith("inet "):
            addr = line.split()[1]
            try:
                ip = ipaddress.ip_address(addr)
            except ValueError:
                continue
            if ip.version == 4 and not ip.is_loopback and not ip.is_link_local:
                found.append((iface, addr))
    default_iface = None
    try:
        route = subprocess.run(["route", "-n", "get", "default"],
                               capture_output=True, text=True, timeout=2).stdout
        for line in route.splitlines():
            if line.strip().startswith("interface:"):
                default_iface = line.split(":", 1)[1].strip()
                break
    except (OSError, subprocess.SubprocessError):
        pass
    if len(found) > 1:
        for iface, addr in found:
            if iface != default_iface:
                return addr
    if found:
        return found[0][1]
    try:  # IP de l'interface sortante, sans émettre de paquet
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("192.0.2.1", 80))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return "127.0.0.1"


PUBLIC_IP = _detect_public_ip()

KEY_FILE = Path.home() / ".splashdash" / "key"
CONFIG_FILE = Path.home() / ".splashdash" / "config.json"
COOKIE_NAME = "splashdash_session"

# Log de lancement (StandardOutPath/StandardErrorPath du LaunchAgent
# local.splashdash, ou redirection nohup de restart.sh). Il ne doit être
# lisible que par son propriétaire : 0600, appliqué à chaque démarrage.
LOG_FILE = Path(os.environ.get("SPLASHDASH_LOG") or "/tmp/splashdash.log")
LOG_FILE_MODE = 0o600

# En-têtes de sécurité envoyés sur TOUTES les réponses (HTML, JSON, fichiers
# statiques, 302 du lien magique, 401, 204, 404/501 de send_error).
# Referrer-Policy: no-referrer car la clé peut transiter dans l'URL (/?key=…).
SECURITY_HEADERS = (
    ("Content-Security-Policy",
     "default-src 'none'; script-src 'self' 'unsafe-inline'; "
     "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
     "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
     "form-action 'self'"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)

# Corps de requête (POST /api/login) : borne dure. Au-delà -> 400.
MAX_BODY_BYTES = 65536

# Clé d'auth : persistante par défaut (réutilisée via ~/.splashdash/key),
# rotation au démarrage opt-in via ~/.splashdash/config.json
# {"rotate_on_start": true} (lu aussi via GET/POST /api/settings).
DEFAULT_CONFIG = {"rotate_on_start": False}


def _ensure_data_dir(path):
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
    except OSError:
        pass


def _atomic_write(path, text):
    """Écriture atomique 0600 : fichier temporaire dans le même dossier,
    chmod 0600 avant os.replace, puis chmod 0600 après (par prudence)."""
    _ensure_data_dir(path)
    tmp = path.parent / (path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(str(tmp), str(path))
    finally:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
    os.chmod(path, 0o600)


def _load_config(config_file=None):
    """Lit config.json ; absent/invalide/non-dict/type non-bool -> défauts."""
    cfg = dict(DEFAULT_CONFIG)
    path = CONFIG_FILE if config_file is None else config_file
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return cfg
    if isinstance(data, dict) and isinstance(data.get("rotate_on_start"), bool):
        cfg["rotate_on_start"] = data["rotate_on_start"]
    return cfg


def _write_config_file(rotate_on_start, config_file=None):
    """Écrit config.json (atomique, 0600), en conservant les autres clés."""
    path = CONFIG_FILE if config_file is None else config_file
    cfg = {}
    try:
        data = json.loads(Path(path).read_text())
        if isinstance(data, dict):
            cfg = data
    except (OSError, ValueError):
        pass
    cfg["rotate_on_start"] = rotate_on_start
    _atomic_write(path, json.dumps(cfg, separators=(",", ":")) + "\n")


def _write_key_file(key=None, key_file=None):
    try:
        path = KEY_FILE if key_file is None else key_file
        _atomic_write(path, (API_KEY if key is None else key) + "\n")
    except OSError as exc:
        print(f"Warning: could not write key file {path}: {exc}")


def _load_or_generate_api_key(key_file=None, config_file=None):
    """Clé persistante par défaut ; nouvelle clé seulement si
    rotate_on_start est true ou si aucun fichier de clé utilisable n'existe.
    Réécrit toujours le fichier pour qu'il reflète la clé courante."""
    kf = KEY_FILE if key_file is None else key_file
    if _load_config(config_file)["rotate_on_start"]:
        key = secrets.token_urlsafe(24)
    else:
        key = ""
        try:
            key = Path(kf).read_text().strip()
        except OSError:
            pass
        if not key:
            key = secrets.token_urlsafe(24)
    _write_key_file(key=key, key_file=kf)
    return key


API_KEY = _load_or_generate_api_key()
SESSION_TOKEN = hmac.new(API_KEY.encode(), b"session", hashlib.sha256).hexdigest()

# Anti-bruteforce, memory only, per client IP.
_LOGIN_FAILURES = {}   # ip -> [timestamps of recent failures]
_LOGIN_LOCKED_UNTIL = {}  # ip -> epoch until which logins are refused
_LOCK_MAX_FAILURES = 5
_LOCK_WINDOW_SEC = 60
_LOCK_DURATION_SEC = 30
_LOGIN_LOCK = threading.Lock()  # requêtes threadées : protège les deux dicts


def _session_cookie_value():
    return (f"{COOKIE_NAME}={SESSION_TOKEN}; HttpOnly; "
            "SameSite=Lax; Path=/")


def _logout_cookie_value():
    return (f"{COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; "
            "Max-Age=0")


def _secure_log_file():
    """Ramène le fichier de log à 0600 (best effort, jamais bloquant).

    launchd crée StandardOutPath avec l'umask de l'utilisateur (0644 par
    défaut) et ne resserre jamais le mode ensuite ; le plist déclare
    Umask 077, mais un fichier déjà existant garde son mode d'origine.
    On force donc le mode à chaque démarrage, avant toute écriture.
    """
    try:
        if LOG_FILE.exists():
            os.chmod(LOG_FILE, LOG_FILE_MODE)
    except OSError as exc:
        print(f"Warning: could not chmod {LOG_FILE}: {exc}")

def _key_matches(candidate):
    if not isinstance(candidate, str) or not candidate:
        return False
    return hmac.compare_digest(candidate.encode(), API_KEY.encode())


def _login_locked(ip):
    now = time.time()
    with _LOGIN_LOCK:
        until = _LOGIN_LOCKED_UNTIL.get(ip, 0)
        if until and now >= until:
            _LOGIN_LOCKED_UNTIL.pop(ip, None)  # purge des verrous expirés
            return False
        return now < until


def _record_login_failure(ip):
    """Record a failure; return True if the IP is now locked (>=5 in 60 s).

    Avec _LOCK_MAX_FAILURES = 5, le 5e échec dans la fenêtre verrouille
    l'IP : les handlers renvoient 429 dès le 5e échec (401 pour les
    1er à 4e), pas au 6e.

    Appelé depuis des threads concurrents : tout est sous _LOGIN_LOCK. Les
    entrées expirées (échecs de plus de 60 s, verrous échus) sont purgées au
    passage pour que les dicts par IP ne grossissent pas indéfiniment.
    """
    now = time.time()
    with _LOGIN_LOCK:
        for old_ip in list(_LOGIN_FAILURES):
            recent = [t for t in _LOGIN_FAILURES[old_ip] if now - t < _LOCK_WINDOW_SEC]
            if recent:
                _LOGIN_FAILURES[old_ip] = recent
            else:
                del _LOGIN_FAILURES[old_ip]
        for old_ip in list(_LOGIN_LOCKED_UNTIL):
            if _LOGIN_LOCKED_UNTIL[old_ip] <= now:
                del _LOGIN_LOCKED_UNTIL[old_ip]
        fails = _LOGIN_FAILURES.get(ip, [])
        fails.append(now)
        _LOGIN_FAILURES[ip] = fails
        if len(fails) >= _LOCK_MAX_FAILURES:
            _LOGIN_LOCKED_UNTIL[ip] = now + _LOCK_DURATION_SEC
            return True
        return False


def _clear_login_failures(ip):
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(ip, None)
        _LOGIN_LOCKED_UNTIL.pop(ip, None)


# ---------- validation des paramètres de query string ----------

# Borne dure de `limit` : sans elle, SQLite LIMIT -1 = illimité et un client
# peut demander toute la table (plusieurs Mo). Le front plafonne déjà à 500.
MAX_PAGE_LIMIT = 500
# /api/series/metrics : ~57 600 échantillons/jour à 1,5 s ; borne plus large mais finie.
MAX_METRICS_LIMIT = 5000


class _BadParam(Exception):
    """Paramètre de query string invalide -> 400 {"error": "bad <name>"}."""

    def __init__(self, name):
        Exception.__init__(self, name)
        self.name = name


class _BadBody(Exception):
    """Content-Length invalide, hors bornes ou corps tronqué -> 400."""


def _int_arg(qs, name, default, minimum=None, maximum=None):
    """Entier de query string validé. Absent ou vide -> `default`.
    Non entier (ou hors [minimum, maximum]) -> _BadParam(name)."""
    raw = (qs.get(name) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _BadParam(name)
    if minimum is not None and value < minimum:
        raise _BadParam(name)
    if maximum is not None and value > maximum:
        raise _BadParam(name)
    return value


def _float_arg(qs, name, default=None):
    """Flottant (epoch seconds) de query string validé. Absent ou vide -> `default`.
    Non numérique ou non fini (nan, inf) -> _BadParam(name)."""
    raw = (qs.get(name) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise _BadParam(name)
    if value != value or value in (float("inf"), float("-inf")):
        raise _BadParam(name)
    return value


# Page /login autonome. Duplique le style de l'overlay de index.html (M20,
# non mutualisé : la page doit rester servable sans index.html ni JS du front).
# `error` n'est jamais une entrée utilisateur : uniquement des messages fixes
# décidés par le serveur, échappés par précaution.
_LOGIN_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connexion — Splash Dashboard</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #fff; color: #18181b; }
  .login { position: fixed; inset: 0; display: flex; align-items: center;
           justify-content: center; }
  .login-box { width: 320px; padding: 32px; border: 1px solid #e4e4e7;
               border-radius: 12px; background: #f7f7f8; }
  .login-box h1 { font-size: 18px; margin-bottom: 8px; }
  .login-box p { color: #71717a; font-size: 13px; margin-bottom: 20px; }
  .login-box input { width: 100%; padding: 10px 12px; border: 1px solid #e4e4e7;
                     border-radius: 8px; font-family: ui-monospace, monospace;
                     font-size: 13px; margin-bottom: 12px; }
  .login-box button { width: 100%; padding: 10px; border: none; border-radius: 8px;
                      background: #2563eb; color: #fff; font-size: 14px; cursor: pointer; }
  .login-error { color: #dc2626; font-size: 12px; margin-top: 8px; }
</style></head>
<body><div class="login"><form class="login-box" id="f">
  <h1>Splash Dashboard</h1>
  <p>Clé d'accès persistante (voir ~/.splashdash/key).</p>
  <input id="k" type="password" autocomplete="current-password" aria-label="Clé d'accès" placeholder="Clé" autofocus>
  <button type="submit">Se connecter</button>
  <div class="login-error" id="e" style="@@ERR_STYLE@@">@@ERR@@</div>
</form></div>
<script>
document.getElementById('f').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const err = document.getElementById('e');
  const r = await fetch('/api/login', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({key: document.getElementById('k').value})});
  if (r.ok) { location.replace('/'); }
  else { err.style.display = 'block';
         err.textContent = r.status === 429 ? 'Trop de tentatives, réessayez dans 30 s.'
                                            : 'Clé invalide.'; }
});
</script></body></html>"""


def _login_page(error=None):
    err = html.escape(error, quote=True) if error else ""
    return (_LOGIN_PAGE_TEMPLATE
            .replace("@@ERR_STYLE@@", "display:block" if err else "display:none")
            .replace("@@ERR@@", err))


class Handler(BaseHTTPRequestHandler):
    server_version = "splashdash/1.0"
    # Keep-alive : toutes les réponses émettent Content-Length (ou 0 pour
    # 204/302) — voir _send/_send_file/_unauthorized/_get. Sans ça, HTTP/1.0
    # fermait chaque connexion (le polling UI toutes les 10 s en subissait le coût).
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # keep the terminal clean

    def end_headers(self):
        # Point de passage unique de TOUTES les réponses : _send(),
        # _send_file(), le 204 favicon, les 302 du lien magique et de
        # _unauthorized(), les 400/401/429 de do_POST et les réponses
        # d'erreur de send_error() (400/404/501). Aucun en-tête de sécurité
        # ne peut donc être oublié sur une réponse.
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        BaseHTTPRequestHandler.end_headers(self)

    def _write_body(self, data):
        # HEAD : mêmes statut + en-têtes que GET, corps supprimé.
        if self.command != "HEAD":
            self.wfile.write(data)

    # ---------- auth helpers ----------

    def _is_authed(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer ") and _key_matches(auth[len("Bearer "):].strip()):
            return True
        raw = self.headers.get("Cookie") or ""
        try:
            jar = cookies.SimpleCookie()
            jar.load(raw)
        except Exception:
            return False
        morsel = jar.get(COOKIE_NAME)
        if morsel and morsel.value:
            return hmac.compare_digest(morsel.value.encode(), SESSION_TOKEN.encode())
        return False

    def _set_session_cookie(self):
        self.send_header("Set-Cookie", _session_cookie_value())

    def _clear_session_cookie(self):
        self.send_header("Set-Cookie", _logout_cookie_value())

    def _unauthorized(self, path):
        if path.startswith("/api/"):
            return self._send(401, {"error": "unauthorized"})
        self.send_response(302)
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------- plumbing ----------

    def _send(self, code, body, content_type="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(",", ":"))
        data = body.encode("utf-8") if isinstance(body, str) else body
        # Compression gzip des corps JSON non triviaux : les séries (5000
        # échantillons, ~2,4 Mo en clair) et l'historique (lignes de ~37
        # champs) deviennent ~30-50 Ko sur le fil, sans changer le format.
        # Seuls les clients qui l'annoncent (Accept-Encoding: gzip) en
        # bénéficient ; HEAD garde le Content-Length de la version servie.
        if (content_type.startswith("application/json") and len(data) >= 512
                and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()):
            data = gzip.compress(data)
            headers = list(headers or ()) + [
                ("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding")]
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or ()):
            self.send_header(name, value)
        self.end_headers()
        self._write_body(data)

    def _body(self):
        """Lit et parse le corps JSON (dict). Lève _BadBody sinon.

        Content-Length est validé : non entier -> 400 (avant : ValueError non
        rattrapée -> reset de connexion + traceback), < 0 ou > MAX_BODY_BYTES
        -> 400 (avant : `read(-5)` lisait jusqu'à EOF et bloquait le thread,
        sur la route non authentifiée /api/login).
        """
        raw = self.headers.get("Content-Length")
        try:
            length = int(raw or 0)
        except (TypeError, ValueError):
            raise _BadBody()
        if length < 0 or length > MAX_BODY_BYTES:
            raise _BadBody()
        if not length:
            return {}
        data = self.rfile.read(length)
        if len(data) < length:
            raise _BadBody()
        try:
            payload = json.loads(data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise _BadBody()
        return payload if isinstance(payload, dict) else {}

    # ---------- routes ----------

    def _internal_error(self):
        """Garde d'erreur globale : 500 JSON, trace dans le log, rien exposé.

        Sans ce filet, une exception (ex. SQLite indisponible) dans une route
        /api/* fermait la connexion sans réponse + traceback client-side.
        `str(exc)` n'est jamais renvoyé au client ; la trace va sur stderr
        (log serveur, 0600).
        """
        traceback.print_exc()
        try:
            return self._send(500, {"error": "internal"})
        except Exception:
            return None

    def do_GET(self):
        # Tout paramètre de query string invalide sort en 400 JSON
        # (avant : ValueError non rattrapée -> connexion fermée + traceback).
        try:
            return self._get()
        except _BadParam as exc:
            return self._send(400, {"error": "bad " + exc.name})
        except Exception:
            return self._internal_error()

    def do_HEAD(self):
        # Même routage et mêmes contrôles d'auth que GET ; _write_body()
        # n'écrit rien car self.command == "HEAD" (avant : 501).
        return self.do_GET()

    def _get(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/login":
            return self._send(200, _login_page(), "text/html")

        # ?key=<key> : pose le cookie de session puis redirige vers /.
        # Une navigation navigateur ne doit jamais recevoir de JSON brut :
        # clé invalide ou IP verrouillée -> page login HTML avec message.
        if path == "/" and "key" in qs:
            ip = self.client_address[0]
            if _login_locked(ip):
                return self._send(429, _login_page(
                    "Trop de tentatives, réessayez dans 30 s."), "text/html")
            if _key_matches((qs.get("key") or [None])[0]):
                _clear_login_failures(ip)
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self._set_session_cookie()
                self.end_headers()
                return
            _record_login_failure(ip)
            if _login_locked(ip):
                return self._send(429, _login_page(
                    "Trop de tentatives, réessayez dans 30 s."), "text/html")
            return self._send(401, _login_page("Clé invalide."), "text/html")

        if not self._is_authed():
            return self._unauthorized(path)

        if path == "/":
            return self._send_file(STATIC_DIR / "index.html", "text/html")

        if path == "/api/summary":
            model = (qs.get("model") or [None])[0] or None
            # Filtre période de l'Aperçu (carte 4) : bornes epoch sur ts_end.
            since = _float_arg(qs, "since")
            until = _float_arg(qs, "until")
            data = store.global_summary(model=model, since=since, until=until)
            if model:
                data["model"] = model
            # État live du moteur Splash (/status) : débit, actifs, thermal, KV hit,
            # mémoire, uptime, état du collecteur. Champ additif : l'existant reste.
            try:
                data["splash"] = collector_splash.live_summary()
            except Exception as exc:  # ne jamais casser /api/summary
                data["splash"] = {"up": False, "error": str(exc)}
            # Historique par requête (carte 3) : répartition par source/dialecte/endpoint
            # + état du proxy-enregistreur (champs additifs, l'existant reste intact).
            try:
                data["sources"] = store.source_summary()
            except Exception as exc:
                data["sources"] = {"error": str(exc)}
            try:
                data["proxy"] = proxy_recorder.state()
            except Exception as exc:
                data["proxy"] = {"listening": False, "error": str(exc)}
            return self._send(200, data)
        if path == "/api/settings":
            return self._send(200, {"rotate_on_start": _load_config()["rotate_on_start"]})
        if path == "/api/models":
            return self._send(200, store.get_models())
        if path == "/api/splash":
            # Dernier /status normalisé + état du collecteur (debug / UI live).
            try:
                return self._send(200, collector_splash.live_summary())
            except Exception as exc:
                return self._send(200, {"up": False, "error": str(exc)})
        if path == "/api/proxy":
            # État du proxy-enregistreur (127.0.0.1:8071 → 127.0.0.1:8070) + sources.
            data = dict(proxy_recorder.state())
            data["sources"] = store.source_summary()
            return self._send(200, data)
        if path == "/api/requests":
            model = (qs.get("model") or [None])[0]
            limit = _int_arg(qs, "limit", 100, minimum=1, maximum=MAX_PAGE_LIMIT)
            offset = _int_arg(qs, "offset", 0, minimum=0)
            since = _float_arg(qs, "since")
            until = _float_arg(qs, "until")
            q = (qs.get("q") or [None])[0]
            source = (qs.get("source") or [None])[0]
            endpoint = (qs.get("endpoint") or [None])[0]
            dialect = (qs.get("dialect") or [None])[0]
            rows, total = store.list_requests(
                model=model, limit=limit, offset=offset, since=since, until=until, q=q,
                source=source, endpoint=endpoint, dialect=dialect)
            return self._send(200, {"total": total, "count": len(rows), "limit": limit,
                                    "offset": offset, "rows": rows})
        if path.startswith("/api/requests/"):
            # Détail complet (prompt/response entiers) — la liste tronque à
            # 2048 caractères (store.REQUEST_TEXT_PREVIEW_CHARS).
            raw_id = path[len("/api/requests/"):]
            if not (raw_id.isascii() and raw_id.isdigit()):
                raise _BadParam("id")
            detail = store.get_request(int(raw_id))
            if detail is None:
                return self._send(404, {"error": "not found"})
            return self._send(200, detail)
        if path == "/api/series":
            model = (qs.get("model") or [None])[0]
            limit = _int_arg(qs, "limit", 50, minimum=1, maximum=MAX_PAGE_LIMIT)
            return self._send(200, store.recent_series(model=model, limit=limit))
        if path in ("/api/series/metrics", "/api/metrics/series"):
            # Séries temporelles /status (collector_splash.py → metrics_samples).
            # `limit` borne le nombre d'échantillons les plus récents, renvoyés en
            # ordre chronologique croissant. since/until = epoch seconds.
            limit = _int_arg(qs, "limit", 300, minimum=1, maximum=MAX_METRICS_LIMIT)
            since = _float_arg(qs, "since")
            until = _float_arg(qs, "until")
            rows = store.metrics_series(since=since, until=until, limit=limit)
            span = store.metrics_span()
            state = collector_splash.state()
            return self._send(200, {
                "collector": state,
                "count": len(rows),
                "first_ts": span.get("first_ts"),
                "last_ts": span.get("last_ts"),
                "total_samples": state.get("db_samples"),
                "rows": rows,
            })
        if path == "/api/compare":
            # Sans `by` : ancien comportement (agrégats par modèle, lmdashboard).
            # Avec `by` (carte 4) : comparaison par dimension — Splash ne sert qu'un
            # modèle, donc l'UI compare par taille de prompt / protocole / période / etc.
            by = (qs.get("by") or [None])[0]
            if by:
                if by not in store.COMPARE_DIMS:
                    raise _BadParam("by")
                return self._send(200, {"by": by, "groups": store.compare_groups(by)})
            return self._send(200, store.per_model_summary())
        if path == "/api/system":
            return self._send(200, system.snapshot())
        if path == "/api/models/loaded":
            return self._send(200, system.models_loaded())
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            return self._post()
        except _BadBody:
            return self._send(400, {"error": "bad body"})
        except _BadParam as exc:
            return self._send(400, {"error": "bad " + exc.name})
        except Exception:
            return self._internal_error()

    def _post(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/login":
            ip = self.client_address[0]
            if _login_locked(ip):
                return self._send(429, {"error": "too many attempts"})
            if _key_matches(self._body().get("key")):
                _clear_login_failures(ip)
                return self._send(200, {"ok": True},
                                  headers=[("Set-Cookie", _session_cookie_value())])
            _record_login_failure(ip)
            if _login_locked(ip):
                return self._send(429, {"error": "too many attempts"})
            return self._send(401, {"error": "unauthorized"})

        if not self._is_authed():
            return self._send(401, {"error": "unauthorized"})

        if path == "/api/settings":
            payload = self._body()
            if not isinstance(payload.get("rotate_on_start"), bool):
                return self._send(400, {"error": "bad rotate_on_start"})
            _write_config_file(payload["rotate_on_start"])
            return self._send(200, {"ok": True,
                                    "rotate_on_start": payload["rotate_on_start"]})
        if path == "/api/logout":
            return self._send(200, {"ok": True},
                              headers=[("Set-Cookie", _logout_cookie_value())])
        self._send(404, {"error": "not found"})

    def _send_file(self, path, content_type):
        try:
            data = Path(path).read_bytes()
        except OSError:
            return self._send(404, {"error": "not found"})
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self._write_body(data)


def main():
    _secure_log_file()   # 0600 avant toute écriture (clé jamais loguée)
    store.init()
    # Suit ~/Library/Logs/Splash/server.log en continu (rattrapage depuis l'offset
    # persisté : au premier lancement, tout l'historique du log est importé).
    coll = collector.Collector()
    coll.start()
    # Échantillonne /status (Splash, 127.0.0.1:8070) → metrics_samples (séries).
    splash_coll = collector_splash.SplashCollector()
    splash_coll.start()
    _write_key_file()
    # Proxy-enregistreur local (carte 3) : 127.0.0.1:8071 → 127.0.0.1:8070.
    # Optionnel pour les clients (sans lui l'historique vient du seul server.log) ;
    # désactivable avec SPLASHDASH_PROXY=0.
    proxy_on = os.environ.get("SPLASHDASH_PROXY", "1").strip().lower() not in ("0", "off", "false", "no")
    proxy_server = proxy_recorder.start_proxy() if proxy_on else None
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True  # comme ProxyServer : les threads handler ne doivent pas retarder l'arret
    def _on_signal(signum, frame):
        coll.stop()  # arrête le thread de collecte (pas d'orphelin)
        splash_coll.stop()
        proxy_recorder.stop_proxy()
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, _on_signal)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"Splash Dashboard → http://{HOST}:{PORT}")
    if proxy_server is not None:
        st = proxy_recorder.state()
        print(f"Proxy-enregistreur → http://{st.get('port')} → {st.get('upstream')}")
    elif proxy_on:
        print("Proxy-enregistreur: port 8071 indisponible (voir /api/proxy)")
    # La clé n'est jamais imprimée en clair : le log est un fichier que
    # d'autres processus locaux pourraient lire. Elle vit dans KEY_FILE (0600).
    print(f"API key: see {KEY_FILE} (mode 600, not printed in the log)")
    print(f"Login: http://{PUBLIC_IP}:{PORT}/?key=$(cat {KEY_FILE})")
    print("Press Ctrl+C to stop.")
    try:
        thread.join()
    except KeyboardInterrupt:
        print("\nStopping.")
        coll.stop()
        splash_coll.stop()
        server.shutdown()


if __name__ == "__main__":
    main()
