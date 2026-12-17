"""Transformación: crudos → tablas DuckDB normalizadas, historial y derivados."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime

import duckdb
import pandas as pd

from . import storage
from .config import Config
from .normalize import AMENITY_FLAGS, normalize_list_item

log = logging.getLogger(__name__)

# Esquema explícito de un aviso normalizado. Se guarda una sola vez por versión
# distinta en ``item_versions``; cada corrida solo agrega filas livianas a
# ``list_items`` (aviso × corrida) que apuntan a su versión.
LIST_ITEM_COLUMNS: dict[str, str] = {
    "run_id": "VARCHAR",
    "combo": "VARCHAR",
    "partition_key": "VARCHAR",
    "seen_at": "TIMESTAMP",
    "id": "VARCHAR",
    "url": "VARCHAR",
    "title": "VARCHAR",
    "property_type": "VARCHAR",
    "business_type": "VARCHAR",       # negocio de la búsqueda: venta | arriendo
    "business_type_raw": "VARCHAR",   # lo que dice el aviso: venta | arriendo | venta y arriendo
    "is_project": "BOOLEAN",
    "project_name": "VARCHAR",
    "price_sale": "BIGINT",
    "price_rent": "BIGINT",
    "price": "BIGINT",
    "admin_fee": "BIGINT",
    "area_m2": "DOUBLE",
    "area_built_m2": "DOUBLE",
    "area_private_m2": "DOUBLE",
    "rooms": "INTEGER",
    "bathrooms": "INTEGER",
    "garages": "INTEGER",
    "stratum": "INTEGER",
    "city": "VARCHAR",
    "zone": "VARCHAR",
    "neighborhood": "VARCHAR",
    "common_neighborhood": "VARCHAR",
    "condition": "VARCHAR",
    "category": "VARCHAR",
    "owner_type": "VARCHAR",
    "offerer": "VARCHAR",
    "company_id": "VARCHAR",
    "n_contacts": "INTEGER",
    "has_whatsapp": "BOOLEAN",
    "has_phone": "BOOLEAN",
    "approx_location": "BOOLEAN",
    "n_photos": "INTEGER",
    "image_url": "VARCHAR",
    "description": "VARCHAR",
    "lat_approx": "DOUBLE",
    "lon_approx": "DOUBLE",
    "featured_json": "VARCHAR",
    "geopoints_json": "VARCHAR",
    "photos_json": "VARCHAR",
    "list_hash": "VARCHAR",
    "piso": "INTEGER",
    "antiguedad": "VARCHAR",
    "vista": "VARCHAR",
    "terraza_balcon": "VARCHAR",
    "area_terraza_m2": "DOUBLE",
    "tipo_garaje": "VARCHAR",
    "parqueadero_cubierto": "VARCHAR",
    "n_depositos": "INTEGER",
    "n_ascensores": "INTEGER",
    "tipo_cocina": "VARCHAR",
    "tipo_piso": "VARCHAR",
    "tipo_calentador": "VARCHAR",
    "tipo_estufa": "VARCHAR",
    "vigilancia_24h": "BOOLEAN",
    "terraza": "BOOLEAN",
    "balcon": "BOOLEAN",
    **{name: "BOOLEAN" for name in AMENITY_FLAGS},
}

# Lo que varía entre corridas sin que el aviso cambie: no entra en la versión.
RUN_FIELDS = ("run_id", "combo", "partition_key", "seen_at", "n_contacts")

# list_items: una fila liviana por aviso y corrida.
SNAPSHOT_COLUMNS: dict[str, str] = {
    "run_id": "VARCHAR",
    "combo": "VARCHAR",
    "partition_key": "VARCHAR",
    "seen_at": "TIMESTAMP",
    "id": "VARCHAR",
    "business_type": "VARCHAR",
    "version_hash": "VARCHAR",
    "list_hash": "VARCHAR",
    "price": "BIGINT",
    "admin_fee": "BIGINT",
    "n_contacts": "INTEGER",
}

# item_versions: el registro completo, una vez por versión distinta.
VERSION_COLUMNS: dict[str, str] = {
    "version_hash": "VARCHAR",
    **{c: t for c, t in LIST_ITEM_COLUMNS.items() if c not in RUN_FIELDS},
}


def version_hash(rec: dict) -> str:
    """Huella del registro normalizado sin los datos propios de la corrida."""
    payload = {c: rec.get(c) for c in VERSION_COLUMNS if c != "version_hash"}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _ensure_table(con: duckdb.DuckDBPyConnection, name: str, columns: dict[str, str]) -> None:
    cols = ",\n    ".join(f'"{c}" {t}' for c, t in columns.items())
    con.execute(f"CREATE TABLE IF NOT EXISTS {name} (\n    {cols}\n)")
    # Evolución de esquema: agrega columnas nuevas si el código creció.
    existing = {r[0] for r in con.execute(f"DESCRIBE {name}").fetchall()}
    for c, t in columns.items():
        if c not in existing:
            con.execute(f'ALTER TABLE {name} ADD COLUMN "{c}" {t}')


def _ensure_tables(con: duckdb.DuckDBPyConnection) -> bool:
    """Crea ``list_items`` e ``item_versions``. Devuelve True si migró el esquema viejo.

    Hasta la versión anterior ``list_items`` guardaba el registro completo en cada
    corrida. Si se encuentra ese esquema ancho se borra y hay que recargar todas
    las corridas desde los crudos.
    """
    migrated = False
    if storage.table_exists(con, "list_items"):
        existing = {r[0] for r in con.execute("DESCRIBE list_items").fetchall()}
        if "description" in existing:
            log.warning(
                "list_items tiene el esquema viejo (registro completo por corrida): "
                "lo convierto a item_versions + list_items y recargo las corridas desde data/raw"
            )
            con.execute("DROP VIEW IF EXISTS listing_snapshots")
            con.execute("DROP TABLE list_items")
            con.execute("DROP TABLE IF EXISTS item_versions")
            migrated = True
    _ensure_table(con, "list_items", SNAPSHOT_COLUMNS)
    _ensure_table(con, "item_versions", VERSION_COLUMNS)
    return migrated


def _insert_df(con: duckdb.DuckDBPyConnection, table: str, columns: dict[str, str], df: pd.DataFrame,
               where: str = "") -> None:
    for c in columns:
        if c not in df.columns:
            df[c] = None
    con.register("df_in", df)
    try:
        select = ", ".join(f'CAST("{c}" AS {t}) AS "{c}"' for c, t in columns.items())
        con.execute(f"INSERT INTO {table} BY NAME SELECT {select} FROM df_in {where}")
    finally:
        con.unregister("df_in")


def load_run(con: duckdb.DuckDBPyConnection, cfg: Config, run_id: str) -> int | None:
    """Carga (o recarga) los avisos de una corrida.

    Devuelve el número de avisos, o ``None`` si la corrida ya no tiene sus páginas
    de listado (crudos podados): en ese caso no toca lo que ya hay en la base.
    """
    _ensure_tables(con)
    if not storage.has_list_pages(cfg.data_dir, run_id):
        return None
    manifest = storage.read_manifest(cfg.data_dir, run_id)
    key_to_combo = {p["key"]: c["combo"] for c in manifest["combos"] for p in c["partitions"]}
    seen_at = datetime.fromisoformat(manifest["started_at"])

    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    per_combo: dict[str, set[str]] = {}
    for part_key, data in storage.iter_list_pages(cfg.data_dir, run_id):
        combo = key_to_combo.get(part_key)
        if combo is None:  # partición de una corrida cortada antes de escribir el manifest
            combo = ":".join(part_key.split("_")[:3])
        business = combo.split(":")[-1]
        for item in data.get("results") or []:
            try:
                rec = normalize_list_item(item, business=business)
            except Exception as exc:  # un ítem raro no debe tumbar la carga
                log.warning("No pude normalizar un ítem de %s: %s", part_key, exc)
                continue
            if not rec["id"] or (rec["id"], business) in seen:
                continue
            seen.add((rec["id"], business))
            per_combo.setdefault(combo, set()).add(rec["id"])
            rec.update(run_id=run_id, combo=combo, partition_key=part_key, seen_at=seen_at)
            rec["version_hash"] = version_hash(rec)
            rows.append(rec)

    con.execute("BEGIN")
    try:
        con.execute("DELETE FROM list_items WHERE run_id = ?", [run_id])
        if rows:
            df = pd.DataFrame(rows)
            versions = df.drop_duplicates("version_hash")[[c for c in VERSION_COLUMNS if c in df.columns]]
            _insert_df(con, "item_versions", VERSION_COLUMNS, versions,
                       where="WHERE version_hash NOT IN (SELECT version_hash FROM item_versions)")
            _insert_df(con, "list_items", SNAPSHOT_COLUMNS,
                       df[[c for c in SNAPSHOT_COLUMNS if c in df.columns]].copy())

        finished = manifest.get("finished_at")
        con.execute("DELETE FROM runs WHERE run_id = ?", [run_id])
        con.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                run_id,
                seen_at,
                datetime.fromisoformat(finished) if finished else None,
                bool(finished) and all(c["complete"] for c in manifest["combos"]),
                (manifest.get("http_stats") or {}).get("requests"),
                len(rows),
                json.dumps(manifest, ensure_ascii=False),
            ],
        )
        con.execute("DELETE FROM run_combos WHERE run_id = ?", [run_id])
        for c in manifest["combos"]:
            unique = len(per_combo.get(c["combo"], set()))
            con.execute(
                "INSERT INTO run_combos VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run_id,
                    c["combo"],
                    seen_at,
                    bool(finished) and c["complete"],
                    c["base_total"],
                    len(c["partitions"]),
                    c["partitions_total"],
                    unique,
                    unique / c["base_total"] if c["base_total"] else None,
                ],
            )
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(rows)


def load_pending_runs(con: duckdb.DuckDBPyConnection, cfg: Config, force: bool = False) -> list[str]:
    """Carga las corridas crudas que todavía no están en la base."""
    if _ensure_tables(con):
        force = True
    loaded = {r[0] for r in con.execute("SELECT run_id FROM runs").fetchall()}
    done = []
    for run_id in storage.list_runs(cfg.data_dir):
        if not (force or run_id not in loaded):
            continue
        n = load_run(con, cfg, run_id)
        if n is None:
            if run_id in loaded:
                log.info("Corrida %s sin páginas de listado (crudos podados): queda como está en la base", run_id)
            else:
                log.warning("Corrida %s sin páginas de listado y sin datos en la base: la salto", run_id)
            continue
        log.info("Corrida %s cargada: %d avisos", run_id, n)
        done.append(run_id)
    if done:
        # Versiones que ya ninguna corrida usa (p. ej. tras recargar con otra normalización)
        con.execute("""
            DELETE FROM item_versions
            WHERE version_hash NOT IN (SELECT DISTINCT version_hash FROM list_items)
        """)
    return done


# --------------------------------------------------------------- capa actual

_POI_STRUCT = '[{"name":"VARCHAR","address":"VARCHAR","latitude":"VARCHAR","longitude":"VARCHAR"}]'

BUILD_SQL = f"""
CREATE OR REPLACE MACRO haversine_m(lat1, lon1, lat2, lon2) AS
    2 * 6371000 * asin(sqrt(
        pow(sin(radians(lat2 - lat1) / 2), 2) +
        cos(radians(lat1)) * cos(radians(lat2)) * pow(sin(radians(lon2 - lon1) / 2), 2)
    ));

