import json
import os

import pytest

from api.main import load_from_disk, _merge_overrides, _apply_filters
from scraper.astegiudiziarie import AsteGiudiziarieSpA
from scraper.main import _fondi_gruppo
from scraper.base import _is_immobile


def test_ricerca_dopo_fusione_e_minimo_pubblicato():
    dati = {"idLotto": 123, "prezzoBase": 56467.2}
    scraper = AsteGiudiziarieSpA()
    assert scraper._parse_item(dati).offerta_minima is None
    assert scraper._parse_item({**dati, "offertaMinima": 45173.76}).offerta_minima == 45173.76
    lotto = _fondi_gruppo([
        {"id": "astegiudiziarie:123", "fonte": "astegiudiziarie", "tipo": "Locale commerciale"},
        {"id": "astalegale:B123", "fonte": "astalegale", "offerta_minima": 45173.76},
    ])
    assert lotto["offerta_minima"] == 45173.76
    assert _apply_filters([lotto], None, None, None, None, None, "b123") == [lotto]


def test_correzione_limitata_alla_vendita():
    vendita = {"data_asta": "2026-12-16", "offerta_minima": 45173.76}
    overrides = {"pvp:123": {"vendita": vendita}}
    lotto = {"id": "astegiudiziarie:456", "id_pvp": "123", "data_asta": "2026-12-16"}
    assert _merge_overrides(lotto, overrides)["offerta_minima"] == 45173.76
    assert "offerta_minima" not in _merge_overrides({**lotto, "data_asta": "2027-01-01"}, overrides)


def test_categoria_alberghiera_non_basta_per_identificare_un_immobile():
    categoria = "Commercio al dettaglio, ristorazione e industria alberghiera — "
    lotto = {"fonte": "astalegale", "tipo": "Locale commerciale"}
    assert not _is_immobile({**lotto, "titolo": categoria + "LOTTO 87A - MEDICINE BALL - 4kg"})
    assert _is_immobile({**lotto, "titolo": categoria + "Locale commerciale in via Roma"})


@pytest.mark.parametrize("contenuto", [b"[]", b"{}", b'{"items": null}', b"\xff"])
def test_catalogo_illeggibile(tmp_path, contenuto):
    path = tmp_path / "aste.json"
    path.write_bytes(contenuto)
    assert load_from_disk(path) == {"count": 0, "items": [], "updated_at": None}


@pytest.mark.parametrize("data", [None, "errata", 123])
def test_data_invalida_conserva_lotti_da_aggiornare(tmp_path, data):
    path = tmp_path / "aste.json"
    path.write_text(json.dumps({"items": [{"id": "a"}], "updated_at": data}))
    assert load_from_disk(path) == {"count": 1, "items": [{"id": "a"}], "updated_at": None}


def test_sostituzione_atomica_con_stesso_mtime(tmp_path):
    path = tmp_path / "aste.json"
    nuovo = tmp_path / "nuovo.json"
    dati = {"updated_at": "2026-01-01T00:30:00+01:00", "items": [{"id": "a"}]}
    path.write_text(json.dumps(dati))
    assert load_from_disk(path)["updated_at"] == "2025-12-31T23:30:00Z"
    nuovo.write_text(json.dumps({**dati, "items": [None, {"id": "b"}]}))
    os.utime(nuovo, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
    nuovo.replace(path)
    assert load_from_disk(path) == {"count": 1, "items": [{"id": "b"}], "updated_at": None}
