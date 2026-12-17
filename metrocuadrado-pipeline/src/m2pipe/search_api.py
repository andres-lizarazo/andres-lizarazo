"""Cliente de la API interna de búsqueda de metrocuadrado.com.

Endpoint (el mismo que usa la web para paginar resultados, sin API key)::

    GET /api/rest-search/search?size=50&from=0&realEstateTypeList=apartamento
        &realEstateBusinessList=venta&city=bogota&region=CUNDINAMARCA
        &sortField=mfechapublicacion&sortOrder=asc[&saleRange=MIN&saleRange=MAX]

Particularidades verificadas (dic-2026):

* ``sortField``/``sortOrder`` son obligatorios en la práctica: sin ellos la API
  a veces responde ``totalHits=0`` con ``regionFallback``.
* Solo se puede paginar hasta 10.000 resultados por consulta (``totalEntries``).
  Las consultas más grandes se parten por rango de precio (``saleRange`` en
  venta, ``leaseRange`` en arriendo). Los rangos son inclusivos en ambos extremos.
* Un valor de precio de 12 dígitos o más devuelve una página HTML en vez de JSON,
  por eso el techo por defecto es 99.999.999.999.
* Los arrays se envían como parámetro repetido (``saleRange=a&saleRange=b``).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterator

from .config import CrawlCfg
from .http import M2Client

log = logging.getLogger(__name__)

SEARCH_PATH = "/api/rest-search/search"
MAX_PRICE_VALUE = 99_999_999_999  # 11 dígitos: el máximo que acepta la API


@dataclass(frozen=True)
class SearchQuery:
    property_type: str
    business_type: str
    city: str
    region: str | None = None
    price_min: int | None = None
    price_max: int | None = None
    stratum: int | None = None
    sort: tuple[str, str] | None = None  # (campo, orden); por defecto el de la config

    @property
    def combo(self) -> str:
        return f"{self.city}:{self.property_type}:{self.business_type}"

    @property
    def range_param(self) -> str:
        return "leaseRange" if self.business_type == "arriendo" else "saleRange"

    @property
    def key(self) -> str:
        """Identificador legible y apto para nombre de archivo."""
        parts = [self.city, self.property_type, self.business_type]
        if self.price_min is not None or self.price_max is not None:
            hi = "max" if self.price_max is None else self.price_max
            parts.append(f"p{self.price_min or 0}-{hi}")
        if self.stratum is not None:
            parts.append(f"e{self.stratum}")
        if self.sort is not None:
            parts.append(f"sort-{self.sort[0]}-{self.sort[1]}")
        return "_".join(parts)

    def params(self, from_: int, size: int, cfg: CrawlCfg) -> list[tuple[str, Any]]:
        p: list[tuple[str, Any]] = [
            ("size", size),
            ("from", from_),
            ("realEstateTypeList", self.property_type),
            ("realEstateBusinessList", self.business_type),
            ("city", self.city),
        ]
        if self.region:
            p.append(("region", self.region))
        sort_field, sort_order = self.sort or (cfg.sort_field, cfg.sort_order)
        p += [("sortField", sort_field), ("sortOrder", sort_order)]
        if self.price_min is not None or self.price_max is not None:
            lo = 0 if self.price_min is None else self.price_min
            hi = MAX_PRICE_VALUE if self.price_max is None else min(self.price_max, MAX_PRICE_VALUE)
            p += [(self.range_param, lo), (self.range_param, hi)]
        if self.stratum is not None:
            p.append(("stratumList", self.stratum))
        return p


@dataclass
class Partition:
    query: SearchQuery
    total_hits: int
    limit: int | None = None  # leer solo los primeros N resultados (partición "cola")

    @property
    def to_read(self) -> int:
        return self.total_hits if self.limit is None else self.limit


@dataclass
class PartitionPlan:
    base: SearchQuery
    base_total: int
    partitions: list[Partition] = field(default_factory=list)

    @property
    def partitions_total(self) -> int:
        return sum(p.total_hits for p in self.partitions)


def search(client: M2Client, query: SearchQuery, cfg: CrawlCfg, from_: int = 0, size: int | None = None) -> dict[str, Any]:
    return client.get_json(SEARCH_PATH, params=query.params(from_, size or cfg.page_size, cfg))


def count(client: M2Client, query: SearchQuery, cfg: CrawlCfg) -> int:
    data = search(client, query, cfg, from_=0, size=1)
    return int(data.get("totalHits") or 0)


def _split_point(lo: int, hi: int) -> int:
    """Punto de corte: geométrico en rangos amplios (los precios son muy sesgados)."""
    if hi - lo <= 1:
        return lo
    if lo > 0 and hi / lo > 4:
        mid = int(math.sqrt(lo * hi))
    elif lo == 0 and hi > 1_000_000:
        mid = int(math.sqrt(1_000_000 * hi))
    else:
        mid = (lo + hi) // 2
    return max(lo, min(mid, hi - 1))


def plan_partitions(client: M2Client, base: SearchQuery, cfg: CrawlCfg) -> PartitionPlan:
    """Parte una consulta en sub-consultas por rango de precio con ≤ partition_threshold resultados."""
    base_total = count(client, base, cfg)
    plan = PartitionPlan(base=base, base_total=base_total)
    # Si cabe en la ventana de 10.000 (con margen), una sola consulta trae todo.
    if base_total <= max(cfg.partition_threshold, cfg.max_window - 100):
        plan.partitions.append(Partition(base, base_total))
        return plan

    top = min(cfg.price_max.get(base.business_type, MAX_PRICE_VALUE), MAX_PRICE_VALUE)
    # Pila de rangos por revisar: [lo, hi] inclusivos.
    pending: list[tuple[int, int, int | None]] = [(0, top, None)]
    while pending:
        lo, hi, known = pending.pop()
        q = replace(base, price_min=lo, price_max=hi)
        n = known if known is not None else count(client, q, cfg)
        log.debug("rango %s-%s → %s", lo, hi, n)
        if n == 0:
            continue
        if n <= cfg.partition_threshold:
            plan.partitions.append(Partition(q, n))
            continue
        if hi - lo <= 1:
            plan.partitions.extend(_split_by_stratum(client, q, cfg))
            continue
        mid = _split_point(lo, hi)
        pending.append((mid + 1, hi, None))
        pending.append((lo, mid, None))
    plan.partitions.sort(key=lambda p: (p.query.price_min or 0, p.query.stratum or 0))

    # Avisos fuera de los rangos (precios absurdos > 99.999.999.999 por errores de
    # digitación): se leen ordenando la consulta base por precio descendente.
    gap = base_total - plan.partitions_total
    if gap > 0:
        tail = replace(base, sort=("precio", "desc"))
        plan.partitions.append(Partition(tail, gap, limit=min(gap + 50, cfg.max_window)))
        log.info("%s: %d avisos fuera de rango de precio → partición cola", base.combo, gap)
    return plan


def _split_by_stratum(client: M2Client, q: SearchQuery, cfg: CrawlCfg) -> list[Partition]:
    log.warning("El rango %s no se puede dividir más por precio; se parte por estrato", q.key)
    out = []
    for e in range(1, 7):
        sq = replace(q, stratum=e)
        n = count(client, sq, cfg)
        if n:
            if n > cfg.max_window:
                log.warning("%s tiene %d resultados; solo se podrán leer %d", sq.key, n, cfg.max_window)
            out.append(Partition(sq, n))
    return out


def iter_pages(
    client: M2Client,
    partition: Partition,
    cfg: CrawlCfg,
    max_pages: int | None = None,
    cached: Callable[[int], dict[str, Any] | None] | None = None,
) -> Iterator[tuple[int, dict[str, Any], bool]]:
    """Itera las páginas (from, respuesta JSON, venía_de_caché) de una partición.

    ``cached(from_)`` permite reanudar una corrida: si devuelve la página ya
    guardada, no se vuelve a pedir.
    """
    limit = min(partition.to_read, cfg.max_window)
    from_ = 0
    pages = 0
    while from_ < limit:
        size = min(cfg.page_size, cfg.max_window - from_)
        if partition.limit is not None:
            size = min(size, limit - from_)
        data = cached(from_) if cached else None
        from_cache = data is not None
        if data is None:
            data = search(client, partition.query, cfg, from_=from_, size=size)
        results = data.get("results")
        if results is None:
            log.warning("Respuesta sin 'results' en %s from=%d: %s", partition.query.key, from_, str(data)[:200])
            return
        yield from_, data, from_cache
        pages += 1
        if not results or (max_pages is not None and pages >= max_pages):
            return
        from_ += cfg.page_size
