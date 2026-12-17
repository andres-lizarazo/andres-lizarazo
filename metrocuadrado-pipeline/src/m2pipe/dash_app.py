"""App Dash local para filtrar avisos: ``m2 app`` → http://127.0.0.1:8050."""

from __future__ import annotations

import io
import os
from pathlib import Path

import duckdb
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from dash import Dash, Input, Output, State, callback_context, dash_table, dcc, html, no_update

from .normalize import AMENITY_FLAGS

# Paleta (skill dataviz, instancia de referencia): azul secuencial claro → oscuro.
BLUE_RAMP = ["#cce3fd", "#84b9f3", "#338ced", "#1b64be", "#0e3d7e"]
SERIES_1 = "#257de0"
TEXT = "#191919"
TEXT_2 = "#666666"
GRID = "#e6e6e6"

# Fondo del mapa: "carto-positron" necesita internet (tiles de CARTO/OpenStreetMap);
# "white-bg" funciona sin conexión (solo puntos).
MAP_STYLE = os.environ.get("M2_MAP_STYLE", "carto-positron")

AMENITIES = ["terraza", "balcon", "vigilancia_24h", *AMENITY_FLAGS.keys()]
AMENITY_LABELS = {a: a.replace("_", " ").capitalize() for a in AMENITIES}

TABLE_COLS = {
    "link": "Aviso",
    "property_type": "Tipo",
    "price": "Precio",
    "price_m2": "Precio m²",
    "admin_fee": "Admin",
    "area_m2": "Área m²",
    "rooms": "Hab.",
    "bathrooms": "Baños",
    "garages": "Gar.",
    "stratum": "Estr.",
    "piso": "Piso",
    "antiguedad": "Antigüedad",
    "zone": "Zona",
    "neighborhood": "Barrio",
    "owner_type": "Oferente",
    "days_seen": "Días",
    "price_change_pct": "Δ precio %",
}

MONEY = dash_table.FormatTemplate.money(0)
TABLE_MAX_ROWS = 5000  # más filas vuelven lenta la tabla en el navegador; "Descargar" trae todo


NEW_DAYS = 7  # "Nuevo" = apareció después de la primera corrida completa, hace ≤ NEW_DAYS días


def load_listings(db_file: Path) -> pd.DataFrame:
    if not Path(db_file).exists():
        return pd.DataFrame()
    try:
        with duckdb.connect(str(db_file), read_only=True) as con:
            df = con.execute("SELECT * FROM listings WHERE is_active").df()
    except duckdb.Error as exc:  # base bloqueada por m2 run, o sin tabla listings todavía
        print(f"No pude leer {db_file}: {exc}")
        return pd.DataFrame()
    df["link"] = "[" + df["id"].astype(str) + "](" + df["url"].astype(str) + ")"
    df["description_lc"] = df["description"].fillna("").str.lower()
    return df


def _num_input(id_: str, placeholder: str) -> dcc.Input:
    return dcc.Input(id=id_, type="number", placeholder=placeholder, debounce=True, className="num")


def _field(label: str, *children) -> html.Div:
    return html.Div([html.Label(label), *children], className="field")


