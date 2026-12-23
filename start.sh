#!/bin/bash
# Splash Dashboard — lanceur au premier plan (Ctrl+C pour arrêter).
# Pour un redémarrage propre (arrêt + relance + health-check), utilise ./restart.sh
set -euo pipefail
cd "$(dirname "$0")"
exec "${PYTHON:-python3}" server.py
