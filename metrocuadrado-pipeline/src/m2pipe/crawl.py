"""Etapas de rastreo: listado (API de búsqueda) y detalle (página de cada aviso)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable

import duckdb

from . import storage
from .config import Config
from .detail_parser import extract_detail
from .http import M2Client
from .normalize import normalize_detail
from .search_api import SearchQuery, iter_pages, plan_partitions

log = logging.getLogger(__name__)

ProgressFn = Callable[[str], None]


def combo_matches(only: list[str] | None, combo: str) -> bool:
    """``only=["casa:arriendo"]`` acepta ``bogota:casa:arriendo``."""
    if not only:
        return True
    parts = set(combo.split(":"))
    return any(set(o.lower().split(":")) <= parts for o in only)


# ------------------------------------------------------------------- listado


def crawl_list(
    cfg: Config,
    client: M2Client,
    only: list[str] | None = None,
    max_pages: int | None = None,
    run_id: str | None = None,
    progress: ProgressFn | None = None,
) -> dict[str, Any]:
    """Descarga todas las páginas del listado y las guarda crudas.

    Con ``run_id`` de una corrida previa se reanuda: las páginas ya guardadas
    no se vuelven a pedir.
    """
    say = progress or (lambda msg: log.info(msg))
    resuming = run_id is not None
    run_id = run_id or storage.new_run_id()
    manifest: dict[str, Any] = {
        "run_id": run_id,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "finished_at": None,
        "only": only,
        "max_pages": max_pages,
        "combos": [],
    }
    if resuming:
        try:
            prev = storage.read_manifest(cfg.data_dir, run_id)
            manifest["started_at"] = prev.get("started_at", manifest["started_at"])
        except FileNotFoundError:
            pass

    for spec, ptype, btype in cfg.combos():
        base = SearchQuery(ptype, btype, spec.city, spec.region)
        if not combo_matches(only, base.combo):
            continue
        plan = plan_partitions(client, base, cfg.crawl)
        say(
            f"{base.combo}: {plan.base_total:,} avisos → {len(plan.partitions)} partición(es) "
            f"(suman {plan.partitions_total:,})"
        )
        ids: set[str] = set()
        pages = fetched = 0
        truncated = False
        parts_meta = []
        for part in plan.partitions:
            key = part.query.key
            if part.total_hits > cfg.crawl.max_window:
                truncated = True

            def cached(from_: int, _key: str = key) -> dict[str, Any] | None:
                path = storage.list_page_path(cfg.data_dir, run_id, _key, from_)
                return storage.read_json_gz(path) if path.exists() else None

            for from_, data, from_cache in iter_pages(
                client, part, cfg.crawl, max_pages=max_pages, cached=cached if resuming else None
            ):
                if not from_cache:
                    storage.write_json_gz(storage.list_page_path(cfg.data_dir, run_id, key, from_), data)
                    fetched += 1
                pages += 1
                ids.update(x.get("midinmueble") for x in data.get("results") or [] if x.get("midinmueble"))
            parts_meta.append(
                {
                    "key": key,
                    "price_min": part.query.price_min,
                    "price_max": part.query.price_max,
                    "stratum": part.query.stratum,
                    "total_hits": part.total_hits,
                }
            )
            say(f"  {key}: {part.total_hits:,} avisos, acumulado {len(ids):,} únicos")
        coverage = len(ids) / plan.base_total if plan.base_total else 1.0
        complete = max_pages is None and not truncated
        manifest["combos"].append(
            {
                "combo": base.combo,
                "base_total": plan.base_total,
                "partitions_total": plan.partitions_total,
                "partitions": parts_meta,
                "pages": pages,
                "pages_fetched": fetched,
                "unique_ids": len(ids),
                "coverage": round(coverage, 4),
                "complete": complete,
            }
        )
        if complete and coverage < 0.98:
            log.warning(
                "Cobertura baja en %s: %d de %d (%.1f%%)", base.combo, len(ids), plan.base_total, coverage * 100
            )
        storage.write_manifest(cfg.data_dir, run_id, manifest)

    manifest["finished_at"] = datetime.now().isoformat(timespec="seconds")
    manifest["http_stats"] = dict(client.stats)
    storage.write_manifest(cfg.data_dir, run_id, manifest)
    return manifest


# ------------------------------------------------------------------- detalle


def detail_queue_sql(max_age_days: int) -> str:
    """Avisos activos a los que hay que (re)descargar el detalle."""
    return f"""
        WITH active AS (  -- un inmueble "venta y arriendo" aparece dos veces en listings
            SELECT id, any_value(url) AS url, any_value(list_hash) AS list_hash,
                   min(first_seen_at) AS first_seen_at
            FROM listings WHERE is_active AND url IS NOT NULL GROUP BY id
        )
        SELECT l.id, l.url, l.list_hash
        FROM active l
        LEFT JOIN details d ON d.id = l.id
        WHERE d.id IS NULL
           OR d.list_hash_at_fetch IS DISTINCT FROM l.list_hash
           OR (d.status = 'ok' AND d.fetched_at < now() - INTERVAL {int(max_age_days)} DAY)
           OR (d.status <> 'ok' AND d.fetched_at < now() - INTERVAL 7 DAY)
        ORDER BY (d.id IS NULL) DESC, l.first_seen_at DESC, l.id
    """


def pending_details(con: duckdb.DuckDBPyConnection, cfg: Config) -> int:
    if not storage.table_exists(con, "listings"):
        return 0
    return con.execute(f"SELECT count(*) FROM ({detail_queue_sql(cfg.detail.max_age_days)})").fetchone()[0]


def crawl_details(
    cfg: Config,
    client: M2Client,
    con: duckdb.DuckDBPyConnection,
    max_n: int | None = None,
    run_id: str | None = None,
    progress: ProgressFn | None = None,
) -> dict[str, int]:
    """Descarga el detalle de los avisos pendientes. Cada resultado se guarda al
    momento, así que si se interrumpe, la siguiente corrida sigue donde quedó."""
    say = progress or (lambda msg: log.info(msg))
    if not storage.table_exists(con, "listings"):
        say("No hay tabla 'listings' todavía: corre primero 'm2 list' y 'm2 transform'.")
        return {}
    limit = cfg.detail.max_per_run if max_n is None else max_n
    run_id = run_id or storage.new_run_id()
    queue = con.execute(detail_queue_sql(cfg.detail.max_age_days) + " LIMIT ?", [limit]).fetchall()
    stats = {"queued": len(queue), "ok": 0, "not_found": 0, "parse_error": 0}
    say(f"Detalle: {len(queue):,} avisos en cola (tope {limit:,})")
    for i, (listing_id, url, lhash) in enumerate(queue, 1):
        html = client.get_html(url)
        row: dict[str, Any] = {"id": listing_id}
        if html is None:
            row["status"] = "not_found"
        else:
            data = extract_detail(html, listing_id)
            if data is None:
                row["status"] = "parse_error"
                storage.write_text_gz(
                    storage.run_dir(cfg.data_dir, run_id) / "detail_errors" / f"{listing_id}.html.gz", html
                )
            else:
                storage.write_json_gz(storage.detail_path(cfg.data_dir, run_id, listing_id), data)
                if cfg.detail.keep_html:
                    storage.write_text_gz(
                        storage.run_dir(cfg.data_dir, run_id) / "detail_html" / f"{listing_id}.html.gz", html
                    )
                row.update(normalize_detail(data))
                row["id"] = listing_id
                row["status"] = "ok"
        row.update({"fetched_at": datetime.now(), "run_id": run_id, "list_hash_at_fetch": lhash})
        storage.upsert_detail(con, row)
        stats[row["status"]] += 1
        if i % 50 == 0 or i == len(queue):
            say(f"  detalle {i:,}/{len(queue):,} (ok={stats['ok']}, 404={stats['not_found']}, error={stats['parse_error']})")
    return stats
