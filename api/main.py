"""
Backend FastAPI — serve dati aste immobiliari al frontend React.
Gestisce: ricerca/filtro, trigger scraping manuale, cache su disco, aggiornamento automatico.
"""

import asyncio
import json
import logging
import os
import re
import sys
import unicodedata
from collections import Counter
from functools import lru_cache
from contextlib import asynccontextmanager

from dotenv import load_dotenv
load_dotenv()
from datetime import datetime, timedelta, date
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, BackgroundTasks, Body, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

# Assicura che il package scraper sia nel path
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from scraper.main import scrape_all, save_to_disk, load_from_disk as _load_from_disk_raw, DATA_FILE, _is_immobile
from scraper.astegiudiziarie import PROVINCE_NOMI
from analisi import omi
from analisi.valutazione import valutazione_rapida

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s"
)
logger = logging.getLogger(__name__)

# ─── Stato globale ────────────────────────────────────────────────────────────

_scraping_in_progress = False
_last_scrape: Optional[datetime] = None
_scrape_progress = {"completati": 0, "totale": 3, "fonti_ok": [], "immobili_trovati": 0}
CACHE_TTL_HOURS = 6  # Aggiorna dati ogni 6 ore

OVERRIDES_FILE = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "data", "overrides.json"
)


def _load_overrides() -> dict:
    if not os.path.exists(OVERRIDES_FILE):
        return {}
    try:
        with open(OVERRIDES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_overrides(data: dict) -> None:
    os.makedirs(os.path.dirname(OVERRIDES_FILE), exist_ok=True)
    with open(OVERRIDES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _override_documenti(ov: dict) -> list:
    """URL dei documenti manuali di un override.

    Supporta il formato nuovo (`documenti_url`: lista) e quello legacy
    (`perizia_url`: stringa singola), così gli override già salvati restano validi.
    """
    docs = ov.get("documenti_url")
    if isinstance(docs, list):
        return [u for u in docs if u]
    legacy = ov.get("perizia_url")
    return [legacy] if legacy else []


def _documenti_manuali_meta(ov: dict) -> list:
    """Documenti manuali come dict {url, titolo, tipo}, pronti per UI e analisi."""
    urls = _override_documenti(ov)
    multi = len(urls) > 1
    return [
        {
            "url": u,
            "titolo": f"Documento manuale {i + 1}" if multi else "Perizia (link manuale)",
            "tipo": "perizia",
        }
        for i, u in enumerate(urls)
    ]


def _merge_overrides(item: dict, overrides: dict) -> dict:
    ov = overrides.get(item.get("id") or "", {})
    # La fonte principale può cambiare dopo la deduplica fra portali.
    pvp = item.get("id_pvp")
    vendita = (overrides.get(f"pvp:{pvp}", {}) if pvp else ov).get("vendita")
    if vendita and vendita.get("data_asta") == item.get("data_asta"):
        item = {**item, **vendita}
    if not ov:
        return item
    merged = {**item}
    if ov.get("indirizzo"):
        merged["indirizzo"] = ov["indirizzo"]
    docs = _override_documenti(ov)
    if docs:
        merged["documenti_url_custom"] = docs
        # Retro-compatibilità: il primo documento resta esposto come perizia singola.
        merged["perizia_url_custom"] = docs[0]
    return merged


def _apply_overrides(items: list) -> list:
    overrides = _load_overrides()
    if not overrides:
        return items
    return [_merge_overrides(i, overrides) for i in items]


# ─── Cache in-memory dei dati su disco ──────────────────────────────────────────
# Il salvataggio atomico sostituisce il file anche a parità di mtime.
@lru_cache(maxsize=1)
def _catalogo_cached(path: str, inode: int, mtime_ns: int) -> dict:
    return _load_from_disk_raw(path)


def load_from_disk(path: str = DATA_FILE) -> dict:
    try:
        stat = os.stat(path)
    except OSError:
        return _load_from_disk_raw(path)
    return _catalogo_cached(path, stat.st_ino, stat.st_mtime_ns)


# ─── Lifecycle ────────────────────────────────────────────────────────────────

# asyncio tiene solo un riferimento debole ai task: senza questo set un task
# lanciato con create_task puo' essere raccolto dal GC a meta' esecuzione.
_background_tasks: set = set()


def _lancia_in_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """All'avvio: lancia uno scraping se i dati sono assenti o vecchi."""


    data = load_from_disk()
    should_scrape = (
        not data["count"] or not data["updated_at"] or
        datetime.fromisoformat(data["updated_at"].removesuffix("Z")) <
        datetime.utcnow() - timedelta(hours=CACHE_TTL_HOURS)
    )
    if should_scrape:
        logger.info("Dati assenti o vecchi — lancio scraping iniziale in background")
        _lancia_in_background(_background_scrape())
    else:
        logger.info(f"Cache valida: {data['count']} immobili da {data['updated_at']}")
    # Indice OMI per la valutazione rapida della lista: finche' non e' pronto
    # la lista esce senza confronto OMI, ma non si blocca.
    _lancia_in_background(omi.prepara_indice())
    yield


# ─── App ──────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="Case all'Asta API",
    description="API per aste immobiliari giudiziarie italiane — fonti ufficiali",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # React dev server su qualsiasi porta
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Helper ───────────────────────────────────────────────────────────────────

async def _background_scrape():
    """Scraping completo di tutti i portali, salvato su disco.

    Sempre senza filtri: il risultato sostituisce l'intero aste.json, quindi uno
    scraping filtrato (es. solo Lombardia) cancellerebbe il resto del catalogo.
    I filtri si applicano in lettura, su /api/immobili.
    """
    global _scraping_in_progress, _last_scrape, _scrape_progress
    if _scraping_in_progress:
        logger.info("Scraping già in corso, skip")
        return

    _scraping_in_progress = True
    _scrape_progress = {"completati": 0, "totale": 3, "fonti_ok": [], "immobili_trovati": 0}
    logger.info("🔍 Avvio scraping completo...")

    def _avanzamento(fonte: str, n: int) -> None:
        _scrape_progress["completati"] += 1
        _scrape_progress["immobili_trovati"] += n
        _scrape_progress["fonti_ok"].append(f"{fonte} ({n})")

    try:
        # I lotti attuali fanno da rete di sicurezza: una fonte che fallisce non
        # svuota il catalogo (vedi scraper.main._integra_fonte_fallita).
        precedenti = load_from_disk().get("items") or []
        all_items = await scrape_all(precedenti=precedenti, on_progress=_avanzamento)
        if all_items:
            save_to_disk(all_items)
            _last_scrape = datetime.utcnow()
            _scrape_progress["immobili_trovati"] = len(all_items)
            logger.info(f"✅ Scraping completato: {len(all_items)} immobili")
        else:
            logger.warning("⚠️ Nessun dato restituito dagli scraper")
    except Exception as e:
        logger.error(f"❌ Errore scraping: {e}")
    finally:
        _scraping_in_progress = False


def _norm(s) -> str:
    """Lowercase + accent-folding per confronti e ricerca (perugia == Perùgia)."""
    if not s:
        return ""
    return unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower()


# La descrizione e' lunga (fino a qualche KB) e la ricerca la rilegge per ogni
# lotto a ogni richiesta: la forma normalizzata si calcola una volta sola.
_norm_descrizione = lru_cache(maxsize=60_000)(_norm)


def _senza_descrizione(item: dict) -> dict:
    """La lista non porta il testo completo del lotto: lo mostra solo il dettaglio."""
    if "descrizione" not in item:
        return item
    return {k: v for k, v in item.items() if k != "descrizione"}


def _split_csv(v) -> Optional[list]:
    """'Lombardia,Veneto' -> ['lombardia', 'veneto'] (normalizzati). None/'' -> None."""
    if not v:
        return None
    vals = [_norm(x.strip()) for x in v.split(",") if x.strip()]
    return vals or None


def _asta_attiva(item: dict) -> bool:
    """True se l'asta non si e' ancora svolta (data >= oggi). Le aste con data
    gia' passata sono concluse (aggiudicate o andate deserte) e di default non
    vengono mostrate. Gli immobili senza data nota non vengono nascosti."""
    da = item.get("data_asta")
    if not da:
        return True
    return da >= date.today().isoformat()


def _apply_filters(items: list, regione, tipo, prezzo_min, prezzo_max, data_fine, q,
                   provincia=None, comune=None, fonte=None, tribunale=None,
                   data_inizio=None, includi_passate: bool = False,
                   solo_piena_proprieta: bool = False, solo_liberi: bool = False,
                   solo_interessanti: bool = False, ids=None, escludi=None) -> list:
    """Filtra in memoria la lista di immobili.

    regione/tipo/fonte accettano piu' valori separati da virgola.
    Confronti case- e accent-insensitive. Nota: data_inizio esclude gli
    immobili senza data_asta (si chiedono aste "da" una certa data), mentre
    data_fine li mantiene (comportamento storico permissivo).
    """
    filtered = [i for i in items if _is_immobile(i)]

    # Elenco esplicito di lotti (i preferiti): gli id non sono normalizzati.
    if ids:
        voluti = {x.strip() for x in ids.split(",") if x.strip()}
        filtered = [i for i in filtered if i.get("id") in voluti]

    # Nasconde le aste gia' svolte (concluse/aggiudicate) salvo richiesta esplicita.
    if not includi_passate:
        filtered = [i for i in filtered if _asta_attiva(i)]

    regioni = _split_csv(regione)
    if regioni and "tutte le regioni" not in regioni:
        filtered = [i for i in filtered if _norm(i.get("regione")) in regioni]

    tipi = _split_csv(tipo)
    if tipi and "tutti" not in tipi:
        filtered = [i for i in filtered if _norm(i.get("tipo")) in tipi]

    fonti = _split_csv(fonte)
    if fonti:
        filtered = [i for i in filtered if _norm(i.get("fonte")) in fonti]

    if provincia:
        # I dati usano il nome completo, ma accettiamo anche la sigla: i link
        # condivisi prima della normalizzazione contengono "?provincia=FI".
        p = _norm(PROVINCE_NOMI.get(provincia.strip().upper(), provincia))
        filtered = [i for i in filtered if _norm(i.get("provincia")) == p]

    comuni = _split_csv(comune)
    if comuni:
        filtered = [i for i in filtered if _norm(i.get("comune")) in comuni]

    esclusioni = _split_csv(escludi)
    if esclusioni:
        # Confini di parola: "Acone" non deve escludere, ad esempio, "Bacone".
        varianti = {"santa brigida": ["s brigida", "s ta brigida"]}
        nomi = [nome for voce in esclusioni for nome in [voce, *varianti.get(voce, [])]]
        alternative = []
        for nome in nomi:
            parole = re.findall(r"\w+", nome)
            if parole:
                alternative.append(r"[\W_]*".join(map(re.escape, parole)))
        if alternative:
            luogo_escluso = re.compile(r"\b(?:" + "|".join(alternative) + r")\b")

            def escluso(item):
                return any(luogo_escluso.search(_norm((item.get(campo) or "").replace("’", "'")))
                           for campo in ("comune", "indirizzo", "titolo", "descrizione"))

            filtered = [i for i in filtered if not escluso(i)]

    if tribunale:
        t = _norm(tribunale)
        filtered = [i for i in filtered if _norm(i.get("tribunale")) == t]

    # Con un filtro di prezzo i lotti a prezzo non ancora fissato (0) non c'entrano:
    # prima passavano sempre il "prezzo massimo" e comparivano tra gli "under 50k".
    if prezzo_min is not None or prezzo_max is not None:
        filtered = [i for i in filtered if (i.get("prezzo") or 0) > 0]

    if prezzo_min is not None:
        filtered = [i for i in filtered if i["prezzo"] >= prezzo_min]

    if prezzo_max is not None:
        filtered = [i for i in filtered if i["prezzo"] <= prezzo_max]

    if data_inizio:
        filtered = [i for i in filtered if (i.get("data_asta") or "") >= data_inizio]

    if data_fine:
        filtered = [i for i in filtered if (i.get("data_asta") or "") <= data_fine]

    if solo_piena_proprieta:
        filtered = [i for i in filtered if not i.get("diritto")]

    if solo_liberi:
        filtered = [i for i in filtered
                    if (i.get("stato_occupazione") or "").lower().startswith("libero")]

    if solo_interessanti:
        filtered = [i for i in filtered if _giudizio(i) == "interessante"]

    if q:
        tokens = [_norm(t) for t in q.split() if t.strip()]
        if tokens:
            def _haystack(i):
                breve = _norm(" ".join(filter(None, [
                    i.get("titolo"), i.get("comune"), i.get("indirizzo"),
                    i.get("tipo"), i.get("provincia"), i.get("regione"),
                    i.get("tribunale"), i.get("id"), str(i.get("id_pvp") or ""),
                    i.get("url_tribunale"), *(i.get("id_alternativi") or []),
                ])))
                descrizione = i.get("descrizione")
                return f"{breve} {_norm_descrizione(descrizione)}" if descrizione else breve
            filtered = [i for i in filtered
                        if (h := _haystack(i)) and all(t in h for t in tokens)]

    return filtered


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    return {"message": "Case all'Asta API", "docs": "/docs"}


@app.get("/api/status")
async def status():
    """Stato del sistema: dati disponibili, ultimo aggiornamento."""
    data = load_from_disk()
    # Conta solo le aste attive (non ancora svolte), coerente con la lista mostrata.
    count_attive = sum(1 for i in data.get("items", []) if _is_immobile(i) and _asta_attiva(i))
    resp = {
        "count": count_attive,
        "updated_at": data["updated_at"],
        "scraping_in_progress": _scraping_in_progress,
        "cache_ttl_hours": CACHE_TTL_HOURS,
        "data_file": DATA_FILE,
    }
    if _scraping_in_progress:
        resp["progress"] = _scrape_progress
    return resp


_SORT_FIELDS = {"data_asta", "prezzo", "offerta_minima", "mq", "comune", "regione", "tipo",
                "sconto_omi", "data_pubblicazione"}


def _giudizio(item: dict) -> str:
    return valutazione_rapida(item, omi.quotazione_comunale,
                              quotazione_zona=omi.quotazione_zona)["giudizio"]


def _con_valutazione(item: dict) -> dict:
    """Copia dell'immobile con la valutazione rapida (non salvata su disco:
    dipende dalla data di oggi e dall'indice OMI caricato)."""
    return {**item, "valutazione": valutazione_rapida(item, omi.quotazione_comunale, quotazione_zona=omi.quotazione_zona)}


def _filtri_richiesta(
    regione: Optional[str] = Query(None, description="Regione/i, separate da virgola"),
    tipo: Optional[str] = Query(None, description="Tipo/i immobile, separati da virgola"),
    prezzo_min: Optional[float] = Query(None, ge=0),
    prezzo_max: Optional[float] = Query(None, ge=0),
    data_fine: Optional[str] = Query(None, description="YYYY-MM-DD, aste entro questa data"),
    q: Optional[str] = Query(None, description="Ricerca testuale (piu' parole = AND)"),
    provincia: Optional[str] = Query(None, description="Provincia (sigla o nome)"),
    comune: Optional[str] = Query(None, description="Comune/i separati da virgola (match esatto)"),
    fonte: Optional[str] = Query(None, description="Fonte/i, separate da virgola"),
    tribunale: Optional[str] = Query(None, description="Tribunale"),
    data_inizio: Optional[str] = Query(None, description="YYYY-MM-DD, aste da questa data"),
    includi_passate: bool = Query(False, description="Includi anche le aste gia' svolte"),
    solo_piena_proprieta: bool = Query(False, description="Escludi quote, nuda proprieta', usufrutto"),
    solo_liberi: bool = Query(False, description="Solo immobili dichiarati liberi"),
    solo_interessanti: bool = Query(False, description="Solo lotti con giudizio 'interessante' (sconto OMI >= 30%, nessun rischio)"),
    escludi: Optional[str] = Query(None, description="Località o indirizzi da escludere, separati da virgola"),
    ids: Optional[str] = Query(None, description="Solo questi lotti (id separati da virgola), es. i preferiti"),
) -> dict:
    """Filtri comuni a lista e mappa (dipendenza FastAPI): stessi parametri,
    stessi risultati, così la mappa mostra esattamente i lotti della lista."""
    return dict(
        regione=regione, tipo=tipo, prezzo_min=prezzo_min, prezzo_max=prezzo_max,
        data_fine=data_fine, q=q, provincia=provincia, comune=comune, fonte=fonte,
        tribunale=tribunale, data_inizio=data_inizio, includi_passate=includi_passate,
        solo_piena_proprieta=solo_piena_proprieta, solo_liberi=solo_liberi,
        solo_interessanti=solo_interessanti, ids=ids, escludi=escludi,
    )


def _filtra(filtri: dict) -> tuple:
    """(dati su disco, immobili filtrati con override applicati)."""
    data = load_from_disk()
    items = _apply_overrides(data.get("items", []))
    f = dict(filtri)
    filtered = _apply_filters(items, f.pop("regione"), f.pop("tipo"), f.pop("prezzo_min"),
                              f.pop("prezzo_max"), f.pop("data_fine"), f.pop("q"), **f)
    return data, filtered


@app.get("/api/immobili")
async def get_immobili(
    filtri: dict = Depends(_filtri_richiesta),
    sort: Optional[str] = Query("data_asta", description="Campo ordinamento (prefisso '-' = discendente)"),
    limit: int = Query(100, ge=0, le=500),
    offset: int = Query(0, ge=0),
):
    """
    Restituisce la lista di immobili all'asta con filtri opzionali.
    Ogni immobile include una ``valutazione`` rapida (prezzo €/m² vs OMI e segnali).
    I dati provengono dalla cache locale aggiornata periodicamente.
    """
    data, filtered = _filtra(filtri)

    # Ordina
    reverse = sort.startswith("-")
    sort_field = sort.lstrip("-")
    if sort_field not in _SORT_FIELDS:
        raise HTTPException(status_code=400, detail=f"Campo sort non valido: {sort_field}")

    _numeric_sort = sort_field in ("prezzo", "offerta_minima", "mq", "sconto_omi")

    if sort_field == "sconto_omi":
        # Calcolato al volo: richiede la valutazione di tutti i filtrati (lookup
        # in memoria, pochi ms anche per decine di migliaia di lotti).
        filtered = [_con_valutazione(x) for x in filtered]

        def _valore(x):
            return x["valutazione"]["sconto_omi"]
    elif sort_field == "prezzo":
        def _valore(x):
            return x.get("prezzo") or None  # 0 indica un prezzo non ancora fissato
    else:
        def _valore(x):
            return x.get(sort_field)

    def _sort_key(x):
        val = _valore(x)
        if _numeric_sort:
            return float(val) if isinstance(val, (int, float)) else 0
        return str(val).lower()

    # I None restano sempre in coda, con qualunque direzione di ordinamento.
    con_valore = [x for x in filtered if _valore(x) is not None]
    senza_valore = [x for x in filtered if _valore(x) is None]
    con_valore.sort(key=_sort_key, reverse=reverse)
    filtered = con_valore + senza_valore

    total = len(filtered)
    page = [_senza_descrizione(x if "valutazione" in x else _con_valutazione(x))
            for x in filtered[offset: offset + limit]]

    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "updated_at": data["updated_at"],
        "items": page,
    }


_GIUDIZIO_CODICE = {"interessante": 1, "da_valutare": 0, "rischioso": -1}


@app.get("/api/immobili/mappa")
async def get_mappa(filtri: dict = Depends(_filtri_richiesta)):
    """Tutti i lotti filtrati che hanno coordinate, in forma compatta per la mappa.

    Ogni punto e' [id, lat, lng, prezzo, giudizio] con giudizio 1 = interessante,
    0 = da valutare, -1 = rischioso. Senza paginazione: la mappa mostra l'insieme
    intero (18k punti ~ 1 MB). Il dettaglio si carica da /api/immobili/{id}.
    """
    data, filtered = _filtra(filtri)
    punti = []
    for i in filtered:
        lat, lng = i.get("lat"), i.get("lng")
        # Le geocodifiche dei portali contengono errori (0,0 o fuori dall'Italia).
        if lat is None or lng is None or not (35 <= lat <= 48 and 6 <= lng <= 19):
            continue
        giudizio = _giudizio(i)
        punti.append([i["id"], round(i["lat"], 5), round(i["lng"], 5),
                      i.get("prezzo") or 0, _GIUDIZIO_CODICE[giudizio]])
    return {
        "total": len(filtered),
        "con_coordinate": len(punti),
        "updated_at": data["updated_at"],
        "punti": punti,
    }


@app.get("/api/immobili/{item_id}")
async def get_immobile(item_id: str):
    """Dettaglio di un singolo immobile."""
    data = load_from_disk()
    # L'id arriva URL-encoded, es. pvp%3A1234
    from urllib.parse import unquote
    decoded_id = unquote(item_id)

    overrides = _load_overrides()
    for item in data.get("items", []):
        if item.get("id") == decoded_id:
            return _con_valutazione(_merge_overrides(item, overrides))

    raise HTTPException(status_code=404, detail="Immobile non trovato")


@app.patch("/api/immobili/{item_id}")
async def patch_immobile(
    item_id: str,
    payload: dict = Body(...),
):
    """
    Salva correzioni utente (indirizzo, documenti da analizzare) in overrides.json.
    Body: {"indirizzo": "...", "documenti_url": ["...", "..."]}.
    Accetta anche il formato legacy {"perizia_url": "..."} (URL singolo).
    Campi omessi non vengono toccati; valori vuoti rimuovono l'override.
    """
    from urllib.parse import unquote
    decoded_id = unquote(item_id)

    data = load_from_disk()
    immobile = next(
        (i for i in data.get("items", []) if i.get("id") == decoded_id), None
    )
    if not immobile:
        raise HTTPException(status_code=404, detail="Immobile non trovato")

    overrides = _load_overrides()
    current = overrides.get(decoded_id, {})

    if "indirizzo" in payload:
        val = (payload.get("indirizzo") or "").strip()
        if val:
            current["indirizzo"] = val
        else:
            current.pop("indirizzo", None)

    if "documenti_url" in payload or "perizia_url" in payload:
        urls = payload.get("documenti_url")
        if urls is None:
            # Formato legacy: URL singolo in perizia_url.
            val = (payload.get("perizia_url") or "").strip()
            urls = [val] if val else []
        if not isinstance(urls, list):
            raise HTTPException(status_code=400, detail="documenti_url deve essere una lista di URL")
        urls = [u.strip() for u in urls if isinstance(u, str) and u.strip()]
        for u in urls:
            if not (u.startswith("http://") or u.startswith("https://")):
                raise HTTPException(status_code=400, detail=f"URL non valido: {u}")
        if urls:
            current["documenti_url"] = urls
        else:
            current.pop("documenti_url", None)
        # Migra via dal campo legacy una volta salvato il formato nuovo.
        current.pop("perizia_url", None)

    if current:
        overrides[decoded_id] = current
    else:
        overrides.pop(decoded_id, None)

    _save_overrides(overrides)
    return _con_valutazione(_merge_overrides(immobile, overrides))


@app.post("/api/scrape")
async def trigger_scrape(background_tasks: BackgroundTasks):
    """
    Lancia uno scraping completo in background (sempre di tutto il catalogo:
    i filtri si applicano in lettura su /api/immobili).
    Risponde immediatamente; i risultati saranno disponibili entro pochi minuti.
    """
    if _scraping_in_progress:
        return JSONResponse(
            status_code=202,
            content={"message": "Scraping già in corso", "in_progress": True}
        )

    background_tasks.add_task(_background_scrape)

    return {
        "message": "Scraping avviato in background",
        "in_progress": True,
        "tip": "Controlla /api/status per sapere quando è pronto",
    }


# ─── Stato arricchimento OMI ─────────────────────────────────────────────────

_omi_enrichment: dict = {"in_progress": False, "aggiornati": 0, "saltati": 0, "totale": 0, "errori": 0}


async def _background_arricchisci_omi():
    global _omi_enrichment
    _omi_enrichment = {"in_progress": True, "aggiornati": 0, "saltati": 0, "totale": 0, "errori": 0}
    try:
        await _arricchisci_omi()
    finally:
        _omi_enrichment["in_progress"] = False


async def _arricchisci_omi():
    from analisi.cache import _load as _cache_load_raw, aggiorna_analisi
    from analisi.omi import fetch_quotazioni_omi

    cache = _cache_load_raw()
    immobili_by_id = {i["id"]: i for i in (load_from_disk().get("items") or []) if i.get("id")}
    da_aggiornare = {k: v for k, v in cache.items() if "quotazioni_omi" not in v}

    _omi_enrichment["totale"] = len(da_aggiornare)
    logger.info("[OMI] Arricchimento: %d analisi da aggiornare", len(da_aggiornare))

    for immobile_id, analisi in da_aggiornare.items():
        immobile = immobili_by_id.get(immobile_id, {})
        # Preferisce i dati dall'analisi stessa (più stabili), poi dall'aste.json
        comune = analisi.get("comune") or immobile.get("comune") or ""
        tipo   = analisi.get("tipo") or immobile.get("tipo") or "Appartamento"
        mq = (
            (analisi.get("caratteristiche") or {}).get("superficie_mq")
            or immobile.get("mq")
        )

        if not comune:
            _omi_enrichment["saltati"] += 1
            continue

        try:
            omi_data = await fetch_quotazioni_omi(comune, tipo, mq,
                                                  zona_omi=immobile.get("zona_omi"))
        except Exception as e:
            logger.error("[OMI] Errore per %s: %s", immobile_id, e)
            _omi_enrichment["errori"] += 1
            continue

        roi_omi = None
        # Calcoliamo il ROI-OMI puntuale SOLO con zona identificata: senza zona il
        # valore è una media sull'intero comune (range troppo ampio), e un singolo
        # numero risulterebbe fuorviante. Senza zona qui non viene esposto.
        if omi_data and omi_data.get("valore_medio") and omi_data.get("zona_identificata"):
            offerta = (analisi.get("risultati_finanziari") or {}).get("offerta_minima") or 0
            costi   = (analisi.get("valori_economici") or {}).get("costi_sanatoria") or 0
            condo   = (analisi.get("valori_economici") or {}).get("spese_condominiali_arretrate") or 0
            roi_omi = omi_data["valore_medio"] - offerta - costi - condo

        # Scrittura per singola analisi su cache riletta: salvare a fine ciclo la
        # copia letta all'inizio cancellerebbe le analisi fatte nel frattempo.
        if aggiorna_analisi(immobile_id, {"quotazioni_omi": omi_data, "roi_omi": roi_omi}):
            _omi_enrichment["aggiornati"] += 1

    logger.info("[OMI] Arricchimento completato: %d aggiornati, %d saltati, %d errori",
                _omi_enrichment["aggiornati"], _omi_enrichment["saltati"], _omi_enrichment["errori"])


# ─── Helper alert analisi ────────────────────────────────────────────────────

def _calcola_alert_canone_omi(risultato: dict, omi_data: dict) -> Optional[dict]:
    """
    Test di verita' OMI sul canone di locazione (Cass. Civ. 9877/2022).
    Un canone < 66% del canone di mercato puo' indicare locazione fittizia,
    dichiarabile inopponibile alla procedura esecutiva.

    Riferimento di mercato (in ordine di preferenza):
    1. Canone di locazione OMI reale (€/m²/mese × mq × 12) — più accurato;
    2. fallback: rendimento lordo minimo del 5% sul valore di compravendita OMI.
    """
    sp = risultato.get("stato_di_possesso") or {}
    canone_annuo = sp.get("canone_locazione_annuo")
    if canone_annuo is None:
        mensile = sp.get("canone_locazione_mensile")
        if mensile:
            canone_annuo = mensile * 12
    if canone_annuo is None:
        return None  # Nessun canone in perizia — test non applicabile

    # Riferimento 1: canone di locazione OMI reale
    canone_atteso_min = None
    fonte_riferimento = None
    canone_omi_mq = omi_data.get("canone_min_mq_mese")
    mq = (risultato.get("caratteristiche") or {}).get("superficie_mq")
    if canone_omi_mq and mq:
        canone_atteso_min = canone_omi_mq * mq * 12
        fonte_riferimento = "canone di locazione OMI minimo"

    # Riferimento 2 (fallback): 5% sul valore di compravendita OMI
    if canone_atteso_min is None:
        valore_min = omi_data.get("valore_min")
        if not valore_min:
            return None
        RENDIMENTO_MIN = 0.05  # 5% rendimento lordo annuo minimo per residenziale
        canone_atteso_min = valore_min * RENDIMENTO_MIN
        fonte_riferimento = "5% del valore minimo di compravendita OMI"

    soglia = canone_atteso_min * 0.66

    if canone_annuo < soglia:
        return {
            "alert": True,
            "tipo": "canone_sotto_soglia_omi",
            "canone_perizia_annuo": canone_annuo,
            "canone_atteso_min_omi": round(canone_atteso_min),
            "soglia_66_pct": round(soglia),
            "fonte_riferimento": fonte_riferimento,
            "messaggio": (
                f"Il canone indicato in perizia ({canone_annuo:,.0f} €/anno) e' inferiore al 66% "
                f"del canone di mercato stimato da OMI ({round(canone_atteso_min):,.0f} €/anno, "
                f"basato su {fonte_riferimento}). "
                "Cass. Civ. 9877/2022: un canone inferiore di 1/3 al valore di mercato puo' indicare "
                "locazione fittizia, dichiarabile inopponibile alla procedura. "
                "Verificare se si tratta di canone concordato, equo canone, o contratto registrato antecedente al pignoramento."
            ),
        }
    return {
        "alert": False,
        "canone_perizia_annuo": canone_annuo,
        "canone_atteso_min_omi": round(canone_atteso_min),
        "fonte_riferimento": fonte_riferimento,
    }


def _calcola_alert_biennio_condominio(risultato: dict) -> Optional[dict]:
    """
    Verifica se la data di chiusura del bilancio condominiale e' diversa da dicembre.
    Se lo e', i debiti maturati tra la chiusura bilancio e la data dell'asta
    potrebbero non essere inclusi negli arretrati dichiarati (art. 63 disp. att. c.c.).
    """
    dc = risultato.get("debiti_condominiali") or {}
    arretrati = dc.get("arretrati_importo") or (
        (risultato.get("valori_economici") or {}).get("spese_condominiali_arretrate")
    )
    if arretrati is None:
        return None  # Nessun arretrato segnalato — non rilevante

    data_chiusura = dc.get("data_chiusura_bilancio")

    if not data_chiusura:
        return {
            "alert": True,
            "tipo": "data_chiusura_bilancio_non_trovata",
            "arretrati_indicati": arretrati,
            "messaggio": (
                "Data di chiusura del bilancio condominiale non rilevata in perizia. "
                "Impossibile verificare se gli arretrati indicati coprono il biennio completo. "
                "Richiedere al tribunale la situazione condominiale aggiornata prima dell'offerta."
            ),
        }

    chiusura_lower = str(data_chiusura).lower().replace(" ", "")
    is_dicembre = any(k in chiusura_lower for k in ["12", "dicembre", "december", "31/12", "31-12"])

    if not is_dicembre:
        return {
            "alert": True,
            "tipo": "bilancio_chiusura_non_dicembre",
            "data_chiusura": data_chiusura,
            "arretrati_indicati": arretrati,
            "messaggio": (
                f"Il bilancio condominiale si chiude il {data_chiusura}, non a dicembre. "
                "Gli arretrati indicati in perizia non includono i mesi tra l'ultima chiusura bilancio "
                "e la data dell'asta: tali somme ricadranno sull'acquirente "
                "(art. 63 disp. att. c.c. — responsabilita' biennale). "
                "Verificare con l'amministratore di condominio la situazione aggiornata."
            ),
        }

    return {
        "alert": False,
        "data_chiusura": data_chiusura,
        "arretrati_indicati": arretrati,
        "messaggio": "Bilancio con chiusura a dicembre: il biennio di responsabilita' risulta coperto dagli arretrati indicati.",
    }


# ─── Analisi Perizie ─────────────────────────────────────────────────────────

@app.get("/api/immobili/{item_id}/documenti")
async def get_documenti(item_id: str):
    """Recupera la lista dei documenti (PDF) allegati al lotto."""
    from urllib.parse import unquote
    from analisi.documenti import fetch_documenti_per_fonte, DocumentiNonDisponibili

    decoded_id = unquote(item_id)
    data = load_from_disk()
    immobile = next(
        (i for i in data.get("items", []) if i.get("id") == decoded_id), None
    )
    if not immobile:
        raise HTTPException(status_code=404, detail="Immobile non trovato")

    # Documenti manuali (correzioni) — preposti alla lista
    override_docs = _documenti_manuali_meta(_load_overrides().get(decoded_id, {}))

    # Se gia' presenti nell'oggetto, ritornali
    if immobile.get("documenti"):
        return {"documenti": override_docs + immobile["documenti"]}

    try:
        documenti = await fetch_documenti_per_fonte(immobile)
    except DocumentiNonDisponibili as e:
        return {"documenti": override_docs, "errore": str(e)}
    return {"documenti": override_docs + documenti}


def _analisi_pubblica(analisi: dict) -> dict:
    """Analisi senza il testo grezzo della perizia (usato solo lato server per la chat)."""
    return {k: v for k, v in analisi.items() if k != "testo_perizia"}


@app.get("/api/immobili/{item_id}/analisi")
async def get_analisi_cached(item_id: str):
    """Restituisce l'analisi cached se disponibile, altrimenti 404."""
    from urllib.parse import unquote
    from analisi.cache import get_analisi
    cached = get_analisi(unquote(item_id))
    if not cached:
        raise HTTPException(status_code=404, detail="Analisi non ancora disponibile")
    return _analisi_pubblica(cached)


@app.delete("/api/immobili/{item_id}/analisi")
async def cancella_analisi(item_id: str):
    """Rimuove l'analisi dalla cache, permettendo di rianalizzare da zero."""
    from urllib.parse import unquote
    from analisi.cache import _load as _cache_load_raw, _save as _cache_save_raw

    decoded_id = unquote(item_id)
    cache = _cache_load_raw()
    if decoded_id not in cache:
        raise HTTPException(status_code=404, detail="Analisi non trovata in cache")
    del cache[decoded_id]
    _cache_save_raw(cache)
    return {"message": "Analisi rimossa dalla cache"}


# Keyword tipiche di una perizia: un PDF di solo copyright supera i 100 char ma è inutile.
_KEYWORD_PERIZIA = (
    "tribunale", "perizia", "stima", "immobile", "comune", "catastale",
    "superficie", "valore", "piano", "propriet", "esecutat",
)
_KEYWORD_SPESE = ["spese", "condominio", "condominiali", "tabella", "oneri", "bilancio", "rata"]

# Tetto complessivo di pagine renderizzate come immagini per la modalità vision,
# sommando tutti i documenti analizzati (limite pratico per la richiesta a Codex).
_MAX_PAGINE_VISION = 25


def _estrai_testo_o_vision(pdf_bytes: bytes) -> tuple:
    """Estrae il contenuto utile di un singolo PDF di perizia.

    Ritorna (testo, immagini, pagine, frammentato):
    - testo sufficiente             -> (testo, None, pagine, False)
    - testo assente/non utile       -> ("", immagini_di_tutte_le_pagine, pagine, False)
    - testo frammentato (OCR rotto) -> (testo, immagini_selettive, pagine, True)  [modalità ibrida]
    """
    from analisi.pdf_estrattore import (
        estrai_testo, conta_pagine,
        renderizza_pagine_come_immagini, renderizza_pagine_selettive,
        testo_e_frammentato,
    )

    testo = estrai_testo(pdf_bytes)
    pagine = conta_pagine(pdf_bytes)
    testo_lower = (testo or "").lower()
    contenuto_utile = (
        len(testo_lower) >= 500
        and any(k in testo_lower for k in _KEYWORD_PERIZIA)
    )

    if not contenuto_utile:
        logger.info("Testo non sufficiente — rendering pagine come immagini (vision)")
        immagini = renderizza_pagine_come_immagini(pdf_bytes, max_pagine=_MAX_PAGINE_VISION)
        return "", immagini, pagine, False

    if testo_e_frammentato(testo):
        # OCR frammentato (es. timbri "Aste Giudiziarie" sovrapposti): rende selettivamente
        # le prime 10 pagine + quelle con keyword di spese condominiali; il testo parziale
        # resta come contesto (modalità ibrida in analizza_perizia).
        sezioni = testo.split("--- Pagina ---")
        pagine_spese = [
            i for i, s in enumerate(sezioni)
            if any(k in s.lower() for k in _KEYWORD_SPESE)
        ]
        prime_10 = list(range(min(10, pagine)))
        indici_vision = sorted(set(prime_10) | set(pagine_spese))[:15]
        immagini = renderizza_pagine_selettive(pdf_bytes, indici_vision)
        logger.info(
            "Vision ibrida (OCR frammentato): %d pagine selezionate (prime 10 + %d pagine spese)",
            len(immagini), len(pagine_spese),
        )
        return testo, immagini, pagine, True

    return testo, None, pagine, False


# Un lock per immobile: due clic ravvicinati su "Analizza" (o due schede) non
# devono pagare due analisi della stessa perizia.
_analisi_locks: dict = {}


@app.post("/api/immobili/{item_id}/analisi")
async def analizza_immobile(item_id: str):
    """
    Scarica i documenti (perizia + eventuali allegati manuali), estrae il testo,
    e produce un'analisi strutturata. Restituisce il risultato cached se disponibile.
    """
    from urllib.parse import unquote
    decoded_id = unquote(item_id)
    # I lock non vengono mai rimossi: uno per immobile analizzato, costo trascurabile,
    # e rimuoverli mentre qualcuno e' in attesa riaprirebbe la doppia analisi.
    async with _analisi_locks.setdefault(decoded_id, asyncio.Lock()):
        return await _analizza_immobile(decoded_id)


async def _analizza_immobile(decoded_id: str) -> dict:
    from analisi.cache import get_analisi, set_analisi
    from analisi.documenti import fetch_documenti_per_fonte, DocumentiNonDisponibili
    from analisi.pdf_estrattore import scarica_pdf
    from analisi.analizzatore import analizza_perizia, genera_descrizione

    # Check cache (senza il testo grezzo della perizia, come la GET)
    cached = get_analisi(decoded_id)
    if cached:
        return _analisi_pubblica(cached)

    # Trova immobile
    data = load_from_disk()
    immobile = next(
        (i for i in data.get("items", []) if i.get("id") == decoded_id), None
    )
    if not immobile:
        raise HTTPException(status_code=404, detail="Immobile non trovato")

    # Documenti manuali (correzioni) — prevalgono sul fetch dai portali
    documenti_manuali = _documenti_manuali_meta(_load_overrides().get(decoded_id, {}))
    if documenti_manuali:
        documenti_da_analizzare = documenti_manuali
    else:
        try:
            documenti = await fetch_documenti_per_fonte(immobile)
        except DocumentiNonDisponibili as e:
            raise HTTPException(status_code=502, detail=str(e)) from e
        perizie = [d for d in documenti if d["tipo"] == "perizia"]
        if not perizie:
            raise HTTPException(
                status_code=404,
                detail="Perizia non trovata per questo lotto. "
                       "Il portale potrebbe non esporre i documenti via API."
            )
        documenti_da_analizzare = perizie

    # Download ed estrazione di ogni documento; testi concatenati, immagini aggregate.
    multi = len(documenti_da_analizzare) > 1
    testi: list = []
    immagini_pdf: list = []
    errori: list = []
    fonti_url: list = []        # URL effettivamente analizzati
    pagine_totali = 0
    frammentato = False
    for doc in documenti_da_analizzare:
        titolo = doc.get("titolo") or "Documento"
        try:
            pdf_bytes = await scarica_pdf(doc["url"])
            # Estrazione e rendering sono CPU-bound (secondi per PDF lunghi):
            # in un thread, per non fermare le altre richieste.
            testo_doc, immagini_doc, pagine_doc, frammentato_doc = await asyncio.to_thread(
                _estrai_testo_o_vision, pdf_bytes
            )
        except Exception as e:
            logger.error("Errore download/estrazione PDF (%s): %s", titolo, e)
            errori.append(f"{titolo}: {e}")
            continue
        fonti_url.append(doc["url"])
        pagine_totali += pagine_doc
        frammentato = frammentato or frammentato_doc
        if testo_doc:
            # Con più documenti, intesta ciascuno così il modello distingue le fonti.
            testi.append(f"\n\n=== {titolo} ===\n{testo_doc}" if multi else testo_doc)
        if immagini_doc:
            immagini_pdf.extend(immagini_doc)

    # Ripartisce il budget testuale tra i documenti: una perizia lunga non deve
    # consumare tutto il contesto prima delle integrazioni che la correggono.
    if multi and testi:
        quota = (48000 // len(testi))
        testi = [t if len(t) <= quota else t[:quota] + "\n[Documento troncato per limite di contesto]"
                 for t in testi]

    # Tetto complessivo di pagine-immagine sommando tutti i documenti.
    immagini_pdf = immagini_pdf[:_MAX_PAGINE_VISION] if immagini_pdf else None
    testo = "\n".join(testi)

    if not testo and not immagini_pdf:
        dettaglio = "; ".join(errori) if errori else (
            "i documenti non contengono testo utile della perizia "
            "(scannerizzati, protetti o privi di contenuto)."
        )
        raise HTTPException(
            status_code=422,
            detail=f"Impossibile estrarre contenuto utile dai documenti: {dettaglio} "
                   "Inserisci un link diretto al PDF nelle correzioni."
        )

    # Analisi con Codex API (testo o vision)
    try:
        risultato = await analizza_perizia(testo, immobile, immagini_pdf=immagini_pdf)
    except Exception as e:
        logger.error(f"Errore analisi AI: {e}")
        raise HTTPException(
            status_code=502,
            detail=f"Errore analisi AI: {e}"
        )

    # Descrizione discorsiva (secondo passaggio)
    try:
        risultato["descrizione_immobile"] = await genera_descrizione(risultato)
    except Exception as e:
        logger.warning(f"Errore generazione descrizione: {e}")
        risultato["descrizione_immobile"] = None

    # ── Arricchimento OMI ─────────────────────────────────────────────────────
    from analisi.omi import fetch_quotazioni_omi

    comune = immobile.get("comune") or ""
    tipo   = immobile.get("tipo") or "Appartamento"
    # Preferisce la superficie estratta dalla perizia (più accurata dello scraper)
    mq = (
        (risultato.get("caratteristiche") or {}).get("superficie_mq")
        or immobile.get("mq")
    )
    # Zona dell'immobile dalla perizia → filtro OMI per fascia (valutazione "stessa zona")
    zona = (risultato.get("soggetto_immobile") or {}).get("zona")
    omi_data = (await fetch_quotazioni_omi(comune, tipo, mq, zona=zona,
                                           zona_omi=immobile.get("zona_omi"))
                if comune or immobile.get("zona_omi") else None)

    roi_omi = roi_omi_min = roi_omi_max = None
    if omi_data and omi_data.get("valore_medio"):
        offerta = (risultato.get("risultati_finanziari") or {}).get("offerta_minima") or 0
        costi   = (risultato.get("valori_economici") or {}).get("costi_sanatoria") or 0
        condo   = (risultato.get("valori_economici") or {}).get("spese_condominiali_arretrate") or 0
        oneri = offerta + costi + condo
        if omi_data.get("zona_identificata"):
            # Zona identificata: il valore medio è zonale → ROI puntuale affidabile.
            roi_omi = omi_data["valore_medio"] - oneri
        else:
            # Zona NON identificata: il valore è una media sull'intero comune.
            # Non esponiamo un ROI puntuale (fuorviante); mostriamo solo gli estremi
            # min/max per comunicare onestamente l'ampiezza dell'incertezza.
            if omi_data.get("valore_min") is not None:
                roi_omi_min = omi_data["valore_min"] - oneri
            if omi_data.get("valore_max") is not None:
                roi_omi_max = omi_data["valore_max"] - oneri

    # Alert OMI: verifica canone locazione vs valore minimo di mercato
    alert_canone_omi = _calcola_alert_canone_omi(risultato, omi_data) if omi_data else None
    # Alert biennio: verifica data chiusura bilancio condominiale
    alert_biennio_condominio = _calcola_alert_biennio_condominio(risultato)

    analisi = {
        "immobile_id": decoded_id,
        "analizzato_il": datetime.utcnow().isoformat() + "Z",
        "pagine_analizzate": pagine_totali,
        "fonte_pdf_url": fonti_url[0] if fonti_url else None,
        "fonti_pdf_url": fonti_url,
        "ocr_frammentato": frammentato,
        # Testo grezzo conservato per la chat conversazionale sulla perizia.
        # Vuoto per i PDF analizzati in sola modalità vision (immagini).
        "testo_perizia": testo[:60000] if testo else "",
        **risultato,
        "comune": immobile.get("comune"),  # salvato per arricchimento futuro
        "tipo": immobile.get("tipo"),
        "quotazioni_omi": omi_data,               # None se non disponibili
        "roi_omi": roi_omi,                        # None se mq assente o dati OMI assenti
        "roi_omi_min": roi_omi_min,                # estremo basso (zona non identificata)
        "roi_omi_max": roi_omi_max,                # estremo alto (zona non identificata)
        "alert_canone_omi": alert_canone_omi,      # None se immobile non locato
        "alert_biennio_condominio": alert_biennio_condominio,  # None se no arretrati
    }

    # Salva in cache (con testo_perizia per la chat); la risposta lo omette.
    set_analisi(decoded_id, analisi)
    return _analisi_pubblica(analisi)


@app.post("/api/immobili/{item_id}/chat")
async def chat_immobile(item_id: str, payload: dict = Body(...)):
    """
    Risponde a una domanda libera sulla perizia gia' analizzata.
    Body: {"domanda": "...", "storia": [{"ruolo": "utente"|"assistente", "contenuto": "..."}]}.
    Richiede che l'immobile sia gia' stato analizzato (l'analisi e' il contesto).
    """
    from urllib.parse import unquote
    from analisi.cache import get_analisi
    from analisi.chat import chat_perizia

    decoded_id = unquote(item_id)
    domanda = (payload.get("domanda") or "").strip()
    if not domanda:
        raise HTTPException(status_code=400, detail="Campo 'domanda' mancante o vuoto")

    analisi = get_analisi(decoded_id)
    if not analisi:
        raise HTTPException(
            status_code=404,
            detail="Analisi non ancora disponibile: analizza la perizia prima di chattare.",
        )

    storia = payload.get("storia")
    if storia is not None and not isinstance(storia, list):
        raise HTTPException(status_code=400, detail="'storia' deve essere una lista di messaggi")

    try:
        risposta = await chat_perizia(domanda, storia, analisi)
    except Exception as e:
        logger.error("Errore chat perizia (%s): %s", decoded_id, e)
        raise HTTPException(status_code=502, detail=f"Errore generazione risposta: {e}")

    return {"risposta": risposta}


@app.post("/api/analisi/arricchisci-omi")
async def arricchisci_omi(background_tasks: BackgroundTasks):
    """
    Aggiunge quotazioni_omi e roi_omi a tutte le analisi in cache che ne sono prive,
    senza re-invocare Codex. Risponde subito; l'aggiornamento avviene in background.
    """
    if _omi_enrichment.get("in_progress"):
        return JSONResponse(
            status_code=202,
            content={"message": "Arricchimento OMI già in corso", **_omi_enrichment},
        )
    background_tasks.add_task(_background_arricchisci_omi)
    return {"message": "Arricchimento OMI avviato in background", "tip": "Controlla GET /api/analisi/arricchisci-omi per lo stato"}


@app.get("/api/analisi/arricchisci-omi")
async def stato_arricchimento_omi():
    """Stato dell'ultimo arricchimento OMI."""
    return _omi_enrichment


@app.get("/api/prezzi-mercato")
async def get_prezzi_mercato(
    comune: str = Query(..., description="Nome del comune, es. 'Milano'"),
    tipo: str = Query("Appartamento", description="Tipo immobile"),
    mq: Optional[int] = Query(None, ge=1, description="Superficie in m²"),
):
    """
    Quotazioni OMI per comune e tipologia senza dover analizzare una perizia.
    La prima chiamata scarica i dati OMI (~30-60s); le successive sono immediate (cache 180gg).
    """
    from analisi.omi import fetch_quotazioni_omi

    dati = await fetch_quotazioni_omi(comune, tipo, mq)
    if dati is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Quotazioni OMI non disponibili per '{comune}' — '{tipo}'. "
                "I dati potrebbero non essere ancora scaricabili o il comune/tipo non è presente nel dataset."
            ),
        )
    return dati