def _layout(df: pd.DataFrame) -> html.Div:
    def opts(col: str) -> list[str]:
        return sorted(df[col].dropna().unique().tolist()) if col in df else []

    return html.Div(
        className="viz-root",
        children=[
            html.Header([
                html.H1("Buscador metrocuadrado.com (datos locales)"),
                html.Span(id="data-info", className="muted"),
                html.Button("Recargar datos", id="reload", n_clicks=0),
            ]),
            html.Section(className="filters", children=[
                _field("Negocio", dcc.RadioItems(["venta", "arriendo"], "venta", id="f-business", inline=True)),
                _field("Tipo", dcc.Checklist(opts("property_type"), [], id="f-type", inline=True)),
                _field("Precio (COP)", _num_input("f-price-min", "mín"), _num_input("f-price-max", "máx")),
                _field("Precio m²", _num_input("f-pm2-min", "mín"), _num_input("f-pm2-max", "máx")),
                _field("Área m²", _num_input("f-area-min", "mín"), _num_input("f-area-max", "máx")),
                _field("Admin máx", _num_input("f-admin-max", "máx")),
                _field("Hab. mín", dcc.Dropdown([0, 1, 2, 3, 4, 5], None, id="f-rooms", clearable=True)),
                _field("Baños mín", dcc.Dropdown([1, 2, 3, 4], None, id="f-baths", clearable=True)),
                _field("Garajes mín", dcc.Dropdown([0, 1, 2, 3], None, id="f-garages", clearable=True)),
                _field("Piso mín", _num_input("f-floor-min", "piso")),
                _field("Estrato", dcc.Checklist([1, 2, 3, 4, 5, 6], [], id="f-stratum", inline=True)),
                _field("Zona", dcc.Dropdown(opts("zone"), [], id="f-zone", multi=True)),
                _field("Barrio / sector", dcc.Dropdown([], [], id="f-hood", multi=True)),
                _field("Antigüedad", dcc.Dropdown(opts("antiguedad"), [], id="f-age", multi=True)),
                _field("Oferente", dcc.Checklist(opts("owner_type"), [], id="f-owner", inline=True)),
                _field("Estado", dcc.Checklist(opts("condition"), [], id="f-condition", inline=True)),
                _field("Debe tener", dcc.Dropdown(
                    [{"label": AMENITY_LABELS[a], "value": a} for a in AMENITIES], [], id="f-amen", multi=True)),
                _field("Texto en descripción", dcc.Input(id="f-text", type="text", debounce=True,
                                                          placeholder="p.ej. remodelado")),
                _field("Otros", dcc.Checklist(
                    [{"label": "Bajó de precio", "value": "dropped"},
                     {"label": f"Nuevo (≤{NEW_DAYS} días)", "value": "new"},
                     {"label": "Coordenada exacta", "value": "exact"},
                     {"label": "Sin proyectos nuevos", "value": "noproj"},
                     {"label": "Ocultar datos dudosos", "value": "clean"}], ["clean"], id="f-flags", inline=True)),
            ]),
            html.Section(id="kpis", className="kpis"),
            html.Section(className="charts", children=[
                dcc.Graph(id="map", className="map", config={"displaylogo": False}),
                html.Div(className="side", children=[
                    dcc.Graph(id="hist", config={"displayModeBar": False}),
                    dcc.Graph(id="by-zone", config={"displayModeBar": False}),
                ]),
            ]),
            html.Div(className="table-head", children=[
                html.H2("Avisos filtrados"),
                html.Span(id="table-note", className="muted"),
                html.Button("Descargar CSV", id="dl-csv-btn"),
                html.Button("Descargar Excel", id="dl-xlsx-btn"),
                dcc.Download(id="download"),
            ]),
            dash_table.DataTable(
                id="table",
                columns=[
                    {"name": v, "id": k, "presentation": "markdown"} if k == "link" else
                    {"name": v, "id": k, "type": "numeric", "format": MONEY}
                    if k in ("price", "price_m2", "admin_fee") else {"name": v, "id": k}
                    for k, v in TABLE_COLS.items()
                ],
                page_size=25,
                sort_action="native",
                filter_action="native",
                markdown_options={"link_target": "_blank"},
                style_table={"overflowX": "auto"},
                style_cell={"fontFamily": "inherit", "fontSize": 13, "padding": "4px 8px", "color": TEXT},
                style_header={"fontWeight": 600, "backgroundColor": "#f5f5f5"},
            ),
        ],
    )


