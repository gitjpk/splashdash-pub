#!/bin/bash
# Splash Dashboard — vérification statique (à lancer avant un restart).
#  1) compile les modules Python
#  2) vérifie la syntaxe du <script> inline de static/index.html via JavaScriptCore
#     (osascript JXA : new Function() parse sans exécuter — pas besoin de Node)
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"

echo "→ python: py_compile"
"$PYTHON" -m py_compile server.py collector.py collector_splash.py proxy_recorder.py store.py system.py
echo "  ok"

echo "→ tests unitaires (parseur proxy 2 dialectes, store/fusion, collecteur log)"
"$PYTHON" tests/test_proxy_parse.py >/dev/null
"$PYTHON" tests/test_proxy_bounds.py >/dev/null
"$PYTHON" tests/test_store.py >/dev/null
"$PYTHON" tests/test_collector.py >/dev/null
"$PYTHON" tests/test_login_lock.py >/dev/null
"$PYTHON" tests/test_robustness.py >/dev/null
"$PYTHON" tests/test_api_key.py >/dev/null
echo "  ok"

echo "→ js inline: syntaxe"
TMP_JS="${TMPDIR:-/tmp}/splashdash_inline_check.js"
"$PYTHON" - "$TMP_JS" <<'PY'
import re, pathlib, sys
html = pathlib.Path("static/index.html").read_text()
scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
if not scripts:
    raise SystemExit("aucun <script> trouvé dans static/index.html")
pathlib.Path(sys.argv[1]).write_text("\n;\n".join(scripts))
PY

RES="$(osascript -l JavaScript -e "
ObjC.import('Foundation');
var s = $.NSString.stringWithContentsOfFileEncodingError('${TMP_JS}', 4, null).js;
try { new Function(s); 'OK' } catch (e) { 'ERR ' + e.message }
" 2>&1)"
rm -f "$TMP_JS"

if [ "$RES" != "OK" ]; then
  echo "  ✗ syntaxe JS invalide : $RES" >&2
  exit 1
fi
echo "  ok"
echo "✓ check OK"
