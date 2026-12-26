"""Entrypoint HTTPS con login Google obbligatorio e frontend statico."""
import hmac
import os
import secrets
import time
from types import SimpleNamespace
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from api import google, sessione
from api.main import app

URL = os.environ['ASTEHUB_URL'].rstrip('/')
SEGRETO = os.environ['ASTEHUB_SECRET']
# L'unico account autorizzato; minuscolo come l'email restituita da google.controlla_dichiarazioni.
EMAIL = os.environ['ASTEHUB_EMAIL'].strip().lower()
if not EMAIL:
    raise RuntimeError('ASTEHUB_EMAIL è vuota: indica l\'account Google autorizzato')
CONFIG = SimpleNamespace(
    google_client_id=os.environ['GOOGLE_CLIENT_ID'],
    google_client_secret=os.environ['GOOGLE_CLIENT_SECRET'],
    redirect_uri=URL + '/auth/callback',
)
COOKIE = '__Host-astehub'
LOGIN_COOKIE = '__Host-astehub-login'


def cookie(risposta, nome, dati, durata):
    risposta.set_cookie(nome, sessione.firma(dati, SEGRETO, ora=time.time(), durata_secondi=durata),
                        secure=True, httponly=True, samesite='lax', max_age=durata, path='/')


@app.middleware('http')
async def accesso(request: Request, call_next):
    if request.url.path in ('/login', '/auth/login', '/auth/callback'):
        return await call_next(request)
    try:
        dati = sessione.verifica(request.cookies.get(COOKIE, ''), SEGRETO, ora=time.time())
    except (ValueError, TypeError, UnicodeError):
        dati = None
    if not dati or dati.get('email') != EMAIL:
        if request.url.path.startswith('/api/'):
            return JSONResponse({'detail': 'Accesso Google richiesto'}, status_code=401)
        return RedirectResponse('/login', status_code=303)
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        if request.headers.get('origin') != URL:
            return JSONResponse({'detail': 'Origine non consentita'}, status_code=403)
    risposta = await call_next(request)
    risposta.headers['Cache-Control'] = 'no-store'
    return risposta


@app.get('/login', response_class=HTMLResponse)
async def login_page():
    return Path(__file__).with_name('login.html').read_text(encoding='utf-8')


@app.get('/auth/login')
async def login():
    dati = {k: secrets.token_urlsafe(32) for k in ('state', 'nonce', 'verifier')}
    risposta = RedirectResponse(google.url_di_login(CONFIG, **dati))
    cookie(risposta, LOGIN_COOKIE, dati, 600)
    return risposta


@app.get('/auth/callback')
async def callback(request: Request, code: str = '', state: str = ''):
    try:
        dati = sessione.verifica(request.cookies.get(LOGIN_COOKIE, ''), SEGRETO, ora=time.time())
        if not dati or not code or not state or not hmac.compare_digest(state, dati['state']):
            raise ValueError('Login non valido')
        claims = await run_in_threadpool(google.scambia_codice, CONFIG, code, dati['verifier'])
        email = google.controlla_dichiarazioni(claims, CONFIG, nonce=dati['nonce'], ora=time.time())
        if email != EMAIL:
            return HTMLResponse('Account non autorizzato', status_code=403)
    except (google.ErroreLogin, ValueError, TypeError, KeyError, UnicodeError):
        return HTMLResponse('Accesso non riuscito. <a href="/auth/login">Riprova</a>', status_code=400)
    risposta = RedirectResponse('/', status_code=303)
    cookie(risposta, COOKIE, {'email': email}, 86400)
    risposta.delete_cookie(LOGIN_COOKIE, path='/', secure=True, httponly=True, samesite='lax')
    return risposta


@app.post('/auth/logout')
async def logout():
    risposta = RedirectResponse('/login', status_code=303)
    risposta.delete_cookie(COOKIE, path='/', secure=True, httponly=True, samesite='lax')
    return risposta


# La route API '/' preesistente restituisce JSON, il frontend diventa la root.
app.router.routes[:] = [r for r in app.router.routes if getattr(r, 'path', None) != '/']
app.mount('/', StaticFiles(directory=os.path.join(os.path.dirname(__file__), '..', 'dist'), html=True))