def filter_df(df: pd.DataFrame, f: dict) -> pd.DataFrame:
    """Aplica los filtros del formulario. Función pura para poder probarla."""
    if df.empty:
        return df
    m = df["business_type"] == f.get("business", "venta")
    for col, lo, hi in (("price", "price_min", "price_max"), ("price_m2", "pm2_min", "pm2_max"),
                        ("area_m2", "area_min", "area_max")):
        if f.get(lo) is not None:
            m &= df[col] >= f[lo]
        if f.get(hi) is not None:
            m &= df[col] <= f[hi]
    if f.get("admin_max") is not None:
        m &= df["admin_fee"].fillna(0) <= f["admin_max"]
    for col, key in (("rooms", "rooms"), ("bathrooms", "baths"), ("garages", "garages"), ("piso", "floor_min")):
        if f.get(key) is not None:
            m &= df[col] >= f[key]
    for col, key in (("property_type", "type"), ("stratum", "stratum"), ("zone", "zone"),
                     ("antiguedad", "age"), ("owner_type", "owner"), ("condition", "condition")):
        if f.get(key):
            m &= df[col].isin(f[key])
    if f.get("hood"):
        m &= df["neighborhood"].isin(f["hood"]) | df["common_neighborhood"].isin(f["hood"])
    for a in f.get("amen") or []:
        m &= df[a].fillna(False).astype(bool)
    if f.get("text"):
        for word in str(f["text"]).lower().split():
            m &= df["description_lc"].str.contains(word, regex=False)
    flags = f.get("flags") or []
    if "dropped" in flags:
        m &= df["price_dropped"].fillna(False).astype(bool)
    if "clean" in flags and "data_suspect" in df:
        m &= ~df["data_suspect"].fillna(False).astype(bool)
    if "new" in flags:
        m &= df["is_new"].fillna(False).astype(bool) & (df["days_seen"] <= NEW_DAYS)
    if "exact" in flags:
        m &= df["coord_source"] == "detalle"
    if "noproj" in flags:
        m &= ~df["is_project"].fillna(False).astype(bool)
    return df[m]


def _fmt_money(v: float | None) -> str:
    return "-" if v is None or pd.isna(v) else f"$ {v:,.0f}".replace(",", ".")


def _kpi(label: str, value: str) -> html.Div:
    return html.Div([html.Div(value, className="kpi-value"), html.Div(label, className="kpi-label")], className="kpi")


def _style(fig: go.Figure, title: str) -> go.Figure:
    fig.update_layout(
        title={"text": title, "font": {"size": 14, "color": TEXT}},
        template="plotly_white",
        margin={"l": 10, "r": 10, "t": 40, "b": 10},
        font={"color": TEXT_2, "size": 12},
        height=300,
    )
    fig.update_xaxes(gridcolor=GRID, zeroline=False)
    fig.update_yaxes(gridcolor=GRID, zeroline=False)
    return fig


def _empty(title: str) -> go.Figure:
    fig = go.Figure()
    fig.add_annotation(text="Sin datos para este filtro", showarrow=False, font={"color": TEXT_2})
    fig.update_xaxes(visible=False)
    fig.update_yaxes(visible=False)
    return _style(fig, title)


