from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from funding_terminal.domain.enums import FeeDeductionAsset
from funding_terminal.domain.funding import DEFAULT_CURRENT_FUNDING_STALE_SECONDS


class Settings(BaseSettings):
    app_host: str = "127.0.0.1"
    app_port: int = Field(default=8000, ge=1, le=65535)
    app_debug: bool = False

    database_url: str = ""

    binance_spot_base_url: str = "https://api.binance.com"
    binance_futures_base_url: str = "https://fapi.binance.com"
    binance_http_timeout_seconds: float = Field(default=10.0, gt=0)
    bybit_base_url: str = "https://api.bybit.com"
    bybit_http_timeout_seconds: float = Field(default=10.0, gt=0)
    market_data_stale_seconds: int = Field(default=10, gt=0)
    promised_funding_capture_minutes_before: int = Field(default=5, gt=0)
    funding_observer_poll_seconds: int = Field(default=60, gt=0)
    current_funding_stale_seconds: int = Field(default=DEFAULT_CURRENT_FUNDING_STALE_SECONDS, gt=0)
    collector_poll_seconds: int = Field(default=5, gt=0)
    collector_metadata_seconds: int = Field(default=21600, ge=60)
    collector_history_batch_size: int = Field(default=10, ge=1, le=100)
    collector_history_seconds: int = Field(default=30, ge=5)
    collector_candidates_seconds: int = Field(default=300, ge=30)
    collector_ranking_seconds: int = Field(default=120, ge=30)
    simple_trading_mode: bool = True
    binance_request_interval_seconds: float = Field(default=1.0, ge=1.0)
    bybit_request_interval_seconds: float = Field(default=0.5, ge=0.5)
    max_hedge_mismatch_rate: Decimal = Field(default=Decimal("0.001"), ge=0)
    spot_fee_deduction_asset: FeeDeductionAsset = FeeDeductionAsset.BASE
    adverse_basis_change_rate: Decimal = Field(default=Decimal("0.005"), ge=0)
    marginal_net_return_rate: Decimal = Field(default=Decimal("0.001"), ge=0)
    opportunity_input_candidates_limit: int = Field(default=30, gt=0, le=500)
    opportunity_holding_days: Decimal = Field(default=Decimal("7"), gt=0)
    opportunity_max_concurrency: int = Field(default=5, gt=0, le=20)
    opportunity_max_break_even_days: Decimal = Field(default=Decimal("14"), gt=0)
    opportunity_stale_seconds: int = Field(default=300, gt=0)
    opportunity_net_return_score_cap: Decimal = Field(default=Decimal("0.02"), gt=0)
    opportunity_slippage_score_cap: Decimal = Field(default=Decimal("0.005"), gt=0)
    opportunity_basis_score_cap: Decimal = Field(default=Decimal("0.01"), gt=0)
    opportunity_strong_score_threshold: Decimal = Field(default=Decimal("80"), ge=0, le=100)
    opportunity_good_score_threshold: Decimal = Field(default=Decimal("65"), ge=0, le=100)
    opportunity_marginal_score_threshold: Decimal = Field(default=Decimal("45"), ge=0, le=100)

    import_max_rows: int = Field(default=1000, gt=0, le=50_000)

    log_level: str = "INFO"
    project_root: Path = Field(default_factory=lambda: Path(__file__).resolve().parents[2])

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("app_host")
    @classmethod
    def localhost_only_by_default(cls, value: str) -> str:
        if not value.strip():
            return "127.0.0.1"
        return value.strip()

    @field_validator("binance_spot_base_url", "binance_futures_base_url", "bybit_base_url")
    @classmethod
    def trim_url(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        return value.upper().strip()

    @property
    def migrations_dir(self) -> Path:
        return self.project_root / "migrations"

    @property
    def masked_database_url(self) -> str:
        if not self.database_url:
            return ""
        parsed = urlsplit(self.database_url)
        if not parsed.netloc:
            return self.database_url
        username = parsed.username or ""
        hostname = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        auth = f"{username}:***@" if username else ""
        return urlunsplit((parsed.scheme, f"{auth}{hostname}{port}", parsed.path, "", ""))


@lru_cache
def get_settings() -> Settings:
    return Settings()
