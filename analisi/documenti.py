"""
Recupero on-demand degli URL dei documenti (PDF) allegati a un lotto d'asta.
Scrapa la pagina HTML di dettaglio di ciascun portale per estrarre i link ai PDF.
"""

import logging
import re
import unicodedata
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)

# ─── Classificazione tipo documento ──────────────────────────────────────────

_KEYWORDS_PERIZIA = ("perizia", "stima", "ctu", "consulenza tecnica", "valutazione")
_KEYWORDS_ORDINANZA = ("ordinanza", "decreto")
_KEYWORDS_AVVISO = ("avviso", "bando")


def _classify_documento(desc: str) -> str:
    """Classifica un documento in base al titolo/descrizione o URL."""
    desc_lower = desc.lower()
    if any(k in desc_lower for k in _KEYWORDS_PERIZIA):
        return "perizia"
    if any(k in desc_lower for k in _KEYWORDS_ORDINANZA):
        return "ordinanza"
    if any(k in desc_lower for k in _KEYWORDS_AVVISO):
        return "avviso"
    return "altro"


_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)


# ─── Astegiudiziarie.it ─────────────────────────────────────────────────────

async def _fetch_doc_astegiudiziarie(id_lotto: str, immobile: dict) -> list[dict]:
    """
    Recupera documenti da astegiudiziarie.it.
    I PDF (perizia, avviso) sono link nella pagina HTML di dettaglio,
    con pattern: /allegato/perizia-*.pdf/{idLotto}
    """
    site_base = "https://www.astegiudiziarie.it"

    # Ottieni la URL della scheda dettagliata
    url_scheda = immobile.get("url_annuncio")
    if not url_scheda:
        # Fallback: costruisci dall'API
        api_base = "https://webapi.astegiudiziarie.it/api"
        headers = {"Content-Type": "application/json", "User-Agent": _UA}
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{api_base}/search/Data",
                json=[int(id_lotto)],
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list) and data:
                url_scheda = data[0].get("urlSchedaDettagliata", "")
                if url_scheda and not url_scheda.startswith("http"):
                    url_scheda = site_base + url_scheda

    if not url_scheda:
        return []

    # Scarica la pagina HTML e cerca i link ai PDF
    headers = {"User-Agent": _UA}
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        resp = await client.get(url_scheda, headers=headers)
        resp.raise_for_status()
        html = resp.text

    # Estrai link PDF: /allegato/*.pdf/{id}
    pdf_pattern = re.compile(
        r'href=["\']([^"\']*?/allegato/[^"\']*?\.pdf[^"\']*?)["\']',
        re.IGNORECASE,
    )
    pdf_urls = set()
    docs = []
    for match in pdf_pattern.finditer(html):
        url = match.group(1)
        if not url.startswith("http"):
            url = site_base + url
        if url not in pdf_urls:
            pdf_urls.add(url)
            # Il path indica il tipo: /allegato/perizia-*.pdf/{id}
            # Estrai il nome file (penultimo segmento, prima dell'ID)
            parts = [p for p in url.split("/") if p]
            nome_file = next((p for p in parts if p.endswith(".pdf")), parts[-1])
            tipo = _classify_documento(nome_file)
            titolo = nome_file.replace(".pdf", "").replace("-", " ").strip()
            docs.append({"tipo": tipo, "titolo": titolo.title(), "url": url})

    return docs


# ─── PVP (Portale Vendite Pubbliche) ────────────────────────────────────────

async def _fetch_doc_pvp(id_annuncio: str, immobile: dict) -> list[dict]:
    """Allegati della scheda pubblica PVP, senza credenziali."""
    from scraper.pvp import CONFIG_URL, DETAIL_BASE

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        config_resp = await client.get(CONFIG_URL)
        config_resp.raise_for_status()
        config = config_resp.json()
        percorso = (config.get("msUrl") or {}).get("vendite")
        base = urljoin("https://pvp.giustizia.it/", percorso) if percorso else DETAIL_BASE
        if urlparse(base).hostname != "pvp.giustizia.it":
            raise ValueError("Configurazione PVP non valida")
        resp = await client.get(f"{base.rstrip('/')}/vendite/{id_annuncio}/restricted")
        resp.raise_for_status()
        vendita = resp.json().get("body") or {}
        # La risposta deve appartenere esattamente all'annuncio richiesto.
        if str(vendita.get("idVendita")) != str(id_annuncio):
            raise ValueError("Identificativo annuncio PVP non corrispondente")
        bucket = config.get("bucketsHost") or "https://resource-pvp.giustizia.it"
        docs = []
        for allegato in vendita.get("allegati") or []:
            link = allegato.get("linkAllegato")
            if not link:
                continue
            url = urljoin(bucket, link)
            if urlparse(url).hostname != "resource-pvp.giustizia.it":
                continue
            titolo = allegato.get("nomeFile") or allegato.get("descrizione") or "Allegato"
            tipo = _classify_documento(" ".join(str(allegato.get(k) or "") for k in
                                               ("nomeFile", "descrizione", "tipologia")))
            docs.append({"tipo": tipo, "titolo": titolo, "url": url})
        return docs


# ─── Astalegale.net ──────────────────────────────────────────────────────────