def create_app(db_file: Path) -> Dash:
    state = {"df": load_listings(db_file)}
    app = Dash(__name__, title="Buscador m²")
    app.layout = _layout(state["df"])
    app.index_string = app.index_string.replace("{%css%}", "{%css%}<style>" + CSS + "</style>")

    filter_inputs = [
        Input("f-business", "value"), Input("f-type", "value"),
        Input("f-price-min", "value"), Input("f-price-max", "value"),
        Input("f-pm2-min", "value"), Input("f-pm2-max", "value"),
        Input("f-area-min", "value"), Input("f-area-max", "value"),
        Input("f-admin-max", "value"), Input("f-rooms", "value"), Input("f-baths", "value"),
        Input("f-garages", "value"), Input("f-floor-min", "value"), Input("f-stratum", "value"),
        Input("f-zone", "value"), Input("f-hood", "value"), Input("f-age", "value"),
        Input("f-owner", "value"), Input("f-condition", "value"), Input("f-amen", "value"),
        Input("f-text", "value"), Input("f-flags", "value"), Input("reload", "n_clicks"),
    ]
    keys = ["business", "type", "price_min", "price_max", "pm2_min", "pm2_max", "area_min", "area_max",
            "admin_max", "rooms", "baths", "garages", "floor_min", "stratum", "zone", "hood", "age",
            "owner", "condition", "amen", "text", "flags"]

    def current(values) -> pd.DataFrame:
        return filter_df(state["df"], dict(zip(keys, values)))

    @app.callback(Output("f-hood", "options"), Input("f-zone", "value"), Input("f-business", "value"))
    def hood_options(zones, business):
        df = state["df"]
        if df.empty:
            return []
        d = df[df["business_type"] == business]
        if zones:
            d = d[d["zone"].isin(zones)]
        return sorted(set(d["neighborhood"].dropna()) | set(d["common_neighborhood"].dropna()))

    @app.callback(
        Output("kpis", "children"), Output("map", "figure"), Output("hist", "figure"),
        Output("by-zone", "figure"), Output("table", "data"), Output("data-info", "children"),
        Output("table-note", "children"),
        *filter_inputs,
    )
    def update(*values):
        if callback_context.triggered_id == "reload":
            state["df"] = load_listings(db_file)
        full = state["df"]
        if full.empty:
            msg = "Base vacía o bloqueada: corre 'm2 run' (y cierra otros procesos que la usen)."
            return [], _empty("Mapa"), _empty("Distribución"), _empty("Por zona"), [], msg, ""
        df = current(values[:-1])
        info = (f"{len(full):,} avisos activos en la base · actualizado "
                f"{full['last_seen_at'].max():%Y-%m-%d %H:%M}" if not full.empty else "Base vacía: corre 'm2 run'")
        is_rent = values[0] == "arriendo"
        kpis = [
            _kpi("avisos", f"{len(df):,}".replace(",", ".")),
            _kpi("precio mediano", _fmt_money(df["price"].median() if len(df) else None)),
            _kpi("precio m² mediano", _fmt_money(df["price_m2"].median() if len(df) else None)),
            _kpi("admin mediana", _fmt_money(df["admin_fee"].median() if len(df) else None)),
        ]
        if is_rent and len(df):
            kpis.append(_kpi("arriendo + admin mediano", _fmt_money(df["monthly_total"].median())))

        geo = df.dropna(subset=["lat", "lon", "price_m2"])
        if geo.empty:
            fmap = _empty("Mapa")
        else:
            lo, hi = geo["price_m2"].quantile([0.05, 0.95])
            fmap = px.scatter_map(
                geo, lat="lat", lon="lon", color="price_m2", range_color=(lo, hi),
                color_continuous_scale=BLUE_RAMP, zoom=10.5, map_style=MAP_STYLE,
                # plotly 7 ya no centra solo; la mediana ignora avisos mal ubicados
                center={"lat": float(geo["lat"].median()), "lon": float(geo["lon"].median())},
                hover_name="title",
                hover_data={"price": ":,.0f", "price_m2": ":,.0f", "area_m2": True, "rooms": True,
                            "stratum": True, "neighborhood": True, "coord_source": True, "lat": False, "lon": False},
                labels={"price_m2": "Precio m²", "price": "Precio", "area_m2": "Área m²", "rooms": "Hab.",
                        "stratum": "Estrato", "neighborhood": "Barrio", "coord_source": "Coordenada"},
            )
            fmap.update_traces(marker={"size": 9, "opacity": 0.85})
            fmap.update_layout(margin={"l": 0, "r": 0, "t": 0, "b": 0}, height=620,
                               coloraxis_colorbar={"title": "Precio m²", "thickness": 10})

        pm2 = df["price_m2"].dropna()
        if pm2.empty:
            fhist = _empty("Distribución del precio por m²")
        else:
            pm2 = pm2[pm2.between(*pm2.quantile([0.01, 0.99]))]
            fhist = px.histogram(pm2, x="price_m2", nbins=40, color_discrete_sequence=[SERIES_1])
            fhist.update_traces(marker_line_color="white", marker_line_width=2,
                                hovertemplate="Precio m² %{x:,.0f}<br>%{y} avisos<extra></extra>")
            fhist.update_layout(showlegend=False, xaxis_title="Precio m²", yaxis_title="Avisos", bargap=0.05)
            fhist = _style(fhist, "Distribución del precio por m²")

        zone = (df.dropna(subset=["price_m2"]).groupby("zone")["price_m2"]
                .agg(["median", "size"]).query("size >= 5").sort_values("median").tail(15))
        if zone.empty:
            fzone = _empty("Precio m² mediano por zona")
        else:
            fzone = go.Figure(go.Bar(
                x=zone["median"], y=zone.index, orientation="h", marker_color=SERIES_1,
                customdata=zone["size"],
                hovertemplate="%{y}<br>Mediana %{x:,.0f}<br>%{customdata} avisos<extra></extra>",
            ))
            fzone.update_layout(xaxis_title="Precio m² mediano", yaxis_title=None)
            fzone = _style(fzone, "Precio m² mediano por zona (≥5 avisos)")

        table = df.sort_values("price_m2").head(TABLE_MAX_ROWS)[list(TABLE_COLS)].to_dict("records")
        note = (f"mostrando los {TABLE_MAX_ROWS:,} de menor precio m² de {len(df):,}; "
                "afina los filtros o usa Descargar" if len(df) > TABLE_MAX_ROWS else f"{len(df):,} avisos")
        return kpis, fmap, fhist, fzone, table, info, note

    @app.callback(
        Output("download", "data"),
        Input("dl-csv-btn", "n_clicks"), Input("dl-xlsx-btn", "n_clicks"),
        *[State(i.component_id, i.component_property) for i in filter_inputs[:-1]],
        prevent_initial_call=True,
    )
    def download(_csv, _xlsx, *values):
        df = current(values).drop(columns=["link", "description_lc"], errors="ignore")
        if callback_context.triggered_id == "dl-csv-btn":
            return dcc.send_data_frame(df.to_csv, "avisos_filtrados.csv", index=False)
        if callback_context.triggered_id == "dl-xlsx-btn":
            buf = io.BytesIO()
            df.to_excel(buf, index=False)
            return dcc.send_bytes(buf.getvalue(), "avisos_filtrados.xlsx")
        return no_update

    return app


