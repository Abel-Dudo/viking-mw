"""配置加载。所有环境变量在此集中处理，带默认值。"""
from __future__ import annotations
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    port: int
    db_path: str
    log_level: str

    openviking_url: str
    openviking_api_key: str

    refiner_backend: str
    refiner_api_key: str
    refiner_model: str

    batch_interval_sec: int
    batch_threshold: int
    batch_max_per_run: int
    event_retention_days: int


def load() -> Settings:
    return Settings(
        port=int(os.getenv("VIKING_MW_PORT", "9180")),
        db_path=os.getenv("VIKING_MW_DB", "/data/cache.db"),
        log_level=os.getenv("LOG_LEVEL", "info"),

        openviking_url=os.getenv("OPENVIKING_URL", "http://openviking:1933").rstrip("/"),
        openviking_api_key=os.getenv("OPENVIKING_API_KEY", ""),

        refiner_backend=os.getenv("REFINER_BACKEND", "http://host.docker.internal:8317").rstrip("/"),
        refiner_api_key=os.getenv("REFINER_API_KEY", ""),
        refiner_model=os.getenv("REFINER_MODEL", "claude-opus-4-7"),

        batch_interval_sec=int(os.getenv("BATCH_INTERVAL_SEC", "300")),
        batch_threshold=int(os.getenv("BATCH_THRESHOLD", "50")),
        batch_max_per_run=int(os.getenv("BATCH_MAX_PER_RUN", "200")),
        event_retention_days=int(os.getenv("EVENT_RETENTION_DAYS", "7")),
    )


SETTINGS = load()