CREATE OR REPLACE VIEW listing_snapshots AS
SELECT li.run_id, r.started_at AS seen_at, li.id, li.business_type, li.combo, li.price, li.admin_fee,
       li.n_contacts, li.list_hash, li.version_hash
FROM list_items li JOIN runs r USING (run_id);

-- Historial completo: fila liviana de la corrida + su versión del aviso.
CREATE OR REPLACE TEMP TABLE _snap AS
SELECT li.run_id, li.combo, li.partition_key, li.seen_at, li.n_contacts,
       v.*,
       r.started_at AS run_started_at
FROM list_items li
JOIN item_versions v USING (version_hash)
JOIN runs r USING (run_id);

-- Un aviso = (id, negocio). Un inmueble "venta y arriendo" queda dos veces.
CREATE OR REPLACE TEMP TABLE _latest AS
SELECT * FROM _snap
QUALIFY row_number() OVER (PARTITION BY id, business_type ORDER BY run_started_at DESC) = 1;

-- Una fila por inmueble para las tablas que no dependen del negocio.
CREATE OR REPLACE TEMP TABLE _latest_id AS
SELECT * FROM _latest
QUALIFY row_number() OVER (PARTITION BY id ORDER BY run_started_at DESC, business_type) = 1;

CREATE OR REPLACE TABLE pois AS
SELECT id,
       p.name, p.address,
       TRY_CAST(p.latitude AS DOUBLE) AS lat,
       TRY_CAST(p.longitude AS DOUBLE) AS lon,
       CASE
         WHEN regexp_matches(lower(p.name), 'transmilenio|estaci[oó]n|portal |paradero|alimentador|sitp|metro ') THEN 'transporte'
         WHEN regexp_matches(lower(p.name), 'colegio|jard[ií]n|universidad|escuela|liceo|gimnasio |^ied |instituto') THEN 'educacion'
         WHEN regexp_matches(lower(p.name), 'centro comercial|c\\.c\\.|mall') THEN 'centro_comercial'
         WHEN regexp_matches(lower(p.name), 'parque') THEN 'parque'
         WHEN regexp_matches(lower(p.name), 'droguer|drogas|farma') THEN 'drogueria'
         WHEN regexp_matches(lower(p.name), 'd1|ara |[eé]xito|carulla|jumbo|ol[ií]mpica|tiendas|supermerc|justo y bueno|metro$|makro|colsubsidio|surtimax') THEN 'supermercado'
         WHEN regexp_matches(lower(p.name), 'hospital|cl[ií]nica|eps|ips|m[eé]dic') THEN 'salud'
         ELSE 'otro'
       END AS kind
