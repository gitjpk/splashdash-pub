# Splashdash

🇬🇧 [English version](README.md)

Dashboard web pour monitorer les performances du moteur d'inférence **Splash**
(`incoai/splash`) : débit, TTFT, historique des requêtes, comparatif par dimension
(taille de prompt, protocole, période…), état système (RAM, GPU) et état live du moteur.

Même architecture que `lmdashboard` (dashboard LM Studio), adaptée à Splash :

- **Splash** expose son runtime sur `127.0.0.1:8070` (loopback uniquement, auth par
  clé API `Bearer` — `/status`, `/metrics`, `/v1/models`, `/health`, `/ready`).
- **splashdash** (ce dépôt) sert l'UI + l'API JSON sur le port **8090** (bind
  `0.0.0.0`, donc accessible sur le LAN) et agrège :
  - l'historique par requête reconstruit depuis `~/Library/Logs/Splash/server.log`
    (collecteur qui suit le fichier en continu par byte offset) ;
  - l'état système local (`vm_stat`, `sysctl`, `ioreg` pour le GPU) ;
  - les modèles servis (`GET /v1/models` + `GET /ready` sur Splash).

Splash expose son runtime sur `127.0.0.1:8070` (voir le tableau API ci-dessous pour
les endpoints utilisés) ; le format des logs et ses limites sont décrits dans
**Sources de données**.

## Captures

Captures d'écran du dashboard en conditions réelles (interface en français ; la langue se
change dans **⚙ Paramètres**). Aucune clé ni donnée personnelle n'y figure.

**Aperçu** — KPI historiques, état live du moteur Splash, décomposition TTFT, cache KV,
mémoire modèle, GPU et RAM système.

![Aperçu du dashboard](docs/screenshots/fr/01-apercu.png)

**Historique** — tableau paginé des requêtes, filtres période/protocole et recherche.

![Historique des requêtes](docs/screenshots/fr/02-historique.png)

**Graphiques** — 6 séries temporelles synchronisées (zoom, presets 1 h / 24 h / 7 j / 30 j / Tout).

![Graphiques](docs/screenshots/fr/03-graphiques.png)

**Comparatif** — comparaison par dimension (ici par taille de prompt).

![Comparatif](docs/screenshots/fr/04-comparatif.png)

**Paramètres** — langue de l'interface et rotation optionnelle de la clé au démarrage.

![Menu Paramètres](docs/screenshots/fr/05-settings.png)

## Fonctionnalités (4 vues)

- **Aperçu** : 5 KPI historiques (requêtes, débit actuel, TTFT moyen, durée moyenne,
  débit moyen) filtrables par **période** (Tout / 1 h / 24 h / 7 j / 30 j) + blocs
  live Splash (requêtes actives et phases, état moteur : phase / `transport.restarts`
  / part GPU / thermique, décomposition TTFT `ttft_parts_ms` p50 & p95 en barre
  empilée, decode gaps p50/p95/p99 + ITL, KV hit rate requêtes & tokens, mémoire
  modèle actual/peak/limit, GPU % et RAM système) — auto-refresh toutes les 10 s.
- **Historique** : tableau paginé des requêtes, filtrable par **période** et par
  **protocole** (dialecte), recherche plein texte (debounce), détail dépliable
  (méta : source, dialecte, tokens en cache, effort, réutilisation, HTTP, streamé,
  thinking, outils, user-agent ; décomposition TTFT ; prompt et réponse) — colonnes
  Splash : endpoint, tokens in/out, TTFT, durée, tok/s, stop_reason. La liste
  tronque prompt/réponse à 2048 caractères ; le détail complet vient de
  `GET /api/requests/<id>`.
- **Graphiques** : 6 séries temporelles issues de `metrics_samples` (/status poll
  1,5 s) — débit (décodage cumulé + intervalle), requêtes actives (total / prefill /
  décode), mémoire (actuelle / pic / KV alloué), KV hit rate (requêtes / tokens,
  échelle 0–100 %), decode gaps (p50 / p95 / p99), TTFT (p50 / p95 / own prefill
  p50) — **multi-séries**, légende cliquable par graphique, **zoomable** (molette,
  glisser-sélectionner, double-clic pour réinitialiser, presets 1 h / 24 h / 7 j /
  30 j / Tout, zoom synchronisé, tooltip) et **plein écran** par graphique.
