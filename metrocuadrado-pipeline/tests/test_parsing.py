import json
from pathlib import Path

import pytest

from m2pipe.detail_parser import extract_detail
from m2pipe.normalize import (
    feature_columns,
    list_hash,
    normalize_detail,
    normalize_feature_key,
    normalize_list_item,
    parse_featured,
    to_int,
)
from m2pipe.rsc import find_value_after_key, flight_payload

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def search_page() -> dict:
    return json.loads((FIX / "search_page.json").read_text(encoding="utf-8"))


def test_search_page_shape(search_page):
    assert search_page["totalHits"] > 0
    assert len(search_page["results"]) == 6
    assert search_page["filters"]["size"] == 50


def test_normalize_list_item_usado(search_page):
    item = next(x for x in search_page["results"] if x["midinmueble"] == "MC6775760")
    rec = normalize_list_item(item)
    assert rec["id"] == "MC6775760"
    assert rec["url"].startswith("https://www.metrocuadrado.com/inmueble/")
    assert rec["business_type"] == "venta"
    assert rec["property_type"] == "Apartamento"
    assert rec["price"] == rec["price_sale"] and rec["price"] > 0
    assert rec["is_project"] is False
    assert isinstance(rec["rooms"], int)
    assert rec["lat_approx"] is not None and 4 < rec["lat_approx"] < 5  # Bogotá
    assert rec["lon_approx"] is not None and -75 < rec["lon_approx"] < -73
    assert json.loads(rec["featured_json"])  # dict no vacío
    assert len(rec["list_hash"]) == 16


def test_normalize_list_item_proyecto(search_page):
    item = search_page["results"][0]
    rec = normalize_list_item(item)
    assert rec["is_project"] is True
    assert rec["project_name"]


def test_list_hash_changes_with_price(search_page):
    item = dict(search_page["results"][4])
    h1 = list_hash(item)
    item["mvalorventa"] = (item.get("mvalorventa") or 0) + 1_000_000
    assert list_hash(item) != h1


def test_featured_parsing():
    f = parse_featured([" ascensor:S", "conCocinaIntegral_o:S", "conVigilancia-cb:S", "nroPiso:17",
                        "tiempoConstruido:Entre 10 y 20 años", "terrazaBalcon:Terraza", "basura"])
    assert f["ascensor"] == "S"
    assert f["conCocinaIntegral"] == "S"
    assert f["conVigilancia"] == "S"
    cols = feature_columns(f)
    assert cols["piso"] == 17
    assert cols["antiguedad"] == "Entre 10 y 20 años"
    assert cols["ascensor"] is True
    assert cols["porteria_vigilancia"] is True
    assert cols["terraza"] is True and cols["balcon"] is False
    assert cols["piscina"] is False


@pytest.mark.parametrize(
    "raw,expected",
    [("3", 3), ("5+", 5), (203800, 203800), ("203800.0", 203800), (None, None), ("", None), ("abc", None)],
)
def test_to_int(raw, expected):
    assert to_int(raw) == expected


def test_normalize_feature_key():
    assert normalize_feature_key("conParqueaderoVisitantes_o") == "conParqueaderoVisitantes"
    assert normalize_feature_key("conZonaLavanderia-cb") == "conZonaLavanderia"


def test_flight_payload_listing_has_no_next_data():
    html = (FIX / "detail_inmueble.html").read_text(encoding="utf-8")
    assert "__NEXT_DATA__" not in html
    payload = flight_payload(html)
    assert '"propertyId"' in payload
    assert find_value_after_key(payload, "propertyId") == "MC7289436"


def test_extract_detail_inmueble():
    html = (FIX / "detail_inmueble.html").read_text(encoding="utf-8")
    d = extract_detail(html, "MC7289436")
    assert d is not None
    rec = normalize_detail(d)
    assert rec["id"] == "MC7289436"
    assert rec["lat"] == pytest.approx(4.6363273)
    assert rec["lon"] == pytest.approx(-74.154106)
    assert rec["admin_fee_detail"] == 203800
    assert rec["stratum_detail"] == 3
    assert rec["built_time"] == "Entre 10 y 20 años"
    assert rec["contact_phone"] == "3000000000"  # anonimizado en el fixture
    assert "Ascensor" in rec["amenities_detail"]
    assert rec["n_images_detail"] == 20


def test_extract_detail_proyecto():
    html = (FIX / "detail_proyecto.html").read_text(encoding="utf-8")
    d = extract_detail(html, "20028-C0003-04")
    rec = normalize_detail(d)
    assert rec["company_name"] == "CONSTRUCCIONES PLANIFICADAS SAS"
    assert rec["price_from"] < rec["price_up"]
    assert rec["deliver_date"] == "30-12-2029"


def test_extract_detail_wrong_id_returns_none():
    html = (FIX / "detail_inmueble.html").read_text(encoding="utf-8")
    assert extract_detail(html, "NO-EXISTE") is None