@app.get("/api/stats")
async def stats():
    """Statistiche aggregate sui dati disponibili (solo aste attive)."""
    data = load_from_disk()
    # Solo aste non ancora svolte, coerente con la lista e con /api/status.
    items = [i for i in data.get("items", []) if _is_immobile(i) and _asta_attiva(i)]

    if not items:
        return {"message": "Nessun dato disponibile. Avvia /api/scrape"}

    regioni = {}
    tipi = {}
    fonti = {}
    prezzi = [i["prezzo"] for i in items if i.get("prezzo")]

    for i in items:
        r = i.get("regione") or "N/D"
        t = i.get("tipo") or "N/D"
        f = i.get("fonte") or "N/D"
        regioni[r] = regioni.get(r, 0) + 1
        tipi[t] = tipi.get(t, 0) + 1
        fonti[f] = fonti.get(f, 0) + 1

    return {
        "totale": len(items),
        "updated_at": data["updated_at"],
        "prezzo_medio": round(sum(prezzi) / len(prezzi), 2) if prezzi else 0,
        "prezzo_min": min(prezzi) if prezzi else 0,
        "prezzo_max": max(prezzi) if prezzi else 0,
        "per_regione": dict(sorted(regioni.items(), key=lambda x: -x[1])[:10]),
        "per_tipo": dict(sorted(tipi.items(), key=lambda x: -x[1])),
        "per_fonte": fonti,
    }


