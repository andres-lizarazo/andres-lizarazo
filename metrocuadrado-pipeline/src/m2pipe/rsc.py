"""Utilidades para leer el payload RSC (React Server Components) de Next.js.

Las páginas de metrocuadrado.com (Next.js App Router) no usan ``__NEXT_DATA__``.
Los datos viajan en bloques ``<script>self.__next_f.push([1,"..."])</script>``
cuyo segundo elemento es un string (escapado como JSON) con el "flight payload".
Concatenando esos strings se obtiene un texto donde los objetos de datos aparecen
como JSON literal, que se puede extraer con ``json.JSONDecoder.raw_decode``.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterator

_PUSH_RE = re.compile(r"self\.__next_f\.push\((\[.*?\])\)</script>", re.S)
_DECODER = json.JSONDecoder()


def flight_payload(html: str) -> str:
    """Concatena los fragmentos de texto del payload RSC de una página."""
    parts: list[str] = []
    for raw in _PUSH_RE.findall(html):
        try:
            arr = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if len(arr) > 1 and isinstance(arr[1], str):
            parts.append(arr[1])
    return "".join(parts)


def iter_json_objects(payload: str, marker: str) -> Iterator[dict[str, Any]]:
    """Itera los objetos JSON que empiezan exactamente con ``marker``.

    ``marker`` debe ser el comienzo literal del objeto, p.ej. ``'{"propertyId"'``.
    """
    start = 0
    while True:
        idx = payload.find(marker, start)
        if idx < 0:
            return
        try:
            obj, end = _DECODER.raw_decode(payload, idx)
        except json.JSONDecodeError:
            start = idx + len(marker)
            continue
        if isinstance(obj, dict):
            yield obj
        start = end


def find_json_object(payload: str, marker: str) -> dict[str, Any] | None:
    return next(iter_json_objects(payload, marker), None)


def find_value_after_key(payload: str, key: str) -> Any:
    """Decodifica el valor JSON que sigue a ``"key":`` (primera aparición)."""
    token = f'"{key}":'
    idx = payload.find(token)
    if idx < 0:
        return None
    value, _ = _DECODER.raw_decode(payload, idx + len(token))
    return value
