"""Carga y validación de la configuración YAML."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field

DEFAULT_CONFIG = Path("config/search.yaml")


class SearchSpec(BaseModel):
    city: str
    region: str | None = None
    property_types: list[str]
    business_types: list[str]


class HttpCfg(BaseModel):
    base_url: str = "https://www.metrocuadrado.com"
    requests_per_second: float = 1.0
    jitter_seconds: float = 0.5
    timeout_seconds: float = 30
    max_retries: int = 5
    max_consecutive_403: int = 5
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    )


class CrawlCfg(BaseModel):
    page_size: int = 50
    max_window: int = 10_000
    partition_threshold: int = 9_500
    sort_field: str = "mfechapublicacion"
    sort_order: str = "asc"
    price_max: dict[str, int] = Field(
        default_factory=lambda: {"venta": 100_000_000_000, "arriendo": 2_000_000_000}
    )


class DetailCfg(BaseModel):
    max_age_days: int = 30
    max_per_run: int = 1500
    keep_html: bool = False


class PathsCfg(BaseModel):
    data_dir: Path = Path("data")
    export_dir: Path = Path("exports")
    db_file: Path = Path("data/m2.duckdb")
    # Corridas cuyas páginas de listado se conservan en data/raw (None = todas).
    # La historia no se pierde: ya quedó en DuckDB.
    keep_raw_runs: int | None = 30


class Config(BaseModel):
    searches: list[SearchSpec]
    http: HttpCfg = HttpCfg()
    crawl: CrawlCfg = CrawlCfg()
    detail: DetailCfg = DetailCfg()
    paths: PathsCfg = PathsCfg()
    root: Path = Path(".")

    @property
    def data_dir(self) -> Path:
        return self._abs(self.paths.data_dir)

    @property
    def export_dir(self) -> Path:
        return self._abs(self.paths.export_dir)

    @property
    def db_file(self) -> Path:
        return self._abs(self.paths.db_file)

    def _abs(self, p: Path) -> Path:
        return p if p.is_absolute() else (self.root / p)

    def combos(self) -> list[tuple[SearchSpec, str, str]]:
        """Todas las combinaciones (búsqueda, tipo de inmueble, tipo de negocio)."""
        return [
            (s, pt, bt)
            for s in self.searches
            for pt in s.property_types
            for bt in s.business_types
        ]


def load_config(path: Path | str | None = None) -> Config:
    path = Path(path) if path else DEFAULT_CONFIG
    if not path.exists():
        # Permite correr el CLI desde cualquier carpeta del proyecto.
        candidate = Path(__file__).resolve().parents[2] / DEFAULT_CONFIG
        if candidate.exists():
            path = candidate
        else:
            raise FileNotFoundError(f"No encuentro el archivo de configuración: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    path = path.resolve()
    root = path.parent.parent if path.parent.name == "config" else path.parent
    return Config(**raw, root=root)
