"""Interfaz de línea de comandos: ``m2 --help``."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from . import storage
from .config import Config, load_config
from .crawl import combo_matches, crawl_details, crawl_list, pending_details
from .export import export_excel, export_parquet
from .http import BlockedError, M2Client
from .search_api import SearchQuery, plan_partitions
from .transform import transform as run_transform

app = typer.Typer(add_completion=False, help="Pipeline de scraping y análisis de metrocuadrado.com")
console = Console()

ConfigOpt = typer.Option(None, "--config", "-c", help="Ruta al YAML (por defecto config/search.yaml)")
OnlyOpt = typer.Option(None, "--only", "-o", help="Filtra combinaciones, p.ej. casa:arriendo (repetible)")


def _setup(config: Optional[Path], verbose: bool = False) -> Config:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_path=False, rich_tracebacks=True)],
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return load_config(config)


def _say(msg: str) -> None:
    console.log(msg)


@contextmanager
def _handle_block():
    """Convierte un bloqueo del sitio en un mensaje claro y código de salida 2."""
    try:
        yield
    except BlockedError as exc:
        console.log(f"[red]Detenido:[/red] {exc}")
        raise typer.Exit(2)


@app.command()
def plan(config: Optional[Path] = ConfigOpt, only: Optional[list[str]] = OnlyOpt, verbose: bool = False) -> None:
    """Muestra cuántos avisos hay y cómo se particionará cada búsqueda (no descarga avisos)."""
    cfg = _setup(config, verbose)
    table = Table("Combinación", "Total", "Particiones", "Suma particiones")
    with M2Client(cfg.http) as client:
        for spec, pt, bt in cfg.combos():
            q = SearchQuery(pt, bt, spec.city, spec.region)
            if not combo_matches(only, q.combo):
                continue
            p = plan_partitions(client, q, cfg.crawl)
            table.add_row(q.combo, f"{p.base_total:,}", str(len(p.partitions)), f"{p.partitions_total:,}")
    console.print(table)


@app.command("list")
def list_cmd(
    config: Optional[Path] = ConfigOpt,
    only: Optional[list[str]] = OnlyOpt,
    max_pages: Optional[int] = typer.Option(None, help="Máximo de páginas por partición (para pruebas)"),
    resume: Optional[str] = typer.Option(None, help="run_id de una corrida a reanudar"),
    verbose: bool = False,
) -> None:
    """Descarga el listado completo (API de búsqueda) y lo guarda crudo."""
    cfg = _setup(config, verbose)
    with _handle_block(), M2Client(cfg.http) as client:
        manifest = crawl_list(cfg, client, only=only, max_pages=max_pages, run_id=resume, progress=_say)
    _print_coverage(manifest)


@app.command()
def transform(config: Optional[Path] = ConfigOpt, force: bool = typer.Option(False, help="Recargar todas las corridas"), verbose: bool = False) -> None:
    """Carga los crudos en DuckDB y reconstruye las tablas actuales."""
    cfg = _setup(config, verbose)
    with storage.connect(cfg.db_file) as con:
        res = run_transform(con, cfg, force=force)
    console.log(f"Corridas cargadas: {res['runs_loaded'] or 'ninguna nueva'}; "
                f"avisos: {res['listings']:,} ({res['active']:,} activos)")


@app.command()
def detail(
    config: Optional[Path] = ConfigOpt,
    max_details: Optional[int] = typer.Option(None, "--max", help="Tope de avisos en esta corrida"),
    verbose: bool = False,
) -> None:
    """Descarga el detalle de los avisos nuevos o modificados (incremental y reanudable)."""
    cfg = _setup(config, verbose)
    with _handle_block(), storage.connect(cfg.db_file) as con, M2Client(cfg.http) as client:
        stats = crawl_details(cfg, client, con, max_n=max_details, progress=_say)
        if stats.get("queued"):
            run_transform(con, cfg)  # re-construye listings con los detalles nuevos
        left = pending_details(con, cfg)
    console.log(f"Detalle: {stats}. Pendientes: {left:,}")


@app.command()
def export(
    config: Optional[Path] = ConfigOpt,
    fmt: str = typer.Option("xlsx", "--format", "-f", help="xlsx | parquet | all"),
) -> None:
    """Exporta los avisos activos a Excel y/o Parquet."""
    cfg = _setup(config)
    with storage.connect(cfg.db_file) as con:
        if fmt in ("xlsx", "all"):
            console.log(f"Excel: {export_excel(con, cfg.export_dir)}")
        if fmt in ("parquet", "all"):
            for p in export_parquet(con, cfg.export_dir):
                console.log(f"Parquet: {p}")


@app.command()
def run(
    config: Optional[Path] = ConfigOpt,
    only: Optional[list[str]] = OnlyOpt,
    max_pages: Optional[int] = typer.Option(None, help="Máximo de páginas por partición (para pruebas)"),
    max_details: Optional[int] = typer.Option(None, help="Tope de detalles (por defecto el del YAML)"),
    skip_details: bool = typer.Option(False, help="No descargar detalles en esta corrida"),
    fmt: str = typer.Option("xlsx", "--format", "-f", help="xlsx | parquet | all | none"),
    verbose: bool = False,
) -> None:
    """Corrida completa: listado → transform → detalle → transform → export."""
    cfg = _setup(config, verbose)
    with _handle_block(), M2Client(cfg.http) as client:
        manifest = crawl_list(cfg, client, only=only, max_pages=max_pages, progress=_say)
        _print_coverage(manifest)
        with storage.connect(cfg.db_file) as con:
            res = run_transform(con, cfg)
            console.log(f"Avisos en base: {res['listings']:,} ({res['active']:,} activos)")
            if not skip_details:
                stats = crawl_details(cfg, client, con, max_n=max_details, run_id=manifest["run_id"], progress=_say)
                if stats.get("queued"):
                    run_transform(con, cfg)
                console.log(f"Detalle: {stats}. Pendientes: {pending_details(con, cfg):,}")
            if fmt in ("xlsx", "all"):
                console.log(f"Excel: {export_excel(con, cfg.export_dir)}")
            if fmt in ("parquet", "all"):
                export_parquet(con, cfg.export_dir)
                console.log(f"Parquet en {cfg.export_dir}")
            _prune(cfg, con, cfg.paths.keep_raw_runs)


def _prune(cfg: Config, con, keep: Optional[int]) -> None:
    """Poda los crudos de listado viejos que ya están cargados en la base."""
    loaded = {r[0] for r in con.execute("SELECT run_id FROM runs").fetchall()}
    before = storage.raw_size(cfg.data_dir / "raw")
    pruned = storage.prune_raw(cfg.data_dir, keep, loaded=loaded)
    if pruned:
        freed = (before - storage.raw_size(cfg.data_dir / "raw")) / 1e6
        console.log(f"Crudos podados: {len(pruned)} corridas ({freed:,.0f} MB liberados); "
                    f"su historia sigue en la base")


@app.command()
def prune(
    config: Optional[Path] = ConfigOpt,
    keep: Optional[int] = typer.Option(None, help="Corridas a conservar (por defecto paths.keep_raw_runs)"),
) -> None:
    """Borra las páginas de listado crudas de las corridas viejas (la historia queda en DuckDB)."""
    cfg = _setup(config)
    with storage.connect(cfg.db_file) as con:
        run_transform(con, cfg)  # nada se poda sin estar cargado antes
        _prune(cfg, con, keep if keep is not None else cfg.paths.keep_raw_runs)


@app.command()
def stats(config: Optional[Path] = ConfigOpt) -> None:
    """Resumen de la base: corridas, cobertura y avisos por combinación."""
    cfg = _setup(config)
    if not cfg.db_file.exists():
        console.print("Todavía no hay base. Corre 'm2 run'.")
        raise typer.Exit()
    with storage.connect(cfg.db_file, read_only=True) as con:
        t = Table("Corrida", "Combinación", "Completa", "Total sitio", "Únicos", "Cobertura")
        for row in con.execute(
            "SELECT run_id, combo, complete, base_total, unique_ids, coverage FROM run_combos ORDER BY run_id DESC, combo LIMIT 40"
        ).fetchall():
            t.add_row(row[0], row[1], "sí" if row[2] else "no", f"{row[3]:,}", f"{row[4]:,}",
                      f"{row[5]:.1%}" if row[5] is not None else "-")
        console.print(t)
        if storage.table_exists(con, "listings"):
            t2 = Table("Combinación", "Activos", "Con detalle", "Bajaron precio")
            for row in con.execute(
                """SELECT combo, count(*) FILTER (WHERE is_active),
                          count(*) FILTER (WHERE detail_status = 'ok'),
                          count(*) FILTER (WHERE price_dropped)
                   FROM listings GROUP BY combo ORDER BY combo"""
            ).fetchall():
                t2.add_row(row[0], f"{row[1]:,}", f"{row[2]:,}", f"{row[3]:,}")
            console.print(t2)
            console.print(f"Detalles pendientes: {pending_details(con, cfg):,}")


@app.command("app")
def app_cmd(
    config: Optional[Path] = ConfigOpt,
    port: int = typer.Option(8050, help="Puerto local"),
    debug: bool = False,
) -> None:
    """Abre la app Dash local para filtrar avisos (http://127.0.0.1:8050)."""
    cfg = _setup(config)
    try:
        from .dash_app import create_app
    except ImportError as exc:  # dash no instalado
        console.print(f"Falta instalar la app: pip install -e '.[app]' ({exc})")
        raise typer.Exit(1)
    create_app(cfg.db_file).run(host="127.0.0.1", port=port, debug=debug)


def _print_coverage(manifest: dict) -> None:
    t = Table("Combinación", "Total sitio", "Únicos", "Cobertura", "Páginas", "Completa")
    for c in manifest["combos"]:
        t.add_row(c["combo"], f"{c['base_total']:,}", f"{c['unique_ids']:,}", f"{c['coverage']:.1%}",
                  str(c["pages"]), "sí" if c["complete"] else "no")
    console.print(t)
    console.log(f"Corrida {manifest['run_id']} — peticiones: {manifest.get('http_stats', {})}")


if __name__ == "__main__":
    app()
