"""Funciones puras para convertir respuestas crudas en registros planos."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

BASE_URL = "https://www.metrocuadrado.com"

# ----------------------------------------------------------------- utilidades

_INT_RE = re.compile(r"-?\d+")


def to_int(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return None if math.isnan(v) else int(v)
    s = str(v).strip()
    try:
        return int(float(s))
    except ValueError:
        pass
    # "5+", "1.200.000", "Piso 3"...
    m = _INT_RE.search(s.replace(".", "").replace(",", ""))
    return int(m.group()) if m else None


def to_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return None if (isinstance(v, float) and math.isnan(v)) else float(v)
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return None


def clean_str(v: Any) -> str | None:
    if v is None:
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s or None


def name_of(v: Any) -> str | None:
    """Los catálogos llegan como {"id": "1", "nombre": "Apartamento"}."""
    if isinstance(v, dict):
        return clean_str(v.get("nombre"))
    return clean_str(v)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ------------------------------------------------------------- características

_SUFFIX_RE = re.compile(r"(_o|-cb)$")


def normalize_feature_key(key: str) -> str:
    return _SUFFIX_RE.sub("", key.strip())


def parse_featured(featured: list[str] | None) -> dict[str, str]:
    """["ascensor:S", " nroPiso:17", ...] → {"ascensor": "S", "nroPiso": "17"}."""
    out: dict[str, str] = {}
    for raw in featured or []:
        if not isinstance(raw, str) or ":" not in raw:
            continue
        k, _, v = raw.strip().partition(":")
        k = normalize_feature_key(k)
        if k:
            out[k] = v.strip()
    return out


def _yes(f: dict[str, str], *keys: str) -> bool:
    return any(f.get(k) == "S" for k in keys)


# Columnas booleanas anchas: nombre → claves del sitio que la activan.
AMENITY_FLAGS: dict[str, tuple[str, ...]] = {
    "ascensor": ("ascensor",),
    "gimnasio": ("conGimnasio",),
    "piscina": ("conPiscina",),
    "bbq": ("conZonaBbq",),
    "chimenea": ("conChimenea",),
    "conjunto_cerrado": ("enConjuntoCerrado",),
    "porteria_vigilancia": ("porteria", "conVigilancia", "recepcionLobby"),
    "salon_comunal": ("conSalonComunal",),
    "zona_ninos": ("conZonaNinos",),
    "zonas_verdes": ("conZonasVerdes",),
    "parqueadero_visitantes": ("conParqueaderoVisitantes", "bahiasDeParqueo"),
    "garaje_cubierto": ("conGarajeCubierto",),
    "estudio": ("conEstudioBiblioteca",),
    "cuarto_servicio": ("conCuartoServicio", "conBanoServicio"),
    "deposito_cuarto_util": ("conCuartoUtil",),
    "vista_panoramica": ("conVistaPanoramica",),
    "duplex": ("duplex",),
    "penthouse": ("penthouse",),
    "amoblado": ("conMuebles",),
    "mascotas": ("sePermitenMascotas",),
    "calefaccion": ("conCalefaccion",),
    "sauna_turco_jacuzzi": ("conSauna", "conJacuzzi"),
    "walking_closet": ("walkingCloset",),
    "acceso_discapacitados": ("conAccesoDiscapacitados",),
    "canchas": ("conCanchaSquash", "conCanchaTenis", "conCanchaFutbol", "conCanchaBasket"),
    "rooftop": ("terrazaRooftop", "roofGarden"),
    "cerca_transporte_publico": ("cercaTransportePublico",),
    "negociable": ("negociarPrecio",),
}


def feature_columns(f: dict[str, str]) -> dict[str, Any]:
    terraza_balcon = f.get("terrazaBalcon") or f.get("conTerrazaBalcon")
    cols: dict[str, Any] = {
        "piso": to_int(f.get("nroPiso")),
        "antiguedad": clean_str(f.get("tiempoConstruido")),
        "vista": clean_str(f.get("vista")),
        "terraza_balcon": clean_str(terraza_balcon),
        "area_terraza_m2": to_float(f.get("areaTerraza")),
        "tipo_garaje": clean_str(f.get("tipoGaraje")),
        "parqueadero_cubierto": clean_str(f.get("caracteristicasParqueadero")),
        "n_depositos": to_int(f.get("tipoDeposito")),
        "n_ascensores": to_int(f.get("nroAscensores")),
        "tipo_cocina": clean_str(f.get("tipoCocinaLista") or f.get("tipoCocina")),
        "tipo_piso": clean_str(f.get("tipoPiso")),
        "tipo_calentador": clean_str(f.get("tipoCalentador")),
        "tipo_estufa": clean_str(f.get("tipoEstufa")),
        "vigilancia_24h": f.get("tipoVigilancia") == "24hrs",
        "terraza": terraza_balcon == "Terraza" or _yes(f, "conTerraza"),
        "balcon": terraza_balcon == "Balcón",
    }
    for name, keys in AMENITY_FLAGS.items():
        cols[name] = _yes(f, *keys)
    return cols


# ---------------------------------------------------------- avisos del listado

HASH_FIELDS = (
    "mvalorventa", "mvalorarriendo", "marea", "mareac", "areaprivada",
    "mnrocuartos", "mnrobanos", "mnrogarajes", "estrato", "comment",
)


def list_hash(item: dict[str, Any]) -> str:
    """Huella de los campos que, si cambian, justifican volver a bajar el detalle."""
    payload = {k: item.get(k) for k in HASH_FIELDS}
    payload["admin"] = (item.get("data") or {}).get("mvaloradministracion")
    payload["featured"] = sorted(s.strip() for s in item.get("featured") or [] if isinstance(s, str))
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _centroid(points: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    lats, lons = [], []
    for p in points:
        la, lo = to_float(p.get("latitude")), to_float(p.get("longitude"))
        if la is not None and lo is not None and la != 0 and lo != 0:
            lats.append(la)
            lons.append(lo)
    if not lats:
        return None, None
    return sum(lats) / len(lats), sum(lons) / len(lons)


def normalize_list_item(item: dict[str, Any], business: str | None = None) -> dict[str, Any]:
    """Convierte un ítem de ``results`` de la API en un registro plano.

    ``business`` es el negocio de la búsqueda donde apareció el aviso (venta o
    arriendo). Importa porque hay avisos "Venta y Arriendo" que salen en ambas
    búsquedas: en cada una se registran con el precio que corresponde.
    """
    data = item.get("data") or {}
    link = item.get("link") or data.get("murldetalle") or ""
    business_raw = (clean_str(item.get("mtiponegocio")) or "").lower() or None
    if business is None:
        business = "arriendo" if business_raw == "arriendo" else "venta"
    sale = to_int(item.get("mvalorventa"))
    rent = to_int(item.get("mvalorarriendo"))
    feats = parse_featured(item.get("featured"))
    geopoints = item.get("geopoints") or []
    lat_approx, lon_approx = _centroid(geopoints)
    photos = item.get("mgaleriainmueble") or []
    return {
        "id": clean_str(item.get("midinmueble")),
        "url": BASE_URL + link if link.startswith("/") else link or None,
        "title": clean_str(item.get("title")),
        "property_type": name_of(item.get("mtipoinmueble")),
        "business_type": business,
        "business_type_raw": business_raw,
        "is_project": link.startswith("/proyecto"),
        "project_name": clean_str(item.get("mnombreproyecto")),
        "price_sale": sale,
        "price_rent": rent,
        "price": rent if business == "arriendo" else sale,
        "admin_fee": to_int(data.get("mvaloradministracion")),
        "area_m2": to_float(item.get("marea")),
        "area_built_m2": to_float(item.get("mareac")),
        "area_private_m2": to_float(item.get("areaprivada") or item.get("areaPrivada")),
        "rooms": to_int(item.get("mnrocuartos")),
        "bathrooms": to_int(item.get("mnrobanos")),
        "garages": to_int(item.get("mnrogarajes")),
        "stratum": to_int(item.get("estrato")),
        "city": name_of(item.get("mciudad")),
        "zone": name_of(item.get("mzona")),
        "neighborhood": clean_str(item.get("mbarrio")),
        "common_neighborhood": clean_str(item.get("mnombrecomunbarrio")),
        "condition": clean_str(item.get("mestadoinmueble")),
        "category": clean_str(item.get("categoria")),
        "owner_type": clean_str(item.get("OwnerType")),
        "offerer": clean_str(item.get("moferente")),
        "company_id": clean_str(item.get("midempresa")),
        "n_contacts": to_int(item.get("mnumero_contactos")),
        "has_whatsapp": bool(item.get("hasWhatsapp")),
        "has_phone": bool(item.get("hasPhone")),
        "approx_location": item.get("ubicacionaproximada") == "S",
        "n_photos": len(photos),
        "image_url": clean_str(item.get("imageLink")),
        "description": (item.get("comment") or "").strip() or None,
        "lat_approx": lat_approx,
        "lon_approx": lon_approx,
        "featured_json": json.dumps(feats, ensure_ascii=False),
        "geopoints_json": json.dumps(geopoints, ensure_ascii=False),
        "photos_json": json.dumps(photos, ensure_ascii=False),
        "list_hash": list_hash(item),
        **feature_columns(feats),
    }


# ----------------------------------------------------------- página de detalle


def normalize_detail(d: dict[str, Any]) -> dict[str, Any]:
    """Convierte el bloque ``{"propertyId": ...}`` de la página de detalle."""
    coords = d.get("coordinates") or {}
    detail = d.get("detail") or {}
    groups = d.get("featured") or []
    amenities = [
        clean_str(item)
        for g in groups if isinstance(g, dict)
        for item in g.get("items") or []
        if clean_str(item)
    ]
    lat, lon = to_float(coords.get("lat")), to_float(coords.get("lon"))
    if lat == 0 and lon == 0:
        lat = lon = None
    return {
        "id": clean_str(d.get("propertyId")),
        "lat": lat,
        "lon": lon,
        "contact_phone": clean_str(d.get("contactPhone")),
        "whatsapp": clean_str(d.get("whatsapp")),
        "company_name": clean_str(d.get("companyName")),
        "company_link": clean_str(d.get("companyLink")) if d.get("companyName") else None,
        "agent_json": json.dumps(d.get("agentInfo"), ensure_ascii=False) if d.get("agentInfo") else None,
        "built_time": clean_str(d.get("builtTime")),
        "stratum_detail": to_int(d.get("stratum")),
        "admin_fee_detail": to_int(detail.get("adminPrice")),
        "video": clean_str(d.get("video")),
        "deliver_date": clean_str(d.get("deliverDate")),
        "price_from": to_int(d.get("priceFrom")),
        "price_up": to_int(d.get("priceUp")),
        "sales_room_address": clean_str(d.get("salesRoomAddress")),
        "housing_project_type": clean_str(d.get("typeHousingProject")),
        "n_images_detail": len(d.get("images") or []),
        "amenities_detail": " | ".join(a for a in amenities if a) or None,
        "featured_groups_json": json.dumps(groups, ensure_ascii=False),
    }
