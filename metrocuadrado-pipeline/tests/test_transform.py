"""Transform de punta a punta sin red: dos corridas simuladas + un detalle."""

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from m2pipe import storage
from m2pipe.config import Config, SearchSpec
from m2pipe.crawl import detail_queue_sql
from m2pipe.detail_parser import extract_detail
from m2pipe.export import export_excel, export_parquet
from m2pipe.normalize import normalize_detail
from m2pipe.transform import transform

FIX = Path(__file__).parent / "fixtures"
COMBO = "bogota:apartamento:venta"
PKEY = "bogota_apartamento_venta"


def _write_run(cfg: Config, run_id: str, started: datetime, page: dict, complete: bool = True) -> None:
    storage.write_json_gz(storage.list_page_path(cfg.data_dir, run_id, PKEY, 0), page)
    n = len({x["midinmueble"] for x in page["results"]})
    storage.write_manifest(cfg.data_dir, run_id, {
        "run_id": run_id,
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": (started + timedelta(minutes=5)).isoformat(timespec="seconds"),
        "combos": [{
            "combo": COMBO, "base_total": n, "partitions_total": n,
            "partitions": [{"key": PKEY, "price_min": None, "price_max": None, "stratum": None, "total_hits": n}],
            "pages": 1, "pages_fetched": 1, "unique_ids": n, "coverage": 1.0, "complete": complete,
        }],
        "http_stats": {"requests": 2},
    })


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(searches=[SearchSpec(city="bogota", region="CUNDINAMARCA",
                                       property_types=["apartamento"], business_types=["venta"])],
                  root=tmp_path)


@pytest.fixture
def page() -> dict:
    return json.loads((FIX / "search_page.json").read_text(encoding="utf-8"))


def test_two_runs_history_and_detail(cfg, page):
    t0 = datetime(2026, 12, 1, 8, 0, 0)
    _write_run(cfg, "20261201_080000", t0, page)

    con = storage.connect(cfg.db_file)
    res = transform(con, cfg)
    assert res["runs_loaded"] == ["20261201_080000"]
    assert res["listings"] == 6 and res["active"] == 6

    row = con.execute("SELECT price, price_m2, area_m2, coord_source, lat FROM listings WHERE id='MC6775760'").fetchone()
    price, price_m2, area, coord_source, lat = row
    assert price_m2 == round(price / area)
    assert coord_source == "aprox_pois" and lat is not None
    assert con.execute("SELECT count(*) FROM features").fetchone()[0] > 20
    assert con.execute("SELECT count(*) FROM pois").fetchone()[0] > 10
    assert con.execute("SELECT count(*) FROM images").fetchone()[0] > 20
    # todos los activos están en la cola de detalle
    assert len(con.execute(detail_queue_sql(30)).fetchall()) == 6

    # Segunda corrida: un aviso baja de precio y otro desaparece
    page2 = copy.deepcopy(page)
    target = next(x for x in page2["results"] if x["midinmueble"] == "MC6775760")
    target["mvalorventa"] = int(target["mvalorventa"] * 0.9)
    gone = page2["results"].pop(0)["midinmueble"]
    _write_run(cfg, "20261208_080000", t0 + timedelta(days=7), page2)
    transform(con, cfg)

    r = con.execute("""SELECT price_dropped, price_dropped_last_run, price_change_pct, n_snapshots, first_price
                       FROM listings WHERE id='MC6775760'""").fetchone()
    assert r[0] is True and r[1] is True
    assert r[2] == pytest.approx(-10, abs=0.1)
    assert r[3] == 2
    assert con.execute("SELECT is_active FROM listings WHERE id=?", [gone]).fetchone()[0] is False
    assert con.execute("SELECT count(DISTINCT run_id) FROM listing_snapshots").fetchone()[0] == 2

    # Llega el detalle de un aviso: coordenadas exactas y deja la cola
    html = (FIX / "detail_inmueble.html").read_text(encoding="utf-8")
    det = normalize_detail(extract_detail(html))
    det["id"] = "MC6775760"
    lhash = con.execute("SELECT list_hash FROM listings WHERE id='MC6775760'").fetchone()[0]
    det.update(status="ok", fetched_at=datetime.now(), run_id="x", list_hash_at_fetch=lhash)
    storage.upsert_detail(con, det)
    transform(con, cfg)
    r = con.execute("SELECT coord_source, lat, contact_phone, detail_status FROM listings WHERE id='MC6775760'").fetchone()
    assert r[0] == "detalle" and r[1] == pytest.approx(4.6363273) and r[3] == "ok"
    queue_ids = {x[0] for x in con.execute(detail_queue_sql(30)).fetchall()}
    assert "MC6775760" not in queue_ids and gone not in queue_ids

    # Exportaciones
    xlsx = export_excel(con, cfg.export_dir)
    assert xlsx.exists() and xlsx.stat().st_size > 5_000
    import openpyxl
    wb = openpyxl.load_workbook(xlsx)
    assert {"Venta", "Arriendo", "Bajadas de precio", "Diccionario"} <= set(wb.sheetnames)
    assert wb["Bajadas de precio"].max_row == 2  # encabezado + 1 aviso
    for p in export_parquet(con, cfg.export_dir):
        assert p.exists()
    con.close()


