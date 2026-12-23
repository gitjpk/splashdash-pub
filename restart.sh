#!/bin/bash
# Splash Dashboard — redémarrage propre.
#
#  - lance d'abord check.sh (py_compile + syntaxe JS) : on ne redémarre pas une
#    page cassée sans le savoir
#  - si le LaunchAgent local.splashdash est chargé : launchctl kickstart -k
#    (c'est launchd qui garde le processus vivant)
#  - sinon : arrêt propre de l'instance (PID file + port), puis nohup
#  - attend que /api/summary réponde 200 (clé persistante relue dans ~/.splashdash/key)
#    avant de rendre la main (exit 1 sinon)
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8090}"
LABEL="local.splashdash"
PIDFILE="${SPLASHDASH_PIDFILE:-/tmp/splashdash.pid}"
LOG="${SPLASHDASH_LOG:-/tmp/splashdash.log}"
PYTHON="${PYTHON:-python3}"

health() {
  # Depuis l'auth par clé persistante, le health-check doit s'authentifier
  # avec la clé du fichier (écrit par le serveur à chaque lancement).
  local key_file="${HOME}/.splashdash/key" args=()
  if [ -r "$key_file" ]; then
    args=(-H "Authorization: Bearer $(cat "$key_file")")
  fi
  # Tableau vide + set -u : "${args[@]+"${args[@]}"}" est compatible bash 3.2.
  curl -fsS -m 2 ${args[@]+"${args[@]}"} "http://127.0.0.1:$PORT/api/summary" >/dev/null 2>&1
}
port_pids() { lsof -ti tcp:"$PORT" -sTCP:LISTEN 2>/dev/null || true; }

if [ -f ./check.sh ]; then
  bash ./check.sh
fi

if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  echo "→ redémarrage via launchd ($LABEL)"
  launchctl kickstart -k "gui/$(id -u)/$LABEL"
else
  echo "→ arrêt de l'instance courante"
  for pid in $(cat "$PIDFILE" 2>/dev/null || true) $(port_pids); do
    [ -n "$pid" ] || continue
    kill "$pid" 2>/dev/null || true
  done
  for _ in $(seq 1 25); do
    [ -z "$(port_pids)" ] && break
    sleep 0.2
  done
  for pid in $(port_pids); do kill -9 "$pid" 2>/dev/null || true; done
  rm -f "$PIDFILE"

  echo "→ démarrage (log: $LOG)"
  # Le log peut contenir des chemins/données du service : lisible par le
  # propriétaire seulement (même mode que sous launchd, cf. Umask du plist).
  umask 077
  nohup "$PYTHON" -u server.py >>"$LOG" 2>&1 &
  echo $! > "$PIDFILE"
fi

for _ in $(seq 1 75); do
  if health; then
    echo "✓ dashboard OK  http://$(hostname -s):$PORT  (pid: $(port_pids | tr '\n' ' '))"
    # Proxy-enregistreur (carte 3) : 127.0.0.1:8071 → 127.0.0.1:8070. Optionnel :
    # sans lui l'historique vient du seul server.log, donc simple avertissement.
    if [ -n "$(lsof -ti tcp:${PROXY_PORT:-8071} -sTCP:LISTEN 2>/dev/null || true)" ]; then
      echo "✓ proxy-enregistreur OK  http://127.0.0.1:${PROXY_PORT:-8071} → 127.0.0.1:8070"
    else
      echo "⚠ proxy-enregistreur absent sur 127.0.0.1:${PROXY_PORT:-8071} (historique log seul)"
    fi
    exit 0
  fi
  sleep 0.2
done

echo "✗ le dashboard ne répond pas sur le port $PORT — dernières lignes du log :" >&2
tail -20 "$LOG" >&2 || true
exit 1
