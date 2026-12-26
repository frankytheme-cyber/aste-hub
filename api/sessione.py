"""Token firmati per i cookie di sessione, con la sola stdlib.

Formato: base64url(JSON) + "." + base64url(HMAC-SHA256). Il contenuto è leggibile da chi
ha il cookie, ma non modificabile senza la chiave: non ci mettiamo mai nulla di riservato.
"""

import base64
import hashlib
import hmac
import json


def _b64(dati: bytes) -> str:
    return base64.urlsafe_b64encode(dati).rstrip(b"=").decode("ascii")


def _da_b64(testo: str) -> bytes:
    return base64.urlsafe_b64decode(testo + "=" * (-len(testo) % 4))


def _firma_di(corpo: str, segreto: str) -> str:
    return _b64(hmac.new(segreto.encode(), corpo.encode("ascii"), hashlib.sha256).digest())


def firma(dati: dict, segreto: str, *, ora: float, durata_secondi: int) -> str:
    """Il token con `dati` e una scadenza (campo "exp", in secondi dall'epoca)."""
    corpo = _b64(json.dumps({**dati, "exp": int(ora) + durata_secondi}, separators=(",", ":")).encode())
    return f"{corpo}.{_firma_di(corpo, segreto)}"


def verifica(token: str, segreto: str, *, ora: float):
    """I dati del token, o None se è manomesso, malformato o scaduto."""
    corpo, separatore, firma_ricevuta = token.partition(".")
    if not separatore:
        return None
    # compare_digest evita di rivelare dalla durata del confronto quanti caratteri sono giusti
    if not hmac.compare_digest(firma_ricevuta, _firma_di(corpo, segreto)):
        return None
    try:
        dati = json.loads(_da_b64(corpo))
    except ValueError:
        return None
    if not isinstance(dati, dict) or dati.get("exp", 0) <= ora:
        return None
    return dati
