# Deployment su Railway

Guida per deployare l'applicazione Soqotra Rock Art Database su [Railway](https://railway.app).
Sostituisce il vecchio deploy su Render.

## Prerequisiti

1. Account Railway (https://railway.app)
2. Railway CLI installato (`brew install railway` oppure `npm i -g @railway/cli`)
3. Token di refresh Dropbox generato (vedi sezione **Dropbox OAuth2** sotto)
4. Repo GitHub collegato (opzionale ma consigliato per deploy automatico su push)

## File di configurazione

- `railway.json` — configurazione del servizio (build, start, healthcheck)
- `Procfile` — comando di start (`gunicorn -w 4 -b 0.0.0.0:$PORT app:app`)
- `runtime.txt` — versione Python (3.11.6)
- `requirements.txt` — dipendenze Python
- `.env.example` — template variabili d'ambiente

## Dropbox OAuth2 (refresh token)

Il vecchio access token Dropbox (4h di vita) è stato sostituito con il flow refresh-token (vita illimitata, l'SDK rinnova l'access token in automatico).

### 1. App Dropbox

Vai su https://www.dropbox.com/developers/apps e apri (o crea) l'app:

- **Permission type**: App folder o Full Dropbox (a seconda di dove tieni la cartella `/Soqotra/ROCKART DATABASE/`)
- **Permissions** (tab Permissions): abilita almeno
  - `files.content.read`
  - `files.content.write`
  - `files.metadata.read`
- Clicca **Submit** dopo aver cambiato i permessi

Annota da tab **Settings**:
- `App key`
- `App secret`

### 2. Generare il refresh token

In locale, dentro `database-rockart/web-app/`:

```bash
python get_dropbox_refresh_token.py
```

Lo script:
1. Chiede App key + App secret
2. Apre un URL di autorizzazione Dropbox
3. Tu autorizzi e copi il code
4. Stampa i tre valori da settare:
   - `DROPBOX_APP_KEY`
   - `DROPBOX_APP_SECRET`
   - `DROPBOX_REFRESH_TOKEN`

Salvali nel `.env` per lo sviluppo locale e nelle Variables di Railway per la produzione.

## Deploy su Railway

### 1. Login

```bash
railway login
```

### 2. Inizializza il progetto

Dalla root del repo (`database-rockart/web-app/`):

```bash
railway init
```

Scegli **Empty Project** o un nome, es. `soqotra-rockart`.

### 3. Aggiungi PostgreSQL

```bash
railway add --plugin postgresql
```

Railway crea il database e inietta automaticamente `DATABASE_URL` nelle env vars del servizio web. Il prefisso `postgres://` viene riscritto a `postgresql://` da `config.py`.

### 4. Set delle variabili d'ambiente

```bash
railway variables --set FLASK_ENV=production \
                  --set SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')" \
                  --set USE_DROPBOX=True \
                  --set DROPBOX_APP_KEY="..." \
                  --set DROPBOX_APP_SECRET="..." \
                  --set DROPBOX_REFRESH_TOKEN="..."
```

(Sostituisci i tre valori Dropbox con quelli generati allo step precedente.)

### 5. Deploy

```bash
railway up
```

Railway builda con Nixpacks (rileva Python da `requirements.txt`), installa le deps, e avvia il container con il comando in `railway.json`.

### 6. Esponi al pubblico

```bash
railway domain
```

Genera un dominio `*.up.railway.app` (es: `soqotra-rockart.up.railway.app`).

### 7. Inizializza schema database

Se la DB è vuota (deploy nuovo, no migrazione da Render), inizializza:

```bash
railway run flask initdb
```

Crea tabelle + utente admin (`admin` / `admin123` — cambialo subito).

Se invece migri i dati da Render, salta questo step e segui la sezione **Migrazione dati**.

## Migrazione dati da SQLite locale

Render girava con SQLite effimero — i dati veri stanno in `rockart.db` locale (667 record + 1560 immagini al 20/11/2025). Lo script `migrate_sqlite_to_postgres.py` copia tutto su Railway Postgres.

```bash
# Recupera la URL Postgres del progetto Railway (dopo `railway add postgresql`)
export TARGET_DATABASE_URL="$(railway variables --kv | grep '^DATABASE_URL=' | cut -d= -f2-)"

# Migrazione (legge rockart.db locale, scrive su Railway Postgres)
python migrate_sqlite_to_postgres.py
```

Lo script:
- Crea lo schema sul target via `db.create_all()`
- Si rifiuta di procedere se la DB target ha già record (safety guard)
- Copia `users`, `type_descriptions`, `rockart`, `images` nell'ordine corretto
- Resetta le sequence Postgres dopo l'insert (importante, altrimenti i `nextval()` collidono con gli id appena inseriti)

Le immagini sono già su Dropbox (USE_DROPBOX=true) — non servono migrazioni di file.

## Post-deployment

### Verifica

1. Apri l'URL Railway
2. Login con le credenziali (admin/admin123 se DB nuova, altrimenti quelle esistenti)
3. Apri un record con immagini → verifica che le immagini si carichino da Dropbox (l'URL avrà `dropboxusercontent.com`)
4. Controlla i log: `railway logs`

### Spegnere Render

Solo dopo aver verificato che Railway funziona correttamente:

1. Render dashboard → servizio `soqotra-rockart` → Settings → **Delete Service**
2. Render dashboard → database `soqotra-db` → Settings → **Delete Database** (se non lo usi più)

### Aggiornamenti futuri

```bash
git push origin main          # se collegato a GitHub: deploy automatico
# oppure
railway up                     # deploy manuale dalla CLI
```

## Troubleshooting

### `Dropbox API Error: ... oauth2 ...`
- Controlla che le tre env var Dropbox siano settate correttamente
- Verifica che l'app Dropbox abbia i permessi corretti (deve essere stata fatta **Submit** dopo averli cambiati)
- Rigenera il refresh token se l'app secret è stato ruotato

### `Database connection failed`
- Verifica che il plugin Postgres Railway sia attaccato al servizio (Railway dashboard → Variables)
- `DATABASE_URL` deve essere visibile tra le env vars del servizio web

### Healthcheck fallisce
- Il container risponde su `0.0.0.0:$PORT`? Controlla che `Procfile`/`railway.json` usino `$PORT`
- `/login` ritorna 200 senza autenticazione, quindi è un healthcheck valido

### Costi
- **Hobby plan** Railway: $5/mese di crediti gratis (sufficienti per piccoli progetti)
- Postgres + web service consumano insieme circa $0.01-0.03/h a riposo

---

**Ultimo aggiornamento**: 2026-04-27
**Versione**: 2.0.0 (Railway + Dropbox refresh-token)
