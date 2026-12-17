# Cómo funciona metrocuadrado.com (por dentro)

Notas de ingeniería inversa para mantener el scraper. Verificado el **17-dic-2026**.
Si el sitio cambia y el pipeline falla, empieza por aquí.

## 1. Stack

- **Next.js App Router** (React Server Components). No hay `__NEXT_DATA__`: los datos
  viajan en bloques `<script>self.__next_f.push([1,"..."])</script>`.
- Dos "zonas" de Next.js:
  - `/ecs-results` sirve los listados (`/apartamentos/venta/bogota/`, etc.).
  - `/ecs-detail` sirve los avisos (`/inmueble/<slug>/<ID>`, `/proyecto/<slug>/<ID>`).
- CDN **CloudFront** delante (cabecera `x-cache: Hit from cloudfront`): las respuestas
  de la API se cachean unos minutos.
- `robots.txt` menciona **Imperva/Incapsula** (`/_Incapsula_Resource`). Con peticiones
  simples a ~1 req/s no hubo bloqueos durante las pruebas.

## 2. API de búsqueda (la fuente principal)

La web la llama desde el navegador para paginar resultados. No requiere API key ni cookies.

```
GET https://www.metrocuadrado.com/api/rest-search/search
    ?size=50
    &from=0
    &realEstateTypeList=apartamento        # apartamento | casa | oficina | local | lote | ...
    &realEstateBusinessList=venta          # venta | arriendo
    &city=bogota                           # slug de ciudad
    &region=CUNDINAMARCA                   # departamento en mayúsculas
    &sortField=mfechapublicacion           # ¡obligatorio en la práctica!
    &sortOrder=asc
    [&saleRange=MIN&saleRange=MAX]         # venta (arrays = parámetro repetido)
    [&leaseRange=MIN&leaseRange=MAX]       # arriendo
    [&stratumList=3] [&roomList=2] [&bathroomList=2] [&garageList=1]
    [&areaRange=MIN&areaRange=MAX] [&zone=...] [&neighborhood=...]
```

Respuesta (JSON):

```jsonc
{
  "totalHits": 29080,        // avisos que cumplen el filtro
  "totalEntries": 10000,     // máximo paginable (ventana de Elasticsearch)
  "results": [ ...50 avisos... ],
  "highlights": [ ... ],     // destacados (también aparecen en results)
  "filters": { ... },        // eco de los filtros aplicados (útil para depurar)
  "formFilters": [ ... ]     // facetas
}
```

### Particularidades (aprendidas a golpes)

| Observación | Consecuencia en el pipeline |
|---|---|
| Sin `sortField`/`sortOrder` la API a veces responde `totalHits: 0` con `regionFallback` | Siempre se envía `sortField=mfechapublicacion&sortOrder=asc` |
| `from + size` no puede pasar de 10.000 | Consultas grandes se parten por **rango de precio** (`search_api.plan_partitions`) |
| Los rangos son **inclusivos** en ambos extremos | Particiones `[lo, mid]` y `[mid+1, hi]` |
| Un valor de 12+ dígitos en `saleRange` devuelve una página HTML | Techo de precio = 99.999.999.999 |
| Hay avisos con precios absurdos (6.4 billones, errores de digitación) que quedan fuera de todo rango | Partición "cola": la consulta base ordenada por `precio desc`, solo los primeros N |
| Con orden `mfechapublicacion` las páginas no se solapan (50 por página) | Paginación simple por `from` |
| Con el orden por defecto (`morden`) las páginas traen 65 ítems y se mezclan proyectos | No usarlo para rastrear |
| Un aviso "Venta y Arriendo" aparece en ambas búsquedas | Clave del aviso = (id, negocio), cada uno con su precio |
| `/api/rest-search/search/{id}` solo devuelve la URL del aviso | El detalle se saca del HTML |

Volúmenes en Bogotá (dic-2026): apartamento-venta 29.080, apartamento-arriendo 9.695,
casa-venta 13.662, casa-arriendo 1.771.

### Campos de cada aviso en `results`

