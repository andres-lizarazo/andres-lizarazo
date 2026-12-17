"""Cliente HTTP con rate limit, reintentos y detección de bloqueos."""

from __future__ import annotations

import logging
import random
import time
from collections import Counter
from typing import Any, Callable

import httpx

from .config import HttpCfg

log = logging.getLogger(__name__)

Params = list[tuple[str, Any]] | dict[str, Any] | None


class BlockedError(RuntimeError):
    """El sitio respondió 403 demasiadas veces seguidas (posible bloqueo anti-bot)."""


class M2Client:
    def __init__(
        self,
        cfg: HttpCfg,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._sleep = sleep
        self._last_request = 0.0
        self._consecutive_403 = 0
        self.stats: Counter[str] = Counter()
        self._client = httpx.Client(
            base_url=cfg.base_url,
            timeout=cfg.timeout_seconds,
            follow_redirects=True,
            transport=transport,
            headers={
                "User-Agent": cfg.user_agent,
                "Accept-Language": "es-CO,es;q=0.9,en;q=0.6",
            },
        )

    def __enter__(self) -> "M2Client":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ core
    def _throttle(self) -> None:
        interval = 1.0 / self.cfg.requests_per_second if self.cfg.requests_per_second > 0 else 0
        wait = self._last_request + interval + random.uniform(0, self.cfg.jitter_seconds) - time.monotonic()
        if wait > 0:
            self._sleep(wait)

    def _backoff(self, attempt: int, retry_after: str | None = None, base: float = 2.0) -> None:
        if retry_after and retry_after.isdigit():
            delay = float(retry_after)
        else:
            delay = min(120.0, base**attempt) + random.uniform(0, 1)
        log.warning("Reintentando en %.1fs (intento %d)", delay, attempt)
        self._sleep(delay)

    def get(self, url: str, params: Params = None, headers: dict[str, str] | None = None) -> httpx.Response:
        """GET con reintentos. Devuelve la respuesta 200 o 404; lanza en otros casos."""
        last_exc: Exception | None = None
        for attempt in range(1, self.cfg.max_retries + 2):
            self._throttle()
            try:
                resp = self._client.get(url, params=params, headers=headers)
            except httpx.TransportError as exc:  # timeouts, conexión cortada, DNS...
                self._last_request = time.monotonic()
                self.stats["transport_error"] += 1
                last_exc = exc
                log.warning("Error de red en %s: %s", url, exc)
                self._backoff(attempt)
                continue
            self._last_request = time.monotonic()
            self.stats["requests"] += 1
            code = resp.status_code
            if code == 200:
                self._consecutive_403 = 0
                return resp
            self.stats[f"http_{code}"] += 1
            if code == 404:
                self._consecutive_403 = 0
                return resp
            if code == 403:
                self._consecutive_403 += 1
                if self._consecutive_403 >= self.cfg.max_consecutive_403:
                    raise BlockedError(
                        f"{self._consecutive_403} respuestas 403 seguidas: el sitio parece estar "
                        "bloqueando. Espera un rato, baja requests_per_second o revisa el README."
                    )
                self._backoff(attempt, base=4.0)
                continue
            if code == 429 or code >= 500:
                self._backoff(attempt, resp.headers.get("Retry-After"))
                continue
            resp.raise_for_status()
        if last_exc:
            raise last_exc
        raise RuntimeError(f"Agotados los reintentos para {url}")

    # --------------------------------------------------------------- helpers
    def get_json(self, url: str, params: Params = None) -> dict[str, Any]:
        resp = self.get(url, params=params, headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise RuntimeError(f"{url} respondió {resp.status_code}")
        ctype = resp.headers.get("content-type", "")
        if "json" not in ctype:
            raise RuntimeError(f"{url} no devolvió JSON (content-type={ctype!r})")
        return resp.json()

    def get_html(self, url: str) -> str | None:
        """Devuelve el HTML o None si el aviso ya no existe (404)."""
        resp = self.get(url, headers={"Accept": "text/html,application/xhtml+xml"})
        if resp.status_code == 404:
            return None
        return resp.text
