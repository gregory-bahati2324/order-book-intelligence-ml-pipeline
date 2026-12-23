"""Application settings loaded from environment variables (prefix OBIS_)."""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OBIS_", env_file=".env", extra="ignore")

    exchange: str = "binance_usdm"
    symbols: list[str] = ["BTCUSDT"]
    # Endpoints are configurable because exchange URL layouts change; verify against the
    # current official Binance USD-M Futures documentation before deployment.
    rest_base_url: str = "https://fapi.binance.com"
    ws_base_url: str = "wss://fstream.binance.com"
    # Binance USD-M routes streams by path: @depth on /public, @aggTrade on /market. The
    # collector opens one connection per route. Empty strings = unrouted (simulators only).
    ws_public_path: str = "/public"
    ws_market_path: str = "/market"
    # Log an error / report degraded health when depth flows but no trade arrives this long.
    trade_stall_s: float = 30.0
    snapshot_limit: int = 1000
    depth_speed: str = "100ms"
    ws_queue_max: int = 50_000
    backoff_initial_s: float = 1.0
    backoff_max_s: float = 60.0
    data_dir: Path = Path("./data")
    # Optional remote archive. Keep the secret key in the hosting provider's env vars.
    supabase_url: str | None = None
    supabase_bucket: str = "obis-market-data"
    supabase_secret_key: SecretStr | None = None
    archive_interval_s: float = 15.0
    archive_min_age_s: float = 10.0
    archive_local_retention_hours: float = 1.0
    cors_origins: list[str] = ["http://localhost:5173"]
    log_level: str = "INFO"
    ws_idle_timeout_s: float = 15.0
    store_raw_messages: bool = False  # keep original JSON in the depth stream (larger files)
    storage_queue_max: int = 200_000
    storage_flush_rows: int = 5000
    storage_flush_interval_s: float = 5.0
    storage_max_bytes: int | None = None  # cap on total data dir size; None = unlimited
    storage_min_free_bytes: int = 1_000_000_000  # stop writing below 1 GB free
    snapshot_interval_s: float = 1.0
    snapshot_levels: int = 50
    heatmap_interval_s: float = 1.0
    heatmap_bucket: float = 1.0  # price units per heatmap row (BTCUSDT: 1.0 = $1)
    heatmap_range_bps: float = 25.0  # stored depth either side of mid
    data_source: str = "live"  # "simulated" only when running tools/fake_exchange.py
    # API / live delivery
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    publish_interval_ms: int = 100  # analytics/book publication cadence
    display_levels: int = 25  # levels carried to the WebSocket book view
    analytics_queue_max: int = 50_000
    trade_buffer: int = 500
    ws_max_clients: int = 100
    ws_send_timeout_s: float = 5.0
    ws_max_inbound_per_s: float = 20.0
    ws_min_interval_ms: int = 50
    ws_max_depth: int = 25
    history_max_range_ms: int = 86_400_000
    history_max_rows: int = 100_000


@lru_cache
def get_settings() -> Settings:
    return Settings()