@app.get("/api/facets")
async def facets(
    regione: Optional[str] = Query(None, description="Limita province/comuni/tribunali a questa regione"),
    provincia: Optional[str] = Query(None, description="Limita comuni a questa provincia"),
    includi_passate: bool = Query(False),
):
    """Valori distinti (con conteggi) per popolare i filtri del frontend.

    regioni/tipi/fonti sono sempre globali; province e tribunali sono limitati
    alla regione indicata; comuni viene restituito solo se e' specificata una
    regione o una provincia (l'elenco globale sarebbe di migliaia di voci).
    """
    data = load_from_disk()
    items = [i for i in data.get("items", []) if _is_immobile(i)]
    if not includi_passate:
        items = [i for i in items if _asta_attiva(i)]

    def _facet(subset, field):
        c = Counter((i.get(field) or "").strip() for i in subset if (i.get(field) or "").strip())
        return [{"value": v, "count": n}
                for v, n in sorted(c.items(), key=lambda x: (-x[1], x[0]))]

    # Stessa sintassi di /api/immobili: piu' regioni separate da virgola, provincia
    # anche come sigla. Prima "Lombardia,Veneto" restituiva elenchi vuoti.
    scoped = items
    regioni = _split_csv(regione)
    if regioni and "tutte le regioni" not in regioni:
        scoped = [i for i in scoped if _norm(i.get("regione")) in regioni]
    prov_scoped = scoped
    if provincia:
        p = _norm(PROVINCE_NOMI.get(provincia.strip().upper(), provincia))
        prov_scoped = [i for i in prov_scoped if _norm(i.get("provincia")) == p]

    return {
        "updated_at": data["updated_at"],
        "totale": len(items),
        "regioni": _facet(items, "regione"),
        "tipi": _facet(items, "tipo"),
        "fonti": _facet(items, "fonte"),
        "tribunali": _facet(scoped, "tribunale"),
        "province": _facet(scoped, "provincia"),
        "comuni": _facet(prov_scoped, "comune") if (regione or provincia) else [],
    }


