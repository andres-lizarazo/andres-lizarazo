"""Extracción de datos de la página de detalle de un aviso."""

from __future__ import annotations

from typing import Any

from .rsc import flight_payload, iter_json_objects


def extract_detail(html: str, expected_id: str | None = None) -> dict[str, Any] | None:
    """Devuelve el objeto ``{"propertyId": ...}`` embebido en el payload RSC.

    La página trae el objeto dos veces: la primera completa y la segunda con
    referencias RSC (``"$14:props:..."``). Nos quedamos con la primera que
    coincida con el id esperado.
    """
    payload = flight_payload(html)
    for obj in iter_json_objects(payload, '{"propertyId"'):
        if expected_id is None or obj.get("propertyId") == expected_id:
            return obj
    return None