- **Comparatif** : **comparaison par dimension** (Splash ne sert qu'un seul modèle,
  la comparaison par modèle de lmdashboard n'a pas de sens) — taille de prompt
  (< 1k, 1k–16k, 16k–64k, ≥ 64k), protocole/dialecte (Anthropic Messages vs OpenAI
  Chat), période (jour), endpoint, stop_reason ou source d'enregistrement ; colonnes
  : requêtes, t/s moyen/min/max, TTFT moyen, durée moy/max, prompt et sortie
  moyens, tokens totaux.
- **Langues** : français, anglais, espagnol, italien, allemand (menu ⚙ Paramètres ;
  choix mémorisé en `localStorage`).

### Choix du Comparatif

Splash expose **un seul modèle** (`meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K`) :
la vue Comparatif de lmdashboard (par modèle) n'avait donc qu'une ligne. Elle compare
désormais les requêtes **par dimension** via `GET /api/compare?by=<dim>` (agrégation
SQL côté serveur, `dim` validé contre une liste blanche) :

| `by` | Ce que ça répond |
| --- | --- |
| `prompt_size` (défaut) | coût d'un gros prompt : TTFT et débit selon la taille d'entrée |
| `dialect` | protocole Anthropic Messages vs OpenAI Chat (débit, TTFT, durée) |
| `period` | évolution par jour |
| `endpoint` | répartition par route (`/v1/messages`, `/v1/chat/completions`, erreurs `POST …`) |
| `stop_reason` | `done` / `end_turn` / `length` / `max_tokens` / `error` |
| `source` | lignes du log Splash (`splash_log`) vs vues par le proxy (`proxy`, `proxy+log`) |

Le comportement historique (`GET /api/compare` sans `by` → agrégats par modèle) est conservé.

## Installation

Aucune dépendance externe — Python 3.9+ (stdlib uniquement), SQLite, UI HTML/CSS/JS
inline sans build. Installer sur le Mac qui exécute Splash.

```bash
cd ~/Projects/splashdash
./start.sh          # au premier plan
./restart.sh        # redémarrage propre en arrière-plan + health-check
```

### Service launchd (recommandé)

```bash
mkdir -p ~/Library/LaunchAgents
agent="$HOME/Library/LaunchAgents/local.splashdash.plist"
cp local.splashdash.plist "$agent"
plutil -replace ProgramArguments.2 -string "$PWD/server.py" "$agent"
plutil -replace WorkingDirectory -string "$PWD" "$agent"
launchctl bootstrap "gui/$(id -u)" "$agent"
# redémarrer / arrêter
launchctl kickstart -k gui/$(id -u)/local.splashdash
launchctl bootout gui/$(id -u)/local.splashdash
```

Le LaunchAgent `local.splashdash` démarre au login (`RunAtLoad`) et relance le
serveur en cas de crash (`KeepAlive`, `ThrottleInterval` 10 s). Il lance
`/usr/bin/python3 -u` avec le chemin absolu de `server.py` et le dossier du dépôt
comme répertoire de travail. Journal : `/tmp/splashdash.log`
(`Umask 077`).

`./restart.sh` détecte le LaunchAgent et passe par `launchctl kickstart -k` ; sinon
il gère l'instance nohup (PID dans `/tmp/splashdash.pid`, log dans `/tmp/splashdash.log`).
Dans les deux cas, il lance d'abord `./check.sh`, puis attend que `/api/summary`
réponde 200 (authentifié avec la clé de `~/.splashdash/key`).

> Depuis la racine du dépôt, les commandes `plutil` adaptent les deux chemins de la copie installée.

## Accès

Ouvre `http://localhost:8090` (sur le LAN : `http://<hôte>:8090`). Le bind est
`0.0.0.0` pour le LAN ; ne pas exposer ce port sur Internet (la clé reste sur le
réseau local).

```bash
cat ~/.splashdash/key                                        # clé du dashboard (persistante par défaut)
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8090/api/summary            # 401 sans clé
curl -s -H "Authorization: Bearer $(cat ~/.splashdash/key)" http://127.0.0.1:8090/api/summary  # 200
```

Utilise le formulaire de connexion : une clé dans l’URL peut rester dans l’historique.

## Authentification (clé persistante, rotation opt-in)

Le dashboard est protégé par une clé **persistante par défaut**
(`secrets.token_urlsafe(24)`) : elle est conservée dans `~/.splashdash/key` et
réutilisée à chaque lancement, donc les sessions (cookie de session) survivent à un
redémarrage. La rotation au démarrage est une **option** : `rotate_on_start: true`
dans `~/.splashdash/config.json` (0600, dossier 0700), réglable aussi depuis le
menu **Paramètres** de l'UI (toggle « Rotation de la clé au démarrage », persisté via
`GET`/`POST /api/settings`). Avec la rotation activée, chaque redémarrage régénère
la clé et invalide toutes les sessions. Pour tourner la clé sans activer l'option :
supprimer `~/.splashdash/key` puis redémarrer.