# Domini (e sottodomini) da cui il proxy accetta immagini, con il Referer da
# inviare. Il proxy e' raggiungibile da chiunque veda il backend (che ascolta
# su 0.0.0.0): senza whitelist farebbe richieste per conto del server verso
# qualunque URL, compresi servizi interni della rete locale.
_IMAGE_REFERERS = {
    "pvp.giustizia.it": "https://pvp.giustizia.it/",
    "astegiudiziarie.it": "https://www.astegiudiziarie.it/",
    "astalegale.net": "https://www.astalegale.net/",
}


def _referer_immagine(host: str) -> Optional[str]:
    host = (host or "").lower().split(":")[0]
    return next(
        (ref for dom, ref in _IMAGE_REFERERS.items() if host == dom or host.endswith("." + dom)),
        None,
    )


@app.get("/api/image-proxy")
async def image_proxy(url: str = Query(..., description="URL immagine da proxare")):
    """Proxy trasparente per immagini dei portali — aggira hotlink protection."""
    import httpx
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="URL non valido")

    referer = _referer_immagine(parsed.hostname or "")
    if not referer:
        raise HTTPException(status_code=400, detail="Dominio immagine non consentito")

    headers = {
        "Referer": referer,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "image/webp,image/avif,image/*,*/*;q=0.8",
    }

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"Portale ha risposto {resp.status_code}")
            # Un redirect potrebbe portare fuori dai domini consentiti.
            if not _referer_immagine(resp.url.host):
                raise HTTPException(status_code=502, detail="Redirect verso dominio non consentito")
            content_type = resp.headers.get("content-type", "image/jpeg")
            # Mai servire HTML/JS dal nostro dominio: sarebbe uno XSS via proxy.
            if not content_type.lower().startswith("image/"):
                raise HTTPException(status_code=502, detail="Il portale non ha restituito un'immagine")
            return StreamingResponse(
                iter([resp.content]),
                media_type=content_type,
                headers={"Cache-Control": "public, max-age=86400"},
            )
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Errore recupero immagine: {e}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "api.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info",
    )
