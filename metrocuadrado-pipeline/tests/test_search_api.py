"""Pruebas del particionado y la paginación con un servidor falso (httpx.MockTransport)."""

import json
import random
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from m2pipe.config import CrawlCfg, HttpCfg
from m2pipe.crawl import combo_matches
from m2pipe.http import BlockedError, M2Client
from m2pipe.search_api import MAX_PRICE_VALUE, SearchQuery, iter_pages, plan_partitions

random.seed(7)
# 25.000 avisos falsos con precios sesgados (lognormal), algunos sin precio
PRICES = [0] * 12 + [int(random.lognormvariate(20, 0.8)) for _ in range(25_000)]
PRICES += [6_400_000_000_000, 3_000_000_000_000, 150_000_000_000]  # precios absurdos (> tope de la API)


def fake_api(request: httpx.Request) -> httpx.Response:
    qs = parse_qs(urlparse(str(request.url)).query)
    if "sortField" not in qs:
        return httpx.Response(200, json={"totalHits": 0, "regionFallback": {}, "results": []})
    rng = [int(v) for v in qs.get("saleRange", [])]
    if any(v > MAX_PRICE_VALUE for v in rng):
        return httpx.Response(200, text="<html>error</html>", headers={"content-type": "text/html"})
    matching = [i for i, p in enumerate(PRICES) if not rng or rng[0] <= p <= rng[1]]
    if qs["sortField"][0] == "precio":
        matching.sort(key=lambda i: PRICES[i], reverse=qs["sortOrder"][0] == "desc")
    frm, size = int(qs["from"][0]), int(qs["size"][0])
    if frm + size > 10_000:
        return httpx.Response(200, json={"error": "window"})
    page = [{"midinmueble": f"ID{i}", "mvalorventa": PRICES[i]} for i in matching[frm: frm + size]]
    return httpx.Response(200, json={"totalHits": len(matching), "totalEntries": min(len(matching), 10_000),
                                     "results": page, "highlights": []})


@pytest.fixture
def client():
    c = M2Client(HttpCfg(requests_per_second=0, jitter_seconds=0), transport=httpx.MockTransport(fake_api),
                 sleep=lambda s: None)
    yield c
    c.close()


def test_params_include_sort_and_ranges():
    q = SearchQuery("apartamento", "arriendo", "bogota", "CUNDINAMARCA", price_min=0, price_max=0)
    p = q.params(0, 50, CrawlCfg())
    assert ("sortField", "mfechapublicacion") in p
    assert p.count(("leaseRange", 0)) == 2  # [0, 0] no se convierte en [0, max]
    q2 = SearchQuery("casa", "venta", "bogota", price_min=10, price_max=10**13)
    assert ("saleRange", MAX_PRICE_VALUE) in q2.params(0, 50, CrawlCfg())


def test_partition_covers_all_priced_listings(client):
    cfg = CrawlCfg(partition_threshold=9_500)
    base = SearchQuery("apartamento", "venta", "bogota", "CUNDINAMARCA")
    plan = plan_partitions(client, base, cfg)
    assert plan.base_total == len(PRICES)
    assert len(plan.partitions) >= 3
    assert all(p.total_hits <= 9_500 for p in plan.partitions)
    # los rangos no se solapan y, con la partición "cola", cubren todos los avisos
    assert plan.partitions_total == len(PRICES)
    tail = plan.partitions[-1]
    assert tail.query.sort == ("precio", "desc") and tail.total_hits == 3 and tail.limit == 53

    ids = set()
    for part in plan.partitions:
        for _, data, _ in iter_pages(client, part, cfg):
            ids.update(x["midinmueble"] for x in data["results"])
    assert len(ids) == len(PRICES)


def test_small_query_single_partition(client):
    cfg = CrawlCfg(partition_threshold=30_000)
    plan = plan_partitions(client, SearchQuery("casa", "venta", "bogota"), cfg)
    assert len(plan.partitions) == 1
    assert plan.partitions[0].query.price_min is None


def test_iter_pages_max_pages_and_cache(client):
    cfg = CrawlCfg(partition_threshold=30_000)
    plan = plan_partitions(client, SearchQuery("casa", "venta", "bogota"), cfg)
    calls = []

    def cached(frm):
        calls.append(frm)
        return {"results": [{"midinmueble": "X"}]} if frm == 0 else None

    pages = list(iter_pages(client, plan.partitions[0], cfg, max_pages=3, cached=cached))
    assert [p[0] for p in pages] == [0, 50, 100]
    assert [p[2] for p in pages] == [True, False, False]


def test_blocked_error_after_consecutive_403():
    c = M2Client(HttpCfg(requests_per_second=0, jitter_seconds=0, max_consecutive_403=3, max_retries=10),
                 transport=httpx.MockTransport(lambda r: httpx.Response(403)), sleep=lambda s: None)
    with pytest.raises(BlockedError):
        c.get("/x")


def test_retry_on_500_then_ok():
    state = {"n": 0}

    def flaky(request):
        state["n"] += 1
        return httpx.Response(500) if state["n"] < 3 else httpx.Response(200, json={"ok": True})

    c = M2Client(HttpCfg(requests_per_second=0, jitter_seconds=0), transport=httpx.MockTransport(flaky),
                 sleep=lambda s: None)
    assert c.get_json("/x") == {"ok": True}
    assert state["n"] == 3


def test_combo_matches():
    assert combo_matches(None, "bogota:casa:venta")
    assert combo_matches(["casa:venta"], "bogota:casa:venta")
    assert combo_matches(["casa"], "bogota:casa:arriendo")
    assert not combo_matches(["apartamento:venta"], "bogota:casa:venta")
