"""Almacenamiento: archivos crudos (bronze) y base DuckDB (silver)."""

from __future__ import annotations

import gzip
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import duckdb

# ------------------------------------------------------------------ bronze


def new_run_id(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d_%H%M%S")


def run_dir(data_dir: Path, run_id: str) -> Path:
    return data_dir / "raw" / run_id


def write_json_gz(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False)
    tmp.replace(path)


def read_json_gz(path: Path) -> Any:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def write_text_gz(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(text)


def list_page_path(data_dir: Path, run_id: str, partition_key: str, from_: int) -> Path:
    return run_dir(data_dir, run_id) / "list" / partition_key / f"from_{from_:05d}.json.gz"


def iter_list_pages(data_dir: Path, run_id: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """(partition_key, respuesta) de todas las páginas guardadas de una corrida."""
    base = run_dir(data_dir, run_id) / "list"
    if not base.exists():
        return
    for part_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        for f in sorted(part_dir.glob("from_*.json.gz")):
            yield part_dir.name, read_json_gz(f)


def has_list_pages(data_dir: Path, run_id: str) -> bool:
    """False si la corrida no bajó listados o si sus crudos ya se podaron."""
    base = run_dir(data_dir, run_id) / "list"
    return base.exists() and any(base.glob("*/from_*.json.gz"))


def raw_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.exists() else 0


def prune_raw(data_dir: Path, keep: int | None, loaded: set[str] | None = None) -> list[str]:
    """Borra las páginas de listado de las corridas más viejas.

    Conserva las páginas de las ``keep`` corridas más recientes. De las demás
    borra solo ``list/``: el ``manifest.json`` y los detalles quedan. Solo poda
    corridas que ya están cargadas en la base (``loaded``), así la historia
    queda en DuckDB. ``keep=None`` no borra nada.
    """
    if keep is None or keep < 0:
        return []
    runs = [r for r in list_runs(data_dir) if has_list_pages(data_dir, r)]
    old = runs[: max(len(runs) - keep, 0)]
    pruned = []
    for run_id in old:
        if loaded is not None and run_id not in loaded:
            continue
        shutil.rmtree(run_dir(data_dir, run_id) / "list")
        pruned.append(run_id)
    return pruned


def detail_path(data_dir: Path, run_id: str, listing_id: str) -> Path:
    safe = listing_id.replace("/", "_")
    return run_dir(data_dir, run_id) / "detail" / f"{safe}.json.gz"


def write_manifest(data_dir: Path, run_id: str, manifest: dict[str, Any]) -> None:
    path = run_dir(data_dir, run_id) / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def read_manifest(data_dir: Path, run_id: str) -> dict[str, Any]:
    return json.loads((run_dir(data_dir, run_id) / "manifest.json").read_text(encoding="utf-8"))


def list_runs(data_dir: Path) -> list[str]:
    base = data_dir / "raw"
    if not base.exists():
        return []
    return sorted(p.name for p in base.iterdir() if (p / "manifest.json").exists())


# ------------------------------------------------------------------ silver

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        VARCHAR PRIMARY KEY,
    started_at    TIMESTAMP,
    finished_at   TIMESTAMP,
    complete      BOOLEAN,      -- false si se limitó con --max-pages o se cortó
    n_requests    INTEGER,
    n_items       INTEGER,
    manifest_json VARCHAR
);

CREATE TABLE IF NOT EXISTS run_combos (
    run_id         VARCHAR,
    combo          VARCHAR,     -- ciudad:tipo:negocio
    started_at     TIMESTAMP,
    complete       BOOLEAN,
    base_total     INTEGER,     -- totalHits de la consulta sin particionar
    partitions     INTEGER,
    partitions_total INTEGER,   -- suma de totalHits de las particiones
    unique_ids     INTEGER,     -- avisos distintos efectivamente descargados
    coverage       DOUBLE,      -- unique_ids / base_total
    PRIMARY KEY (run_id, combo)
);

CREATE TABLE IF NOT EXISTS details (
    id                   VARCHAR PRIMARY KEY,
    status               VARCHAR,   -- ok | not_found | parse_error
    fetched_at           TIMESTAMP,
    run_id               VARCHAR,
    list_hash_at_fetch   VARCHAR,
    lat                  DOUBLE,
    lon                  DOUBLE,
    contact_phone        VARCHAR,
    whatsapp             VARCHAR,
    company_name         VARCHAR,
    company_link         VARCHAR,
    agent_json           VARCHAR,
    built_time           VARCHAR,
    stratum_detail       INTEGER,
    admin_fee_detail     BIGINT,
    video                VARCHAR,
    deliver_date         VARCHAR,
    price_from           BIGINT,
    price_up             BIGINT,
    sales_room_address   VARCHAR,
    housing_project_type VARCHAR,
    n_images_detail      INTEGER,
    amenities_detail     VARCHAR,
    featured_groups_json VARCHAR
);
"""

DETAIL_COLUMNS = [
    "id", "status", "fetched_at", "run_id", "list_hash_at_fetch", "lat", "lon",
    "contact_phone", "whatsapp", "company_name", "company_link", "agent_json",
    "built_time", "stratum_detail", "admin_fee_detail", "video", "deliver_date",
    "price_from", "price_up", "sales_room_address", "housing_project_type",
    "n_images_detail", "amenities_detail", "featured_groups_json",
]


def connect(db_file: Path, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    db_file.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_file), read_only=read_only)
    if not read_only:
        con.execute(SCHEMA)
    return con


def table_exists(con: duckdb.DuckDBPyConnection, name: str) -> bool:
    return bool(
        con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [name]
        ).fetchone()[0]
    )


def upsert_detail(con: duckdb.DuckDBPyConnection, row: dict[str, Any]) -> None:
    values = [row.get(c) for c in DETAIL_COLUMNS]
    placeholders = ", ".join("?" for _ in DETAIL_COLUMNS)
    con.execute("DELETE FROM details WHERE id = ?", [row["id"]])
    con.execute(f"INSERT INTO details ({', '.join(DETAIL_COLUMNS)}) VALUES ({placeholders})", values)