def test_incomplete_run_does_not_deactivate(cfg, page):
    t0 = datetime(2026, 12, 1, 8, 0, 0)
    _write_run(cfg, "20261201_080000", t0, page)
    page2 = copy.deepcopy(page)
    page2["results"] = page2["results"][:2]
    _write_run(cfg, "20261202_080000", t0 + timedelta(days=1), page2, complete=False)
    con = storage.connect(cfg.db_file)
    transform(con, cfg)
    assert con.execute("SELECT count(*) FROM listings WHERE is_active").fetchone()[0] == 6
    con.close()


def test_venta_y_arriendo_listed_in_both_combos(cfg, page):
    """Un inmueble 'Venta y Arriendo' queda como dos avisos, cada uno con su precio."""
    item = copy.deepcopy(next(x for x in page["results"] if x["midinmueble"] == "MC6775760"))
    item["mtiponegocio"] = "Venta y Arriendo"
    item["mvalorarriendo"] = 4_500_000
    run_id, t0 = "20261201_080000", datetime(2026, 12, 1, 8, 0, 0)
    combos = []
    for business in ("venta", "arriendo"):
        key = f"bogota_apartamento_{business}"
        storage.write_json_gz(storage.list_page_path(cfg.data_dir, run_id, key, 0), {"results": [item]})
        combos.append({"combo": f"bogota:apartamento:{business}", "base_total": 1, "partitions_total": 1,
                       "partitions": [{"key": key, "total_hits": 1}], "complete": True})
    storage.write_manifest(cfg.data_dir, run_id, {"run_id": run_id, "started_at": t0.isoformat(),
                                                  "finished_at": t0.isoformat(), "combos": combos})
    con = storage.connect(cfg.db_file)
    transform(con, cfg)
    rows = dict(con.execute("SELECT business_type, price FROM listings WHERE id='MC6775760'").fetchall())
    assert rows == {"venta": item["mvalorventa"], "arriendo": 4_500_000}
    assert con.execute("SELECT DISTINCT business_type_raw FROM listings").fetchone()[0] == "venta y arriendo"
    # el detalle se pide una sola vez por inmueble
    assert len(con.execute(detail_queue_sql(30)).fetchall()) == 1
    # features/pois/images no se duplican
    n_feat = con.execute("SELECT count(*) FROM features").fetchone()[0]
    assert n_feat == len(json.loads(con.execute("SELECT featured_json FROM listings LIMIT 1").fetchone()[0]))
    con.close()
