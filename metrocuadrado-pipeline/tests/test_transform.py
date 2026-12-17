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
    assert con.execute("SELECT count(*) FROM listings WHERE data_suspect").fetchone()[0] == 0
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
    assert n_feat == len(json.loads(con.execute("SELECT featured_json FROM item_versions LIMIT 1").fetchone()[0]))
    con.close()


def test_history_versions_are_not_duplicated(cfg, page):
    """Dos corridas idénticas: 2 snapshots por aviso pero 1 versión; un cambio de precio suma 1."""
    t0 = datetime(2026, 12, 1, 8, 0, 0)
    _write_run(cfg, "20261201_080000", t0, page)
    page2 = copy.deepcopy(page)
    for x in page2["results"]:  # n_contacts cambia seguido y no debe crear versión nueva
        x["mnumero_contactos"] = 99
    _write_run(cfg, "20261202_080000", t0 + timedelta(days=1), page2)
    con = storage.connect(cfg.db_file)
    transform(con, cfg)
    assert con.execute("SELECT count(*) FROM list_items").fetchone()[0] == 12
    assert con.execute("SELECT count(*) FROM item_versions").fetchone()[0] == 6
    # list_items quedó liviana: sin texto
    cols = {r[0] for r in con.execute("DESCRIBE list_items").fetchall()}
    assert "description" not in cols and "version_hash" in cols

    page3 = copy.deepcopy(page)
    target = next(x for x in page3["results"] if x["midinmueble"] == "MC6775760")
    target["mvalorventa"] = int(target["mvalorventa"] * 0.95)
    _write_run(cfg, "20261203_080000", t0 + timedelta(days=2), page3)
    transform(con, cfg)
    assert con.execute("SELECT count(*) FROM item_versions").fetchone()[0] == 7
    assert con.execute("SELECT n_snapshots FROM listings WHERE id='MC6775760'").fetchone()[0] == 3
    # la descripción y las características siguen llegando a listings / features
    assert con.execute("SELECT count(*) FROM listings WHERE description IS NOT NULL").fetchone()[0] == 6
    assert con.execute("SELECT count(*) FROM features").fetchone()[0] > 20
    # --force recarga todo sin dejar versiones huérfanas ni duplicadas
    transform(con, cfg, force=True)
    assert con.execute("SELECT count(*) FROM item_versions").fetchone()[0] == 7
    assert con.execute("SELECT count(*) FROM list_items").fetchone()[0] == 18
    con.close()


def test_is_new_uses_first_complete_run(cfg, page):
    """Lo de la primera corrida completa no es "nuevo", aunque antes haya una parcial."""
    t0 = datetime.now().replace(microsecond=0) - timedelta(days=3)
    partial = copy.deepcopy(page)
    partial["results"] = partial["results"][:2]
    _write_run(cfg, "20261201_080000", t0, partial, complete=False)
    base = copy.deepcopy(page)
    newcomer = base["results"].pop()
    _write_run(cfg, "20261202_080000", t0 + timedelta(days=1), base)
    _write_run(cfg, "20261203_080000", t0 + timedelta(days=2), page)
    con = storage.connect(cfg.db_file)
    transform(con, cfg)
    new_ids = [r[0] for r in con.execute("SELECT id FROM listings WHERE is_new").fetchall()]
    assert new_ids == [newcomer["midinmueble"]]
    xlsx = export_excel(con, cfg.export_dir)
    import openpyxl
    wb = openpyxl.load_workbook(xlsx, read_only=True)
    assert wb["Nuevos 7 días"].max_row == 2  # encabezado + el aviso nuevo
    con.close()


def test_pruned_raw_keeps_history(cfg, page):
    """Si se podan los crudos de una corrida, --force no borra su historia."""
    t0 = datetime(2026, 12, 1, 8, 0, 0)
    for i in range(3):
        _write_run(cfg, f"2026120{i + 1}_080000", t0 + timedelta(days=i), page)
    con = storage.connect(cfg.db_file)
    transform(con, cfg)
    loaded = {r[0] for r in con.execute("SELECT run_id FROM runs").fetchall()}
    pruned = storage.prune_raw(cfg.data_dir, keep=1, loaded=loaded)
    assert pruned == ["20261201_080000", "20261202_080000"]
    run1 = storage.run_dir(cfg.data_dir, "20261201_080000")
    assert (run1 / "manifest.json").exists() and not (run1 / "list").exists()
    assert storage.has_list_pages(cfg.data_dir, "20261203_080000")

    res = transform(con, cfg, force=True)
    assert res["runs_loaded"] == ["20261203_080000"]
    assert con.execute("SELECT count(*) FROM list_items").fetchone()[0] == 18
    assert con.execute("SELECT count(DISTINCT run_id) FROM listing_snapshots").fetchone()[0] == 3
    assert con.execute("SELECT max(n_snapshots) FROM listings").fetchone()[0] == 3
    # keep=None no poda nada; una corrida sin cargar nunca se poda
    assert storage.prune_raw(cfg.data_dir, keep=None) == []
    _write_run(cfg, "20261204_080000", t0 + timedelta(days=3), page)
    assert storage.prune_raw(cfg.data_dir, keep=0, loaded=loaded) == ["20261203_080000"]
    assert storage.has_list_pages(cfg.data_dir, "20261204_080000")
    con.close()


def test_migrates_wide_list_items(cfg, page):
    """Una base con el list_items ancho de antes se convierte y se recarga desde los crudos."""
    _write_run(cfg, "20261201_080000", datetime(2026, 12, 1, 8, 0, 0), page)
    con = storage.connect(cfg.db_file)
    con.execute("CREATE TABLE list_items (run_id VARCHAR, id VARCHAR, description VARCHAR)")
    con.execute("INSERT INTO list_items VALUES ('20261201_080000', 'X', 'viejo')")
    con.execute("INSERT INTO runs (run_id) VALUES ('20261201_080000')")
    res = transform(con, cfg)
    assert res["runs_loaded"] == ["20261201_080000"]
    assert res["listings"] == 6
    assert con.execute("SELECT count(*) FROM item_versions").fetchone()[0] == 6
    con.close()