CSS = """
body { margin: 0; background: #ffffff; color: #191919;
       font-family: -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; }
.viz-root { padding: 16px 24px; max-width: 1600px; margin: 0 auto; }
header { display: flex; align-items: baseline; gap: 16px; flex-wrap: wrap; }
h1 { font-size: 20px; margin: 0 0 8px 0; }
h2 { font-size: 16px; margin: 0; }
.muted { color: #666666; font-size: 13px; }
button { border: 1px solid #cccccc; background: #ffffff; border-radius: 6px; padding: 4px 10px;
         cursor: pointer; font-size: 13px; }
button:hover { background: #f5f5f5; }
.filters { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 8px 16px;
           padding: 12px; border: 1px solid #e6e6e6; border-radius: 8px; margin: 8px 0 12px 0; }
.field label { display: block; font-size: 12px; color: #666666; margin-bottom: 2px; }
.field input.num { width: 45%; margin-right: 4px; padding: 4px; border: 1px solid #cccccc; border-radius: 4px; }
.field input[type=text] { width: 90%; padding: 4px; border: 1px solid #cccccc; border-radius: 4px; }
.field .dash-checklist label, .field .dash-radioitems label { display: inline-block; margin-right: 8px;
           font-size: 13px; color: #191919; }
.kpis { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.kpi { border: 1px solid #e6e6e6; border-radius: 8px; padding: 8px 14px; min-width: 150px; }
.kpi-value { font-size: 20px; font-weight: 600; }
.kpi-label { font-size: 12px; color: #666666; }
.charts { display: grid; grid-template-columns: 2fr 1fr; gap: 12px; }
@media (max-width: 1000px) { .charts { grid-template-columns: 1fr; } }
.table-head { display: flex; align-items: center; gap: 12px; margin: 16px 0 8px 0; }
"""