FROM (
    SELECT id, unnest(from_json(geopoints_json, '{_POI_STRUCT}')) AS p
    FROM _latest_id
    WHERE geopoints_json IS NOT NULL AND geopoints_json <> '[]'
);

CREATE OR REPLACE TABLE features AS
SELECT id, e.key AS key, e.value AS value
FROM (
    SELECT id, unnest(map_entries(CAST(featured_json::JSON AS MAP(VARCHAR, VARCHAR)))) AS e
    FROM _latest_id
    WHERE featured_json IS NOT NULL AND featured_json <> '{{}}'
);

CREATE OR REPLACE TABLE images AS
SELECT id, idx, photo,
       'https://multimedia.metrocuadrado.com/' || id || '/' || photo || '_x.jpg' AS url
FROM (
    SELECT id,
           unnest(from_json(photos_json, '["VARCHAR"]')) AS photo,
           generate_subscripts(from_json(photos_json, '["VARCHAR"]'), 1) AS idx
    FROM _latest_id
    WHERE photos_json IS NOT NULL AND photos_json <> '[]'
);

CREATE OR REPLACE TABLE listings AS
WITH hist AS (
    SELECT id, business_type,
           min(run_started_at) AS first_seen_at,
           max(run_started_at) AS last_seen_at,
           count(*)            AS n_snapshots,
           arg_min(price, run_started_at) AS first_price,
           max(price)          AS max_price,
           min(price)          AS min_price
    FROM _snap GROUP BY id, business_type
),
prev AS (
    SELECT id, business_type, price AS prev_price FROM _snap
    QUALIFY row_number() OVER (PARTITION BY id, business_type ORDER BY run_started_at DESC) = 2
),
last_complete AS (
    SELECT combo, max(started_at) AS last_complete_at
    FROM run_combos WHERE complete GROUP BY combo
),
-- La primera corrida completa de cada combinación es la línea base para "nuevo".
first_complete AS (
    SELECT combo, min(started_at) AS first_complete_at
    FROM run_combos WHERE complete GROUP BY combo
),
base AS (
    SELECT
        -- Los JSON crudos ya están desplegados en features / pois / images (y en item_versions).
        l.* EXCLUDE (run_started_at, admin_fee, stratum, partition_key, seen_at, version_hash,
                     featured_json, geopoints_json, photos_json),
        coalesce(l.admin_fee, d.admin_fee_detail)       AS admin_fee,
        coalesce(l.stratum, d.stratum_detail)           AS stratum,
        h.first_seen_at, h.last_seen_at, h.n_snapshots, h.first_price, h.max_price, h.min_price,
        p.prev_price,
        (lc.last_complete_at IS NULL OR h.last_seen_at >= lc.last_complete_at) AS is_active,
        (fc.first_complete_at IS NOT NULL AND h.first_seen_at > fc.first_complete_at) AS is_new,
        d.status       AS detail_status,
        d.fetched_at   AS detail_fetched_at,
        coalesce(d.lat, l.lat_approx) AS lat,
        coalesce(d.lon, l.lon_approx) AS lon,
        CASE WHEN d.lat IS NOT NULL THEN 'detalle'
             WHEN l.lat_approx IS NOT NULL THEN 'aprox_pois' END AS coord_source,
        d.contact_phone, d.whatsapp, d.company_name, d.company_link, d.built_time,
        d.video, d.deliver_date, d.price_from, d.price_up, d.sales_room_address,
        d.housing_project_type, d.amenities_detail
    FROM _latest l
    JOIN hist h USING (id, business_type)
    LEFT JOIN prev p USING (id, business_type)
    LEFT JOIN last_complete lc ON lc.combo = l.combo
    LEFT JOIN first_complete fc ON fc.combo = l.combo
    LEFT JOIN details d ON d.id = l.id
),
transporte AS (
    SELECT b.id, b.business_type, min(haversine_m(b.lat, b.lon, po.lat, po.lon)) AS dist_transporte_m
    FROM base b JOIN pois po ON po.id = b.id AND po.kind = 'transporte'
    WHERE b.lat IS NOT NULL AND po.lat IS NOT NULL
    GROUP BY b.id, b.business_type
)
SELECT
    b.*,
    round(b.price / nullif(coalesce(b.area_private_m2, b.area_m2, b.area_built_m2), 0)) AS price_m2,
    round(b.price / nullif(b.area_built_m2, 0))                                         AS price_m2_built,
    round(b.admin_fee / nullif(coalesce(b.area_private_m2, b.area_m2, b.area_built_m2), 0)) AS admin_m2,
    CASE WHEN b.business_type = 'arriendo' THEN b.price + coalesce(b.admin_fee, 0) END AS monthly_total,
    date_diff('day', b.first_seen_at, now()::TIMESTAMP)                                  AS days_seen,
    round(100.0 * (b.price - b.first_price) / nullif(b.first_price, 0), 1)              AS price_change_pct,
    (b.price < b.max_price)                                                              AS price_dropped,
    (b.prev_price IS NOT NULL AND b.price < b.prev_price)                                AS price_dropped_last_run,
    (b.owner_type IN ('Inmobiliaria', 'Constructora'))                                   AS is_agency,
    (b.video IS NOT NULL)                                                                AS has_video,
    round(t.dist_transporte_m)                                                           AS dist_transporte_m,
    -- Precio o área imposibles (errores de digitación del anunciante): se marcan, no se borran.
    CASE
      WHEN coalesce(b.area_private_m2, b.area_m2, b.area_built_m2) NOT BETWEEN 10 AND 5000 THEN true
      WHEN b.business_type = 'venta' THEN
           b.price < 50000000
        OR b.price / nullif(coalesce(b.area_private_m2, b.area_m2, b.area_built_m2), 0) NOT BETWEEN 500000 AND 60000000
      ELSE b.price NOT BETWEEN 300000 AND 200000000
        OR b.price / nullif(coalesce(b.area_private_m2, b.area_m2, b.area_built_m2), 0) NOT BETWEEN 3000 AND 1000000
    END                                                                                  AS data_suspect
FROM base b
LEFT JOIN transporte t USING (id, business_type);

DROP TABLE _snap;
DROP TABLE _latest;
DROP TABLE _latest_id;
"""


def build_current(con: duckdb.DuckDBPyConnection) -> int:
    """Reconstruye ``listings``, ``features``, ``pois`` e ``images`` desde el historial."""
    con.execute(BUILD_SQL)
    return con.execute("SELECT count(*) FROM listings").fetchone()[0]


def transform(con: duckdb.DuckDBPyConnection, cfg: Config, force: bool = False) -> dict[str, int | list[str]]:
    runs = load_pending_runs(con, cfg, force=force)
    n = build_current(con)
    active = con.execute("SELECT count(*) FROM listings WHERE is_active").fetchone()[0]
    return {"runs_loaded": runs, "listings": n, "active": active}
