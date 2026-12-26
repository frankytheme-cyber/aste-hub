# Aste Hub

Aggregatore di aste immobiliari giudiziarie italiane. Raccoglie annunci da tre portali ufficiali (PVP/Ministero della Giustizia, astegiudiziarie.it, astalegale.net), normalizza i dati e li espone tramite un'API FastAPI consumata da un frontend React.

## Requisiti

- Python 3.9+
- Node.js 22 LTS
- `pip` e `npm`

## Setup (prima volta)

```bash
# 1. Dipendenze Python
./setup.sh                 # crea .venv e installa le dipendenze del backend

# 2. Dipendenze frontend
npm install
```

### Variabili d'ambiente

Crea un file `.env` nella root del progetto:

```env
CODEX_BIN=codex
CODEX_MODEL=gpt-6.1-sol
CODEX_HOME=/percorso/privato/codex
```

Installa la CLI ufficiale Codex e autenticala con `codex login` sotto l’utente che esegue il backend. Il portale usa `codex exec` per analisi, immagini e chat. Sul server la configurazione è nel servizio Aste Hub.

L'entrypoint di produzione `api.produzione` richiede anche:

```env
ASTEHUB_URL=https://indirizzo-pubblico
ASTEHUB_SECRET=chiave-casuale-per-i-cookie
ASTEHUB_EMAIL=account-autorizzato@example.com
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
```

## Avvio

Apri **due terminali**:

```bash
# Terminale 1 — Backend API (http://localhost:8001)
./start.sh

# Terminale 2 — Frontend React (http://localhost:5173)
npm run dev
```

Il backend avvia uno scraping in background all’avvio se il catalogo è vuoto o più vecchio di 6 ore.

Se il frontend segnala che `/api` non restituisce JSON, esegui `./setup.sh` se non l'hai già fatto, poi avvia `./start.sh` in un terminale separato. Controlla che `http://localhost:8001/api/status` restituisca JSON. Se usi una porta diversa, passa lo stesso valore a entrambi i processi: `API_PORT=8002 ./start.sh` e `API_PORT=8002 npm run dev`.

## Struttura

```
aste-hub/
├── api/
│   └── main.py           # FastAPI: filtri, paginazione, proxy immagini, analisi perizie
├── scraper/
│   ├── base.py           # BaseAsteScraper + dataclass Immobile
│   ├── pvp.py            # Scraper pvp.giustizia.it
│   ├── astegiudiziarie.py# Scraper astegiudiziarie.it
│   ├── astalegale.py     # Scraper astalegale.net
│   └── main.py           # Orchestratore + CLI
├── analisi/
│   ├── documenti.py      # Recupero URL documenti (PDF) per lotto
│   ├── pdf_estrattore.py # Download e estrazione testo PDF
│   ├── analizzatore.py   # Analisi perizia con Codex CLI
│   └── cache.py          # Cache file-based analisi
├── data/
│   ├── aste.json         # Catalogo (aggiornato all’avvio se più vecchio di 6h)
│   └── analisi_cache.json# Cache analisi perizie
├── case-asta.jsx         # Frontend React (Vite)
├── setup.sh              # Setup iniziale
└── start.sh              # Avvio backend
```

## API

| Endpoint | Descrizione |
|---|---|
| `GET /api/immobili` | Lista immobili con filtri e paginazione |
| `GET /api/immobili/{id}` | Dettaglio singolo immobile |
| `POST /api/scrape` | Avvia scraping manuale (sempre l'intero catalogo) |
| `GET /api/stats` | Statistiche aggregate |
| `GET /api/status` | Stato scraping in corso |
| `GET /api/immobili/{id}/documenti` | URL documenti allegati (PDF) |
| `POST /api/immobili/{id}/analisi` | Analisi perizia con Codex |
| `GET /api/image-proxy?url=` | Proxy immagini portali esterni |
| `GET /docs` | Documentazione interattiva Swagger |

### Parametri filtro `/api/immobili`

| Parametro | Tipo | Esempio |
|---|---|---|
| `regione` | string | `Lombardia` |
| `tipo` | string | `Appartamento` |
| `prezzo_min` | float | `50000` |
| `prezzo_max` | float | `200000` |
| `offset` | int, da 0 | `0` |
| `limit` | int, da 0 a 500 | `20` |

## Scraping da CLI

```bash
python3 -m scraper.main                                          # catalogo completo → data/aste.json
python3 -m scraper.main --regione Lombardia --prezzo-max 200000  # parziale → data/aste_parziale.json
```
