import pandas as pd
import pytest

pytest.importorskip("dash")

from m2pipe.dash_app import filter_df  # noqa: E402


@pytest.fixture
def df() -> pd.DataFrame:
    rows = [
        dict(id="A", business_type="venta", property_type="Apartamento", price=500e6, price_m2=7e6, area_m2=70,
             admin_fee=400_000, rooms=3, bathrooms=2, garages=1, piso=8, stratum=4, zone="Norte",
             neighborhood="Cedritos", common_neighborhood="Cedritos", antiguedad="Entre 5 y 10 años",
             owner_type="Inmobiliaria", condition="Usado", ascensor=True, piscina=False,
             description_lc="apartamento remodelado con vista", price_dropped=True, coord_source="detalle",
             is_project=False, is_new=True, days_seen=3),
        dict(id="B", business_type="venta", property_type="Casa", price=900e6, price_m2=5e6, area_m2=180,
             admin_fee=None, rooms=4, bathrooms=3, garages=2, piso=None, stratum=3, zone="Suba",
             neighborhood="Niza", common_neighborhood="Niza", antiguedad="Más de 20 años",
             owner_type="Persona natural", condition="Usado", ascensor=False, piscina=False,
             description_lc="casa amplia", price_dropped=False, coord_source="aprox_pois", is_project=False,
             is_new=True, days_seen=20),
        dict(id="C", business_type="arriendo", property_type="Apartamento", price=3e6, price_m2=50_000,
             area_m2=60, admin_fee=300_000, rooms=2, bathrooms=2, garages=1, piso=2, stratum=4, zone="Norte",
             neighborhood="Cedritos", common_neighborhood="Cedritos", antiguedad="Entre 0 y 5 años",
             owner_type="Inmobiliaria", condition="Nuevo", ascensor=True, piscina=True,
             description_lc="nuevo", price_dropped=False, coord_source="detalle", is_project=True,
             is_new=None, days_seen=1),
    ]
    return pd.DataFrame(rows)


def ids(d: pd.DataFrame) -> list[str]:
    return sorted(d["id"])


def test_business_only(df):
    assert ids(filter_df(df, {"business": "venta"})) == ["A", "B"]
    assert ids(filter_df(df, {"business": "arriendo"})) == ["C"]


def test_numeric_ranges(df):
    assert ids(filter_df(df, {"business": "venta", "price_max": 600e6})) == ["A"]
    assert ids(filter_df(df, {"business": "venta", "pm2_min": 6e6})) == ["A"]
    assert ids(filter_df(df, {"business": "venta", "area_min": 100})) == ["B"]
    # admin vacío cuenta como 0 para "admin máx"
    assert ids(filter_df(df, {"business": "venta", "admin_max": 100_000})) == ["B"]
    assert ids(filter_df(df, {"business": "venta", "floor_min": 5})) == ["A"]


def test_categorical_and_amenities(df):
    assert ids(filter_df(df, {"business": "venta", "stratum": [4]})) == ["A"]
    assert ids(filter_df(df, {"business": "venta", "amen": ["ascensor"]})) == ["A"]
    assert ids(filter_df(df, {"business": "venta", "owner": ["Persona natural"]})) == ["B"]
    assert ids(filter_df(df, {"business": "venta", "hood": ["Niza"]})) == ["B"]


def test_text_and_flags(df):
    assert ids(filter_df(df, {"business": "venta", "text": "remodelado vista"})) == ["A"]
    assert ids(filter_df(df, {"business": "venta", "flags": ["dropped"]})) == ["A"]
    assert ids(filter_df(df, {"business": "venta", "flags": ["exact"]})) == ["A"]
    # "Nuevo": is_new y visto hace ≤ 7 días (B es nuevo pero de hace 20 días)
    assert ids(filter_df(df, {"business": "venta", "flags": ["new"]})) == ["A"]
    assert ids(filter_df(df, {"business": "arriendo", "flags": ["new"]})) == []
    # "Ocultar datos dudosos" (activo por defecto en la app)
    d2 = df.assign(data_suspect=[False, True, None])
    assert ids(filter_df(d2, {"business": "venta", "flags": ["clean"]})) == ["A"]
    assert ids(filter_df(d2, {"business": "venta"})) == ["A", "B"]
    assert ids(filter_df(df, {"business": "arriendo", "flags": ["noproj"]})) == []
