"""Login con Google (OpenID Connect, authorization code + PKCE), con la sola stdlib.

Il browser va su Google, l'utente accede, Google lo rimanda alla dashboard con un codice
monouso e il server lo scambia con l'id_token. A Google arriva solo il login: nessun dato
delle bollette.
"""

import base64
import hashlib
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request

from typing import Any

ConfigDashboard = Any

URL_AUTORIZZAZIONE = "https://accounts.google.com/o/oauth2/v2/auth"
URL_TOKEN = "https://oauth2.googleapis.com/token"
EMITTENTI_VALIDI = ("https://accounts.google.com", "accounts.google.com")
TIMEOUT_SECONDI = 15


class ErroreLogin(Exception):
    """Il login non è andato a buon fine: il messaggio si può mostrare all'utente."""


def nuovo_segreto() -> str:
    """Valore casuale per state, nonce e code_verifier."""
    return secrets.token_urlsafe(32)


def sfida_pkce(verifier: str) -> str:
    """code_challenge S256: l'hash del verifier, che Google confronta quando scambiamo il codice."""
    hash_verifier = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(hash_verifier).rstrip(b"=").decode("ascii")


def url_di_login(config: ConfigDashboard, *, state: str, nonce: str, verifier: str) -> str:
    parametri = {
        "client_id": config.google_client_id,
        "redirect_uri": config.redirect_uri,
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "nonce": nonce,
        "code_challenge": sfida_pkce(verifier),
        "code_challenge_method": "S256",
        # Fa scegliere l'account anche se in Google ne è già aperto uno
        "prompt": "select_account",
    }
    return f"{URL_AUTORIZZAZIONE}?{urllib.parse.urlencode(parametri)}"


def scambia_codice(config: ConfigDashboard, codice: str, verifier: str) -> dict:
    """Scambia il codice con l'id_token e ne restituisce le dichiarazioni (claims).

    La firma del JWT non si verifica: il token arriva direttamente da Google su una
    connessione TLS che abbiamo aperto noi (OpenID Connect Core, 3.1.3.7). Il resto
    si controlla in `controlla_dichiarazioni`.
    """
    corpo = urllib.parse.urlencode({
        "code": codice,
        "client_id": config.google_client_id,
        "client_secret": config.google_client_secret,
        "redirect_uri": config.redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }).encode()
    richiesta = urllib.request.Request(URL_TOKEN, data=corpo, method="POST")
    try:
        with urllib.request.urlopen(richiesta, timeout=TIMEOUT_SECONDI) as risposta:
            token = json.load(risposta)
    except (urllib.error.URLError, ValueError) as errore:
        raise ErroreLogin("Google non ha confermato il login, riprova") from errore
    try:
        payload = token["id_token"].split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (KeyError, IndexError, ValueError) as errore:
        raise ErroreLogin("Risposta di Google non valida") from errore


def controlla_dichiarazioni(dichiarazioni: dict, config: ConfigDashboard, *, nonce: str, ora: float) -> str:
    """Verifica le dichiarazioni dell'id_token e restituisce l'email (minuscola).

    Solleva ErroreLogin se il token non è per noi, è scaduto, non è lo stesso login
    che abbiamo avviato (nonce) o l'email non è verificata.
    """
    if dichiarazioni.get("iss") not in EMITTENTI_VALIDI:
        raise ErroreLogin("Token non emesso da Google")
    if dichiarazioni.get("aud") != config.google_client_id:
        raise ErroreLogin("Token destinato a un'altra applicazione")
    if dichiarazioni.get("exp", 0) <= ora:
        raise ErroreLogin("Token scaduto")
    if dichiarazioni.get("nonce") != nonce:
        raise ErroreLogin("Login non corrispondente alla richiesta")
    email = str(dichiarazioni.get("email", "")).lower()
    if not email or dichiarazioni.get("email_verified") is not True:
        raise ErroreLogin("Email non verificata")
    return email
