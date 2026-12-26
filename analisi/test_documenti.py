"""Recupero pubblico PVP e abbinamento conservativo dei lotti."""
import asyncio
import httpx
import pytest
from analisi import documenti as doc


def test_pvp_legge_allegati_pubblici_e_classifica(monkeypatch):
    def risposta(request):
        if 'fe-config' in request.url.path:
            return httpx.Response(200, json={'msUrl': {'vendite': 'vendite/ve-ms'},
                                             'bucketsHost': 'https://resource-pvp.giustizia.it'})
        assert request.url.path == '/vendite/ve-ms/vendite/42/restricted'
        return httpx.Response(200, json={'body': {'idVendita': 42, 'allegati': [
            {'nomeFile': 'Perizia integrativa.pdf', 'linkAllegato': '/allegati/42/perizia.pdf?v=1'},
            {'nomeFile': 'Avviso.pdf', 'linkAllegato': '/allegati/42/avviso.pdf'},
        ]}})
    client = httpx.AsyncClient
    monkeypatch.setattr(doc.httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(risposta)))
    docs = asyncio.run(doc.fetch_documenti_per_fonte({'fonte': 'pvp', 'id': 'pvp:42'}))
    assert [d['tipo'] for d in docs] == ['perizia', 'avviso']
    assert docs[0]['url'] == 'https://resource-pvp.giustizia.it/allegati/42/perizia.pdf?v=1'


def test_abbinamento_pvp_richiede_indirizzo_data_lotto_prezzo():
    item = {'comune': 'Rufina', 'indirizzo': "Località Massetto, 64", 'prezzo': 108000,
            'data_asta': '2027-01-14', 'lotto': '1'}
    pvp = {'indirizzo': {'citta': 'Rufina', 'via': "Localita' Massetto 64"},
           'prezzoBaseAsta': 108000, 'dataVendita': '2027-01-14', 'numeroLotto': '1'}
    assert doc._stesso_lotto_pvp(item, pvp)
    assert not doc._stesso_lotto_pvp(item, {**pvp, 'numeroLotto': '2'})
    assert not doc._stesso_lotto_pvp(item, {**pvp, 'dataVendita': '2026-01-14'})
    assert not doc._stesso_lotto_pvp({**item, 'data_asta': None}, pvp)


def test_documenti_salvati_usati_anche_per_analisi():
    docs = [{'tipo': 'perizia', 'titolo': 'Perizia', 'url': 'https://example.org/perizia.pdf'}]
    assert asyncio.run(doc.fetch_documenti_per_fonte({'documenti': docs})) == docs


def test_blocco_portale_non_diventa_assenza_di_perizie(monkeypatch):
    async def ricerca(_):
        return []
    async def vietato(*args):
        r = httpx.Response(403, request=httpx.Request('GET', 'https://www.astalegale.net/'))
        r.raise_for_status()
    monkeypatch.setattr(doc, '_cerca_documenti_pvp', ricerca)
    monkeypatch.setitem(doc._FETCHERS, 'astalegale', vietato)
    with pytest.raises(doc.DocumentiNonDisponibili, match='blocca'):
        asyncio.run(doc.fetch_documenti_per_fonte({'id': 'astalegale:B1', 'fonte': 'astalegale'}))