- Clé écrite en `~/.splashdash/key` (chmod 600, réécrite atomiquement à chaque
  lancement pour refléter la clé courante, **jamais supprimée à l'arrêt**) :
  `cat ~/.splashdash/key`. **La clé n'est jamais imprimée dans le log** :
  `/tmp/splashdash.log` indique le chemin de la clé, sans sa valeur.
- Le log `/tmp/splashdash.log` est en mode **0600** : `Umask 077` dans le plist,
  `umask 077` dans `restart.sh`, plus un `chmod 0600` à chaque démarrage par `server.py`.
- Navigateur : `GET /?key=…` pose un cookie de session (HMAC-SHA256 de la clé,
  `HttpOnly`, `SameSite=Lax`) valable tant que la clé ne change pas (rotation) ; sinon
  `GET /login` ou l'overlay de login (401) et `POST /api/login {key}`. Bouton
  « Se déconnecter » → `POST /api/logout`. Clé invalide dans le lien magique → page
  de login HTML « Clé invalide. » (`401`) ; IP verrouillée → même page (`429`).
- Clients API : `Authorization: Bearer <clé>` (ex. curl, agents).
- Anti-bruteforce (mémoire, par IP, sous verrou) : **5 échecs** en 60 s → 429 pendant
  30 s (le 5e échec verrouille ; les 1er à 4e renvoient 401) ; les entrées expirées
  sont purgées.
- Corps de requête (`POST /api/login`) borné à 64 Ko : `Content-Length` non entier,
  négatif ou trop grand → `400 {"error": "bad body"}`.
- En-têtes de sécurité sur **toutes** les réponses (HTML, JSON, statiques, `302`,
  `401`, `204`, `404`) via un unique `end_headers()` dans `server.py` :
  `Content-Security-Policy` (`default-src 'none'`, inline autorisé pour le script/style
  du front et de `/login`, aucun tiers), `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`.

### Clé API Splash (différente de la clé du dashboard)

Le dashboard a besoin de la clé API de Splash pour interroger `127.0.0.1:8070`
(`/v1/models`, `/ready`, `/status`) :

- lue dans `~/.splashdash/splash.key` (chmod 600, **hors dépôt**) ;
- absente ou refusée → `/api/models/loaded` renvoie une liste vide, jamais d'erreur ;
- si la clé est régénérée dans l'app Splash (« Set an API key »), mettre le fichier
  à jour.

## Vérification avant redémarrage

`./check.sh` (appelé automatiquement par `restart.sh`) :

1. `python3 -m py_compile` sur `server.py`, `collector.py`, `collector_splash.py`,
   `proxy_recorder.py`, `store.py`, `system.py`
2. les 7 suites de tests unitaires : `tests/test_proxy_parse.py`,
   `tests/test_proxy_bounds.py`, `tests/test_store.py`, `tests/test_collector.py`,
   `tests/test_login_lock.py`, `tests/test_robustness.py`, `tests/test_api_key.py`
3. syntaxe du `<script>` inline de `static/index.html`, vérifiée via JavaScriptCore
   (`osascript -l JavaScript`, `new Function()` — parse sans exécuter, pas besoin de Node)

## Données et chemins

| Quoi | Chemin |
| --- | --- |
| Base SQLite (historique) | `~/.splashdash/history.db` (WAL) |
| Clé du dashboard | `~/.splashdash/key` (0600, persistante par défaut) |
| Config dashboard | `~/.splashdash/config.json` (0600, `rotate_on_start`) |
| Clé API Splash | `~/.splashdash/splash.key` (0600) |
| Log source (Splash) | `~/Library/Logs/Splash/server.log` (append pur, suivi par byte offset) |
| Log du dashboard | `/tmp/splashdash.log` (0600) |
| PID (mode nohup) | `/tmp/splashdash.pid` |
| LaunchAgent | `~/Library/LaunchAgents/local.splashdash.plist` |
| Port UI/API | `8090` (bind `0.0.0.0`) |
| Proxy-enregistreur | `127.0.0.1:8071` → `127.0.0.1:8070` |

## Architecture

```
splashdash/
├── server.py            # serveur HTTP + API JSON (stdlib), auth clé persistante + cookie
├── collector.py         # suit ~/Library/Logs/Splash/server.log (offset persistant) → SQLite
├── collector_splash.py  # poll GET /status toutes les 1,5 s → table metrics_samples (deltas)
├── proxy_recorder.py    # proxy-enregistreur 127.0.0.1:8071 → 127.0.0.1:8070 (SSE, 2 dialectes)
├── store.py             # persistance SQLite (~/.splashdash/history.db)
├── system.py            # stats système (RAM, GPU via ioreg) + modèles servis par Splash
├── static/
│   └── index.html       # interface web (CSS/JS embarqués, sans build)
├── tests/               # 7 suites unitaires (voir check.sh)
├── start.sh             # lanceur au premier plan
├── restart.sh           # redémarrage propre (launchd ou nohup) + health-check
├── check.sh             # pré-vol : py_compile + tests + syntaxe JS
├── local.splashdash.plist  # LaunchAgent (RunAtLoad, KeepAlive)
├── README.md            # documentation anglaise (par défaut)
├── README.fr.md         # documentation française
├── LICENSE              # licence MIT
└── docs/screenshots/    # captures d'écran de l'UI (README, en/ et fr/)
```

## Sources de données

- **Historique par requête** : `~/Library/Logs/Splash/server.log`, lignes
  `── Starting`, `Started`, `TTFT of request`, `Done`, `Cancelled`, `Error`, jointes
  sur `(génération, request id)` (les ids redémarrent à 1 à chaque `Starting`).
  Limites : pas de date dans le log (seulement `HH:MM:SS`, date ancrée par la ligne
  `── Starting`), pas de rotation (lecture par offset croissant), pas de prompt ni
  de réponse stockés (`prompt`/`response` restent vides), pas de dialecte client
  hors lignes `Error`.
- **Système** : `vm_stat`, `sysctl -n hw.memsize`, `ioreg -r -d 1 -w 0 -c IOAccelerator`
  (Device Utilization %), cache mémoire TTL 3 s.
- **Modèles** : `GET http://127.0.0.1:8070/v1/models` et `/ready` avec la clé
  `~/.splashdash/splash.key` (cache TTL 3 s).
- **Télémétrie moteur** : `collector_splash.py` interroge `GET http://127.0.0.1:8070/status`
  toutes les 1,5 s (timeout 2,5 s, backoff exponentiel plafonné à 30 s, en-têtes
  `Authorization: Bearer <clé>` + `x-api-key`, clé relue à chaque tick). Les compteurs
  « since engine start » sont stockés en **deltas** (`*_delta`) ; jauges instantanées
  (débit moteur, hit rates, octets mémoire, percentiles TTFT/gap) stockées telles quelles.
  Table `metrics_samples` (~57 600 lignes/jour, rétention 14 jours, purge toutes les 256
  insertions). Un redémarrage du moteur (`instance.started_at` change ou compteur qui
  recule) pose `engine_restart=1` et rebase la baseline. Un échec de `/status` écrit un
  échantillon `splash_up=0` avec `error` pour que les graphes montrent les trous.
  L'état du collecteur (statut, dernier ok, erreur, nb d'échantillons) est exposé dans
  `/api/summary` (clé `splash`) et `/api/splash`.