async def _fetch_doc_astalegale(id_lotto: str, immobile: dict) -> list[dict]:
    """
    Recupera documenti da astalegale.net.
    I PDF sono su documents.astalegale.net, link nella pagina HTML di dettaglio.
    """
    url_scheda = immobile.get("url_annuncio", "")
    if not url_scheda:
        return []

    headers = {
        "User-Agent": _UA,
        "Referer": "https://www.astalegale.net/",
    }

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        resp = await client.get(url_scheda, headers=headers)
        resp.raise_for_status()
        html = resp.text

    # Estrai link a documents.astalegale.net
    doc_pattern = re.compile(
        r'href=["\']([^"\']*documents\.astalegale\.net[^"\']*)["\']',
        re.IGNORECASE,
    )
    doc_urls = set()
    docs = []
    for match in doc_pattern.finditer(html):
        url = match.group(1)
        if urlparse(url).path.startswith("/asta/"):
            continue
        if url not in doc_urls:
            doc_urls.add(url)
            # Prova a classificare dal contesto HTML circostante
            start = max(0, match.start() - 200)
            context = html[start:match.end()].lower()
            tipo = _classify_documento(context)
            docs.append({"tipo": tipo, "titolo": "Documento allegato", "url": url})

    return docs


class DocumentiNonDisponibili(RuntimeError):
    """Il portale non permette di verificare i documenti dal server."""


def _normalizza(testo):
    testo = unicodedata.normalize("NFKD", str(testo or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", testo))


def _stesso_lotto_pvp(item, candidato):
    """Abbinamento conservativo tra le due pubblicazioni dello stesso lotto."""
    indirizzo = candidato.get("indirizzo") or {}
    return (
        bool(item.get("data_asta") and item.get("prezzo") and item.get("indirizzo") and item.get("lotto"))
        and _normalizza(item.get("comune")) == _normalizza(indirizzo.get("citta"))
        and item["data_asta"] == candidato.get("dataVendita")
        and item["prezzo"] == candidato.get("prezzoBaseAsta")
        and _normalizza(item["lotto"]) == _normalizza(candidato.get("numeroLotto"))
        and _normalizza(item["indirizzo"]) == _normalizza(indirizzo.get("via"))
    )


async def _cerca_documenti_pvp(immobile):
    from scraper.pvp import RICERCA_BASE
    testo = immobile.get("descrizione") or immobile.get("titolo") or ""
    query = " ".join(re.findall(r"\w+", testo)[:10])
    if not immobile.get("data_asta") or not query:
        return []
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{RICERCA_BASE}/ricerca/vendite",
            params={"page": 0, "size": 100, "sort": "dataVendita,desc"},
            json={"tipoLotto": "IMMOBILI", "ricercaLibera": query,
                  "prezzoBaseAstaMin": immobile.get("prezzo"),
                  "prezzoBaseAstaMax": immobile.get("prezzo")},
        )
        resp.raise_for_status()
        body = resp.json().get("body") or {}
        if body.get("totalElements", 0) > 100:
            return []  # Un elenco incompleto non permette di escludere ambiguità.
        candidati = [c for c in body.get("content") or [] if _stesso_lotto_pvp(immobile, c)]
        if len(candidati) == 1:
            return await _fetch_doc_pvp(str(candidati[0]["id"]), immobile)
    return []


# ─── Dispatcher principale ───────────────────────────────────────────────────

_FETCHERS = {
    "astegiudiziarie": _fetch_doc_astegiudiziarie,
    "pvp": _fetch_doc_pvp,
    "astalegale": _fetch_doc_astalegale,
}


async def fetch_documenti_per_fonte(immobile: dict) -> list[dict]:
    """
    Recupera i documenti (PDF) allegati a un lotto d'asta.
    Dispatcha alla funzione specifica in base alla fonte.

    Returns:
        Lista di dict {tipo, titolo, url}
    """
    if immobile.get("documenti"):
        return immobile["documenti"]
    fonte = immobile.get("fonte", "")
    raw_id = immobile.get("id", "")
    lotto_id = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id

    fetcher = _FETCHERS.get(fonte)
    if not fetcher:
        logger.warning(f"Fonte sconosciuta per documenti: {fonte}")
        return []

    if fonte != "pvp" and (fonte == "astalegale" or immobile.get("id_pvp")):
        try:
            if immobile.get("id_pvp"):
                docs = await _fetch_doc_pvp(str(immobile["id_pvp"]), immobile)
            else:
                docs = await _cerca_documenti_pvp(immobile)
            if any(d["tipo"] == "perizia" for d in docs):
                return docs
        except Exception as e:
            logger.warning("Recupero alternativo PVP non disponibile (%s): %s", raw_id, e)
    try:
        return await fetcher(lotto_id, immobile)
    except httpx.HTTPStatusError as e:
        logger.warning("Portale documenti %s: HTTP %s", fonte, e.response.status_code)
        if e.response.status_code in (401, 403):
            raise DocumentiNonDisponibili(
                "Il portale sorgente blocca il recupero automatico degli allegati dal server. "
                "Apri l'annuncio originale e inserisci il link diretto alla perizia nelle correzioni."
            ) from e
        raise DocumentiNonDisponibili("Il portale sorgente non ha restituito i documenti. Riprova più tardi.") from e
    except Exception as e:
        logger.error("Errore recupero documenti (%s): %s", fonte, e)
        raise DocumentiNonDisponibili("Recupero documenti temporaneamente non disponibile. Riprova più tardi.") from e
