# Plan del proyecto

## Objetivo

Tener una foto local y periódica de los avisos de metrocuadrado.com para buscar y filtrar
inmuebles por variables que el sitio no deja filtrar, y para analizar el mercado con historial.

## Decisiones

| Tema | Decisión | Por qué |
|---|---|---|
| Fuente del listado | API interna `/api/rest-search/search` (JSON) | Trae casi todo y es estable; no hace falta un navegador |
| Fuente del detalle | HTML del aviso, extrayendo el payload RSC de Next.js | Es la única fuente de las coordenadas exactas y el teléfono |
| Límite de 10.000 por consulta | Partición adaptativa por rango de precio, más una partición "cola" | Cobertura del 100% de `totalHits` |
| HTTP | `httpx` sincrónico a 1 req/s, con reintentos y corte ante 403 | Ser amables con el sitio; un solo hilo basta |
| Almacenamiento | Crudos gz (bronze) + DuckDB (silver) + Parquet | Se puede re-procesar sin volver a descargar; DuckDB es SQL rápido sin servidor |
| Historial | Fila liviana por aviso y corrida (`list_items`) + registro completo una vez por versión (`item_versions`) | Bajadas de precio, avisos nuevos y retirados, sin que la base crezca ~70 MB por corrida |
| Crudos | Se conservan las últimas `keep_raw_runs` corridas (30) | ~41 MB por corrida; la historia de las podadas queda en DuckDB |
| Clave del aviso | (id, negocio) | Los avisos "Venta y Arriendo" tienen dos precios |
| Detalle | Incremental: nuevos, modificados (hash) o viejos (>30 días); reanudable | El backfill inicial es largo (~15–20 h); después son minutos |
| Consumo | Excel + notebook (matplotlib/seaborn) + app Dash | Los tres formatos que pediste |

## Fases (estado)

1. ✅ Ingeniería inversa del sitio → [como-funciona-metrocuadrado.md](como-funciona-metrocuadrado.md)
2. ✅ Scaffolding, configuración YAML, cliente HTTP, fixtures y tests
3. ✅ `plan` + `list`: particionado, paginación, crudos, reanudación
4. ✅ `transform`: DuckDB, derivados, historial, características, POIs, imágenes
5. ✅ `detail`: incremental y reanudable, merge de coordenadas, teléfono y amenidades
6. ✅ Excel, Parquet, notebook EDA y app Dash
7. ✅ README con instalación, uso y programación con cron o el Programador de tareas
8. ✅ Correcciones tras correr con datos reales (54.206 avisos, cobertura 100%):
   - "Nuevo" se mide contra la **primera corrida completa** de cada combinación (`is_new`);
     antes la hoja "Nuevos 7 días" traía casi todos los avisos.
   - Historial versionado (`item_versions`): la base pasa de crecer ~70 MB a ~4–5 MB por corrida.
     Las bases con el esquema anterior se migran solas al correr `m2 transform`.
   - Poda de crudos (`paths.keep_raw_runs`, `m2 prune`) sin perder historia.
   - Tope de 65.530 links por hoja de Excel.
   - Mapa de la app centrado explícitamente (plotly 7 ya no lo hace solo).
   - Marca `data_suspect` para precios o áreas imposibles; la app los oculta por defecto.
   - Gráficos del notebook ajustados a los datos reales (ejes, zonas con pocos avisos, evolución en %).

## Próximos pasos sugeridos

- **Backfill del detalle**: correr `m2 detail --max 3000` varias noches hasta que `m2 stats`
  muestre 0 pendientes.
- **Más ciudades o tipos**: agregarlos en `config/search.yaml` (Medellín: `city: medellin`,
  `region: ANTIOQUIA`).
- **Alertas**: un comando `m2 alert` que corra tus criterios guardados después de cada `m2 run`
  y te mande los avisos nuevos o con bajada de precio (correo o Telegram).
- **Geodatos**: cruzar las coordenadas con las estaciones de TransMilenio (datos abiertos de
  Bogotá) para una distancia exacta, no solo la de los lugares cercanos.
- **Modelo de precio**: regresión de precio/m² sobre zona, estrato, área, piso, antigüedad y
  amenidades para marcar avisos "baratos" frente a lo esperado.
- **Duplicados**: el mismo inmueble publicado por varias inmobiliarias (mismo barrio, área,
  precio y habitaciones) se podría agrupar.
