# Pipeline metrocuadrado.com → DuckDB → Excel / Notebook / App

Toma una "foto" periódica de los avisos de [metrocuadrado.com](https://www.metrocuadrado.com),
la guarda localmente con historial y la deja lista para filtrar por variables que el sitio
**no** deja filtrar: precio/m², administración, piso, antigüedad, amenidades concretas,
tipo de oferente, días publicado, bajadas de precio, distancia a transporte y texto libre
en la descripción.

Todo corre local en Python. No usa servicios pagos ni API keys.

```
config/search.yaml ─► plan ─► list ─► transform ─► detail ─► transform ─► export
                      │       │        │            │                      ├─ Excel (exports/*.xlsx)
                      │       │        │            │                      ├─ Parquet
                      │       │        │            │                      ├─ notebooks/01_exploracion.ipynb
                      │       │        │            │                      └─ app Dash (m2 app)
                      │       │        └─ DuckDB data/m2.duckdb (listings, historial, features, pois...)
                      │       └─ JSON crudo gz data/raw/<run_id>/list/   (bronze, re-procesable)
                      └─ parte cada búsqueda por rango de precio (la API pagina máx. 10.000)
```

Cómo funciona el sitio por dentro (API, campos, trampas): [docs/como-funciona-metrocuadrado.md](docs/como-funciona-metrocuadrado.md).

## Instalación

Requiere **Python 3.11 o superior**.

### macOS (recomendado: uv)

El `python3` que trae macOS es la versión 3.9, que no sirve. Lo más fácil es usar
[uv](https://docs.astral.sh/uv/): baja su propio Python sin tocar el del sistema y no
necesita Homebrew ni permisos de administrador.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

```bash
cd metrocuadrado-pipeline
```

```bash
~/.local/bin/uv venv --python 3.12
```

```bash
source .venv/bin/activate
```

```bash
~/.local/bin/uv pip install -e ".[all]"   # pipeline + app Dash + notebooks + tests
```

### Linux o Windows (con Python 3.11+ ya instalado)

```bash
cd metrocuadrado-pipeline
```

```bash
python -m venv .venv
```

```bash
source .venv/bin/activate        # Windows: .venv\Scripts\activate
```

```bash
pip install --upgrade pip
```

```bash
pip install -e ".[all]"           # pipeline + app Dash + notebooks + tests
```

Si solo quieres el pipeline sin la app ni los notebooks: `pip install -e .`

Cada vez que abras una terminal nueva, activa el entorno (`source .venv/bin/activate`)
antes de usar `m2`.

## Uso rápido

```bash
m2 plan                 # cuántos avisos hay y cómo se van a partir (≈30 s, no descarga avisos)
```

```bash
m2 run                  # corrida completa: listado + detalle (hasta 1.500) + Excel
```

```bash
m2 app                  # abre http://127.0.0.1:8050 con filtros, mapa y tabla
```

Para una prueba corta antes de la primera corrida completa:

```bash
m2 run --only casa:arriendo --max-pages 3 --max-details 20
```

### Comandos

| Comando | Qué hace |
|---|---|
| `m2 plan [--only casa:venta]` | Cuenta avisos por combinación y muestra las particiones |
| `m2 list [--only ...] [--max-pages N] [--resume RUN_ID]` | Descarga el listado y lo guarda crudo. `--resume` continúa una corrida cortada |
| `m2 transform [--force]` | Carga los crudos nuevos a DuckDB y reconstruye las tablas actuales (`--force` recarga todo) |
| `m2 detail [--max N]` | Descarga el detalle de los avisos nuevos o modificados |
| `m2 export [-f xlsx\|parquet\|all]` | Exporta los avisos activos |
| `m2 run [...]` | Todo lo anterior en orden (`--skip-details`, `--max-details N`, `-f all`) |
| `m2 stats` | Corridas, cobertura y detalles pendientes |
| `m2 prune [--keep N]` | Borra los crudos de listado de las corridas viejas (la historia queda en la base) |
| `m2 app [--port 8050]` | App Dash local |

### Tiempos (a 1 petición por segundo)

| Etapa | Primera vez | Corridas siguientes |
|---|---|---|
| Listado de Bogotá (apto y casa, venta y arriendo; ~54k avisos, ~1.100 páginas) | ~35 min | ~35 min |
| Detalle (~1,5 s por aviso) | ~54k avisos ≈ 20 h → repártelo en varias noches con el tope `max_per_run` | solo nuevos o modificados (cientos) |

El detalle es **reanudable**: cada aviso se guarda al bajarlo, así que si cortas el proceso
la siguiente corrida sigue donde quedó. Mientras un aviso no tenga detalle, su ubicación
se aproxima con el centroide de los lugares cercanos que trae el listado (error mediano
~400 m). En la app y en Excel, la columna `coord_source` dice `detalle` o `aprox_pois`.

## Configuración (`config/search.yaml`)

- `searches`: ciudades, tipos (`apartamento`, `casa`, también `oficina`, `local`, `lote`...) y
  negocios (`venta`, `arriendo`). Para sumar Medellín, por ejemplo, descomenta el bloque de ejemplo.
- `http.requests_per_second`: velocidad. **No la subas mucho**: el sitio tiene protección
  anti-bots y no queremos molestar.
- `detail.max_per_run`: tope de detalles por corrida. `detail.max_age_days`: cada cuántos días
  re-descargar el detalle de un aviso que no cambió.
- `paths.keep_raw_runs` (30 por defecto): cuántas corridas conservan sus páginas crudas de
  listado en `data/raw` (~41 MB por corrida completa). Al final de `m2 run` se borran las de
  las corridas más viejas; quedan su `manifest.json` y los detalles, y su historia ya está en
  DuckDB, así que `m2 transform --force` no la pierde. `null` = conservar todo.

### Espacio en disco

| Qué | Primera corrida completa | Cada corrida siguiente |
|---|---|---|
| `data/raw` (crudos gzip) | ~41 MB | ~41 MB, hasta `keep_raw_runs` corridas |
| `data/m2.duckdb` | ~150 MB de datos (el archivo ronda 240–290 MB porque DuckDB reutiliza bloques libres) | ~4–5 MB (fotos livianas + solo las versiones de avisos que cambiaron) |

## Las tres formas de consultar los datos

### 1. Excel

`m2 export` (o `m2 run`) genera `exports/m2_<fecha>.xlsx` con las hojas **Venta**, **Arriendo**,
**Bajadas de precio**, **Nuevos 7 días** y **Diccionario**. Cada hoja tiene autofiltros,
encabezados congelados, formato de moneda y un link "ver aviso".

"Nuevo" significa que el aviso apareció **después de la primera corrida completa** de su
combinación (columna `is_new`) y hace 7 días o menos. En la primera corrida esa hoja sale
vacía, a propósito: todavía no hay contra qué comparar. La columna **Dato dudoso** marca
precios o áreas imposibles (venta a $2 M, 480.000 m²...), casi siempre errores del anunciante.

### 2. Notebook (pandas + matplotlib + seaborn)

```bash
jupyter lab notebooks/01_exploracion.ipynb
```

Trae una celda de **"Mis filtros"** reutilizable y gráficos: precio/m² por zona,
un heatmap de zona × estrato, precio vs. área, administración por estrato, la prima de
precio por amenidad, la evolución entre corridas y la exportación de tu selección a Excel.

También puedes consultar DuckDB directo con SQL:

```python
import duckdb
con = duckdb.connect("data/m2.duckdb", read_only=True)
con.sql("""
    SELECT url, price, price_m2, admin_fee, piso, neighborhood
    FROM listings
    WHERE is_active AND business_type = 'venta' AND stratum IN (4, 5)
      AND price_m2 < 8000000 AND ascensor AND piso >= 5
    ORDER BY price_m2
""").df()
```

### 3. App Dash

`m2 app` → http://127.0.0.1:8050. Incluye filtros (precio, precio/m², área, administración,
habitaciones, baños, garajes, piso, estrato, zona/barrio, antigüedad, oferente, estado,
amenidades obligatorias, texto en la descripción, "bajó de precio", "nuevo (≤7 días)",
"coordenada exacta" y "ocultar datos dudosos", que viene activo),
indicadores, un mapa coloreado por precio/m², un histograma, la mediana por zona y una tabla
ordenable con link al aviso. El botón **Descargar** baja lo filtrado en CSV o Excel.

El mapa usa tiles de CARTO/OpenStreetMap (necesita internet). Sin conexión:
`M2_MAP_STYLE=white-bg m2 app`.

> DuckDB permite un solo proceso escribiendo a la vez: cierra la app y el notebook antes de correr `m2 run`.
> Si los dejas abiertos, la app sigue mostrando la última carga (botón **Recargar datos**).

## Programar la corrida (por ejemplo, cada noche)

**macOS / Linux (cron)**: `crontab -e` y agrega una línea (corre a las 2:17 a. m.):

```
17 2 * * * cd /ruta/a/metrocuadrado-pipeline && .venv/bin/m2 run >> data/cron.log 2>&1
```

**Windows (Programador de tareas)**: crea una tarea diaria con la acción
`C:\ruta\metrocuadrado-pipeline\.venv\Scripts\m2.exe` y argumento `run`, con
"Iniciar en" = la carpeta del proyecto.

Cada corrida agrega una foto liviana al historial (`list_items` / `listing_snapshots`). Así
aparecen las bajadas de precio, los avisos nuevos (`is_new`) y los que se retiraron
(`is_active = false`). El registro completo del aviso (descripción, características,
lugares, fotos) se guarda una sola vez por versión en `item_versions`: si el aviso no
cambia entre corridas, no se vuelve a guardar.

## Tablas en DuckDB

| Tabla | Grano | Para qué |
|---|---|---|
| `listings` | aviso (id + negocio) | **la tabla principal**: estado actual + detalle + derivados |
| `list_items` | aviso × corrida | foto liviana de cada corrida: precio, admin y `version_hash` |
| `item_versions` | versión de un aviso | registro completo, una vez por cada versión distinta |
| `listing_snapshots` | vista | precio/admin por corrida, con la fecha de la corrida |
| `details` | inmueble | lo que vino de la página de detalle |
| `features` | inmueble × característica | todas las ~130 características (`key`, `value`) |
| `pois` | inmueble × lugar | lugares cercanos con tipo (`transporte`, `educacion`, `salud`...) |
| `images` | inmueble × foto | URLs de las fotos |
| `runs`, `run_combos` | corrida | trazabilidad y cobertura |

Columnas derivadas en `listings`: `price_m2` (sobre el área privada), `price_m2_built`,
`admin_m2`, `monthly_total` (arriendo + admin), `days_seen`, `first_price`, `price_change_pct`,
`price_dropped`, `price_dropped_last_run`, `is_agency`, `has_video`, `dist_transporte_m`
(distancia al paradero o estación más cercana entre los lugares cercanos), `coord_source`,
`is_active`, `is_new` (apareció después de la primera corrida completa de su combinación) y
`data_suspect` (precio o área imposibles). También hay columnas de características (`piso`, `antiguedad`, `vista`, `tipo_garaje`,
`n_depositos`...) y booleanas de amenidades (`ascensor`, `gimnasio`, `piscina`, `bbq`, `chimenea`,
`terraza`, `balcon`, `conjunto_cerrado`, `porteria_vigilancia`, `mascotas`, `amoblado`...).

Un inmueble anunciado como "Venta y Arriendo" aparece dos veces en `listings`: una con
`business_type = 'venta'` (precio de venta) y otra con `'arriendo'` (canon).
`business_type_raw` guarda lo que dice el aviso.

## Tests

```bash
pytest
```

Los tests usan respuestas reales guardadas en `tests/fixtures/` (con teléfonos anonimizados)
y un servidor falso, así que no tocan la red.

## Si algo falla

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| `Detenido: N respuestas 403 seguidas` | Protección anti-bots | Espera unas horas, baja `requests_per_second` a 0.5 y reanuda con `m2 list --resume <run_id>` |
| Cobertura < 98% en `m2 stats` | Cambió la API o hubo cortes | Revisa el log; `m2 list --resume <run_id>` |
| `parse_error` en detalles | Cambió el HTML del detalle | Revisa `data/raw/<run>/detail_errors/*.html.gz` y la sección 3 de `docs/` |
| `File "setup.py" or "setup.cfg" not found` al instalar | pip viejo (21.x) y casi siempre el Python 3.9 de macOS | Instala con uv como dice la sección Instalación (macOS) |
| `command not found: m2` | El entorno no está activado | `source .venv/bin/activate` en la carpeta del proyecto |
| `IO Error: Could not set lock` | La app o el notebook tienen la base abierta | Ciérralos y vuelve a correr |
| `totalHits` en 0 | La API cambió de parámetros | Sigue la sección 5 de `docs/` para re-descubrirla |

## Uso responsable

- El pipeline va despacio a propósito (1 req/s), respeta `robots.txt` (no toca rutas
  bloqueadas) y no usa los endpoints de contacto.
- Úsalo para tu búsqueda personal. Revisa los
  [Términos y Condiciones](https://www.metrocuadrado.com/metrocuadrado-header/terminoscondiciones/)
  de metrocuadrado.com antes de cualquier otro uso.
- Los datos incluyen teléfonos de anunciantes: quedan en tu máquina (`data/` está en `.gitignore`).
  No los publiques ni los compartas.