- **Historique riche par requête (proxy-enregistreur, optionnel)** :
  `proxy_recorder.py` écoute `127.0.0.1:8071` et relaie **transparentement** vers
  Splash `127.0.0.1:8070` (streaming SSE chunk par chunk, en-têtes recopiés, les deux
  dialectes : **Anthropic Messages** `POST /v1/messages` et **OpenAI** Chat
  `/v1/chat/completions`, `/v1/completions`, `/v1/responses`, ainsi que `GET /v1/models`,
  `/status`, `/metrics`). Pour chaque requête d'inférence il enregistre dans `requests` :
  `ts_start`/`ts_end`, `endpoint`, `dialect`, `model`, `prompt`/`response` (tronqués à
  200 Ko), `prompt_tokens`/`cached_tokens`/`completion_tokens`/`total_tokens` (usage du
  protocole : Anthropic `usage.input_tokens` + `cache_read_input_tokens`/`output_tokens`,
  OpenAI `usage.prompt_tokens`/`completion_tokens`, avec repli sur `timings` quand
  `stream_options.include_usage` manque), `ttft_sec` (temps au premier delta SSE, ou
  `timings.prompt_ms`), `total_time_sec`, `tokens_per_second`, `stop_reason`
  (`end_turn`, `length`, `stop`, `tool_use`…), `thinking`/`thinking_tokens`,
  `user_agent`, `http_status`, `streamed`. Les erreurs HTTP (401, 404 modèle inconnu)
  sont enregistrées aussi (`stop_reason='error'`, `error_code`).
  **Fusion** : une ligne du log Splash et une ligne du proxy décrivant le même appel
  (mêmes tokens, à ±5 s) sont fusionnées en une seule ligne `source='proxy+log'`
  (timings/effort/id du log, prompt/réponse/dialecte/stop_reason du proxy), dans un sens
  comme dans l'autre (log d'abord ou proxy d'abord) ; `source` vaut `splash_log`,
  `proxy` ou `proxy+log`. Dédup idempotente par `log_hash` / `proxy_hash`.
  Le proxy est **optionnel** : sans lui, l'historique continue d'être alimenté par le
  seul log (sans prompt/réponse ni dialecte). Désactivable avec `SPLASHDASH_PROXY=0`
  (ports configurables : `SPLASHDASH_PROXY_HOST`/`_PORT`, `SPLASHDASH_UPSTREAM_HOST`/
  `_PORT`, `SPLASHDASH_PROXY_MAX_CONCURRENT`).
  **Limites (bornes mémoire / threads)** : corps de requête entrant lu en entier puis
  relayé, max **32 Mo** (`MAX_REQUEST_BODY`, au-delà → `413` avant tout relais — pour
  `Content-Length` comme pour `Transfer-Encoding: chunked`) ; réponses non-stream
  mémorisées pour le parsing max **8 Mo** (`MAX_JSON_PARSE`, au-delà la réponse
  est relayée intégralement sans accumulation — l'enregistrement garde le statut mais pas
  l'usage) ; en-têtes upstream max **120 s**, puis timeout d'**inactivité par chunk de
  120 s** (pas de borne globale : une génération longue mais régulière n'est pas coupée) ;
  **16 connexions simultanées** max (`SPLASHDASH_PROXY_MAX_CONCURRENT`, 1–64, au-delà →
  `503`). Le streaming SSE n'est jamais accumulé en RAM.

### Pointer un client sur le proxy-enregistreur

Remplacez simplement la `base_url` du client par `http://127.0.0.1:8071` — la clé API
Splash (`~/.splashdash/splash.key`) transite inchangée, rien d'autre à changer.

```bash
# Anthropic Messages (curl)
curl -s http://127.0.0.1:8071/v1/messages \
  -H "x-api-key: $(cat ~/.splashdash/splash.key)" -H 'content-type: application/json' \
  -d '{"model":"<modèle>","max_tokens":64,"stream":true,
       "messages":[{"role":"user","content":"Bonjour"}]}'

# OpenAI Chat (curl) — stream_options.include_usage donne l'usage exact en SSE
curl -s http://127.0.0.1:8071/v1/chat/completions \
  -H "authorization: Bearer $(cat ~/.splashdash/splash.key)" -H 'content-type: application/json' \
  -d '{"model":"<modèle>","stream":true,"stream_options":{"include_usage":true},
       "messages":[{"role":"user","content":"Bonjour"}]}'
```

```python
# Anthropic SDK
client = anthropic.Anthropic(base_url="http://127.0.0.1:8071", api_key=KEY)
# OpenAI SDK
client = openai.OpenAI(base_url="http://127.0.0.1:8071/v1", api_key=KEY)
```

Direct sur `127.0.0.1:8070` reste possible : la requête apparaîtra alors via le log
(`source='splash_log'`, sans prompt/réponse ni dialecte).

## API (authentification requise : cookie de session ou `Authorization: Bearer <clé>`)

- `GET /api/summary?model=&since=&until=` — résumé global (ou restreint à un modèle ;
  la réponse contient alors `"model"`). `since`/`until` (secondes epoch, bornes sur
  `ts_end`) filtrent les KPI par période — c'est le filtre période de l'Aperçu. La
  réponse contient aussi `splash` (état live du moteur), `sources` (répartition par
  source/dialecte/endpoint/stop_reason) et `proxy` (état du proxy-enregistreur).
- `GET /api/models` — liste des modèles vus dans l'historique (nom + nombre de requêtes)
- `GET /api/requests?model=&source=&endpoint=&dialect=&limit=&offset=&since=&until=&q=` —
  historique paginé (`since`/`until` en secondes epoch, `q` = recherche littérale sur
  `prompt`/`response`/`error_code`, jokers `%`/`_` échappés ; `limit` ∈ [1, 500], défaut 100 ;
  `offset` ≥ 0 ; `source` ∈ `proxy` | `splash_log` | `proxy+log`) → `{total, count, limit, offset, rows}`
  (prompt/réponse tronqués à 2048 caractères dans la liste)
- `GET /api/requests/<id>` — détail complet d'une requête (prompt/réponse entiers) ;
  `id` non numérique → `400 {"error": "bad id"}`, absent → 404
- `GET /api/series?model=&limit=` — série temporelle pour les graphiques (`limit` ∈ [1, 500], défaut 50)
- `GET /api/splash` — état live du moteur seul (dernier `/status` normalisé + état du collecteur)
- `GET /api/proxy` — état du proxy-enregistreur (port, upstream, listening, nb de requêtes enregistrées, erreurs, dernier enregistrement, bornes/timeouts) + `sources`
- `GET /api/series/metrics?since=&until=&limit=` (alias `/api/metrics/series`) —
  échantillons `metrics_samples` les plus récents, en ordre chronologique croissant
  (`limit` ∈ [1, 5000], défaut 300 ; `since`/`until` en secondes epoch) →
  `{collector, count, first_ts, last_ts, total_samples, rows}`
- Paramètre de query string invalide (non numérique ou hors bornes) : `400 {"error": "bad <param>"}`
- `GET /api/compare?by=<dim>` — comparaison par dimension (`prompt_size` | `dialect` |
  `period` | `endpoint` | `stop_reason` | `source`) → `{by, groups: [{group, requests,
  avg_tps, min_tps, max_tps, avg_ttft, avg_duration, max_duration, avg_prompt,
  avg_completion, total_tokens}]}` ; sans `by` : ancien comportement (statistiques par
  modèle) ; `by` inconnu → `400 {"error": "bad by"}`
- `GET /api/system` — RAM, GPU et modèles servis (cache mémoire TTL 3 s)
- `GET /api/models/loaded` — modèles servis uniquement (même cache TTL 3 s)
- `POST /api/login` (`{"key": "…"}`) — pose le cookie de session ; `POST /api/logout` — le supprime
- `GET /api/settings` — `{"rotate_on_start": bool}` ; `POST /api/settings`
  (`{"rotate_on_start": bool}`, sinon `400`) — écrit `~/.splashdash/config.json`
  (prend effet au prochain redémarrage)
- Sans session : `401 {"error": "unauthorized"}` sur `/api/*`, redirection `302 /login` pour les pages
- `HEAD` est accepté sur toutes les routes (mêmes statuts et en-têtes que `GET`, sans corps)

## Notes

- Les colonnes `prompt` et `response` ne sont remplies que par le proxy-enregistreur
  (tronquées à 200 Ko) ; les lignes issues du seul log Splash les laissent vides.
- La déduplication par hash (`log_hash` pour le log, `proxy_hash` pour le proxy) rend
  l'ingestion idempotente (un redémarrage ne crée pas de doublons) ; la fusion
  log ⇄ proxy se fait sur tokens d'usage identiques à ±5 s de `ts_start`.
- Colonnes ajoutées par la carte 3 (migration `ALTER TABLE ADD COLUMN` automatique au
  démarrage sur une base existante) : `endpoint`, `user_agent`, `http_status`,
  `streamed`, `thinking_tokens`, `merged`, `log_hash`, `proxy_hash`.
- L'état du collecteur (offset, inode, génération, modèle courant, dernier
  timestamp, numéro de ligne) est persisté dans la table `meta` de la base.
- Si tu déplaces le dépôt, actualise les chemins du LaunchAgent et recharge-le.

## Licence

Distribué sous licence **[MIT](LICENSE)** : réutilisation, modification et redistribution
libres, y compris commerciales, à condition de conserver la mention de copyright et le
texte de la licence (voir `LICENSE`).