| Campo | Ejemplo | Nota |
|---|---|---|
| `midinmueble` | `MC7289436`, `2266-M7271603`, `20028-C0003-04` | ID; los de proyecto tienen `-C` |
| `link` | `/inmueble/venta-apartamento-bogota-.../MC7289436` | `/proyecto/...` para obra nueva |
| `mtiponegocio` | `venta`, `arriendo`, `Venta y Arriendo` | |
| `mtipoinmueble.nombre` | `Apartamento` | |
| `mvalorventa`, `mvalorarriendo` | `275000000` | COP |
| `data.mvaloradministracion` | `"203800"` | string |
| `marea` / `mareac` / `areaprivada` | `46` / `53` / `null` | área (privada) / construida |
| `mnrocuartos`, `mnrobanos`, `mnrogarajes` | `"3"` | strings |
| `estrato` | `3` | |
| `mciudad`, `mzona`, `mbarrio`, `mnombrecomunbarrio` | | zona = Norte, Chapinero, Occidental... |
| `mestadoinmueble` | `Usado` / `Nuevo` | |
| `OwnerType` / `moferente` | `Persona natural` / `Seller`, `Inmobiliaria` / `RealEstate`, `Constructora` / `Builder` | |
| `featured` | `["ascensor:S", " nroPiso:17", " tiempoConstruido:Entre 10 y 20 años", ...]` | ~130 claves distintas; sufijos `_o` y `-cb` son variantes |
| `geopoints` | `[{name, address, latitude, longitude}, ...]` | 6 lugares cercanos (colegios, transporte, comercios) |
| `mgaleriainmueble` | `["MC7289436_1", ...]` | fotos: `https://multimedia.metrocuadrado.com/<ID>/<foto>_x.jpg` |
| `comment` | texto libre | descripción del aviso |
| `mnumero_contactos`, `hasWhatsapp`, `hasPhone` | | |

**Lo que NO trae el listado:** coordenadas del inmueble, teléfono, fecha de publicación.
El pipeline aproxima la ubicación con el centroide de `geopoints` (error mediano ~400 m)
hasta que baja el detalle.

## 3. Página de detalle

`GET /inmueble/<slug>/<ID>` (o `/proyecto/<slug>/<ID>`) → HTML ~45 KB. En el payload RSC
aparece dos veces un objeto que empieza con `{"propertyId": ...}`; el primero está completo
(el segundo usa referencias `"$14:props:..."`). `detail_parser.extract_detail` lo saca con
`json.JSONDecoder.raw_decode`.

Campos adicionales valiosos:

| Campo | Ejemplo |
|---|---|
| `coordinates` | `{"lat": 4.6363273, "lon": -74.154106}` (exactas) |
| `contactPhone`, `whatsapp` | teléfono del anunciante |
| `featured` | `[{"title": "Interiores", "items": ["Cocina integral", ...]}, {"title": "Exteriores", ...}, {"title": "Zonas comunes", ...}, {"title": "Del sector", ...}]` |
| `builtTime`, `stratum`, `detail.adminPrice` | |
| `images[]`, `video` | |
| `companyName`, `companyLink`, `agentInfo` | inmobiliaria / constructora |
| `priceFrom`, `priceUp`, `areaFrom`, `areaUp`, `deliverDate`, `salesRoomAddress`, `typeHousingProject` | solo proyectos |

Un aviso retirado responde 404.

## 4. Otros endpoints vistos en el JS (no usados)

- `/api/rest-search/search/seoelements?seoUrl=...` (textos SEO)
- `/api/rest-search/search/recommendations/<id>` (similares)
- `/api/rest-selector-option/selector/locations?location=...` (autocompletar ubicaciones)
- `/api/rest-favorites/...`, `/api/rest-personal-account/...` (requieren sesión)
- `/api/contact/go?t=<ct>&ch=wa` (contacto por WhatsApp, usa el token `ct` del aviso; **no tocar**)

## 5. Cómo re-descubrir esto si el sitio cambia

1. Abre un listado en Chrome → DevTools → Network → filtra por `Fetch/XHR` → cambia de
   página: verás la llamada de búsqueda y sus parámetros.
2. Para el detalle: `curl` la página y busca `"propertyId"` en el HTML; si ya no está,
   busca el ID del aviso y mira qué estructura lo rodea.
3. Los fixtures de `tests/fixtures/` guardan respuestas reales (con teléfonos
   anonimizados): si los tests de parsing pasan con un fixture nuevo, el pipeline sirve.

## 6. Proyectos previos que encontramos

- [mhop2101/mc_unal](https://github.com/mhop2101/mc_unal): Selenium + BS4 (2022)
- [FernandoCastrillonGarcia/metrocuadrado](https://github.com/FernandoCastrillonGarcia/metrocuadrado): Scrapy (2024)
- [manuelrojasm/webScraping-MetroCuadrado](https://github.com/manuelrojasm/webScraping-MetroCuadrado): notebook (2023)
- [DiegoSalado/ColombiaEstateCrawl](https://github.com/DiegoSalado/ColombiaEstateCrawl) (2024)
- Servicios pagos: actors de Apify, Bright Data.

Todos apuntan a versiones anteriores del sitio (antes del App Router) o son de pago;
ninguno documentaba la API actual.
