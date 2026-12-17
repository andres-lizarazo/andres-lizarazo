"""Exportación a Excel y Parquet."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from .normalize import AMENITY_FLAGS

# columna en DuckDB → encabezado en Excel
EXCEL_COLUMNS: dict[str, str] = {
    "id": "ID",
    "url": "Link",
    "business_type": "Negocio",
    "property_type": "Tipo",
    "condition": "Estado",
    "price": "Precio",
    "price_m2": "Precio m²",
    "admin_fee": "Administración",
    "admin_m2": "Admin m²",
    "monthly_total": "Arriendo + admin",
    "area_m2": "Área privada m²",
    "area_built_m2": "Área construida m²",
    "rooms": "Habitaciones",
    "bathrooms": "Baños",
    "garages": "Garajes",
    "stratum": "Estrato",
    "piso": "Piso",
    "antiguedad": "Antigüedad",
    "vista": "Vista",
    "zone": "Zona",
    "neighborhood": "Barrio",
    "common_neighborhood": "Sector",
    "owner_type": "Oferente",
    "company_name": "Empresa",
    "project_name": "Proyecto",
    "terraza_balcon": "Terraza/Balcón",
    "tipo_garaje": "Tipo garaje",
    "n_depositos": "Depósitos",
    **{k: k.replace("_", " ").capitalize() for k in ("ascensor", "gimnasio", "piscina", "bbq", "chimenea",
                                                    "conjunto_cerrado", "porteria_vigilancia", "estudio",
                                                    "amoblado", "mascotas", "negociable")},
    "dist_transporte_m": "Dist. transporte (m)",
    "days_seen": "Días visto",
    "first_seen_at": "Visto primera vez",
    "price_change_pct": "Cambio precio %",
    "first_price": "Precio inicial",
    "contact_phone": "Teléfono",
    "lat": "Lat",
    "lon": "Lon",
    "title": "Título",
    "data_suspect": "Dato dudoso",
}

EXCEL_MAX_URLS = 65_000

MONEY_COLS = {"Precio", "Precio m²", "Administración", "Admin m²", "Arriendo + admin", "Precio inicial"}


def current_listings(con: duckdb.DuckDBPyConnection, active_only: bool = True) -> pd.DataFrame:
    where = "WHERE is_active" if active_only else ""
    return con.execute(f"SELECT * FROM listings {where} ORDER BY business_type, price").df()


def _sheet(df: pd.DataFrame) -> pd.DataFrame:
    cols = [c for c in EXCEL_COLUMNS if c in df.columns]
    out = df[cols].rename(columns=EXCEL_COLUMNS).copy()
    for c in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[c]):
            out[c] = out[c].dt.tz_localize(None) if getattr(out[c].dt, "tz", None) else out[c]
    return out


def export_excel(con: duckdb.DuckDBPyConnection, export_dir: Path, new_days: int = 7) -> Path:
    df = current_listings(con)
    export_dir.mkdir(parents=True, exist_ok=True)
    path = export_dir / f"m2_{date.today():%Y-%m-%d}.xlsx"
    # "Nuevo" = apareció después de la primera corrida completa de su combinación
    # (columna is_new) y hace ≤ new_days días.
    is_new = df["is_new"].fillna(False).astype(bool) & (df["days_seen"] <= new_days)
    sheets = {
        "Venta": df[df["business_type"] == "venta"],
        "Arriendo": df[df["business_type"] == "arriendo"],
        "Bajadas de precio": df[df["price_dropped"].fillna(False).astype(bool)].sort_values("price_change_pct"),
        f"Nuevos {new_days} días": df[is_new],
    }
    # strings_to_urls=False: los links se escriben a mano abajo (Excel admite máx. 65.530 por hoja)
    with pd.ExcelWriter(path, engine="xlsxwriter", engine_kwargs={"options": {"strings_to_urls": False}}) as xw:
        wb = xw.book
        money = wb.add_format({"num_format": "$ #,##0"})
        link_fmt = wb.add_format({"font_color": "blue", "underline": 1})
        for name, part in sheets.items():
            out = _sheet(part)
            out.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            nrows, ncols = out.shape
            ws.freeze_panes(1, 2)
            ws.autofilter(0, 0, max(nrows, 1), ncols - 1)
            for j, col in enumerate(out.columns):
                width = min(45, max(10, len(col) + 2))
                ws.set_column(j, j, width, money if col in MONEY_COLS else None)
            if "Link" in out.columns:
                j = out.columns.get_loc("Link")
                for i, url in enumerate(out["Link"], start=1):
                    if i > EXCEL_MAX_URLS:  # el resto queda como texto
                        break
                    if isinstance(url, str) and url:
                        ws.write_url(i, j, url, link_fmt, string="ver aviso")
        # Hoja de ayuda con el diccionario de columnas
        help_df = pd.DataFrame(
            {"Columna": list(EXCEL_COLUMNS.values()), "Campo en DuckDB": list(EXCEL_COLUMNS.keys())}
        )
        help_df.to_excel(xw, sheet_name="Diccionario", index=False)
    return path


def export_parquet(con: duckdb.DuckDBPyConnection, export_dir: Path) -> list[Path]:
    export_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for table in ("listings", "features", "pois", "list_items"):
        path = export_dir / f"{table}.parquet"
        con.execute(f"COPY {table} TO '{path.as_posix()}' (FORMAT PARQUET)")
        out.append(path)
    return out


def amenity_columns() -> list[str]:
    return ["terraza", "balcon", "vigilancia_24h", *AMENITY_FLAGS.keys()]
