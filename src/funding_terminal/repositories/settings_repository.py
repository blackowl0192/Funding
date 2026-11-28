from __future__ import annotations

from decimal import Decimal

import asyncpg

from funding_terminal.db.database import Database
from funding_terminal.domain.enums import ExecutionMode
from funding_terminal.domain.models import TradingSettings
from funding_terminal.services.settings_service import DEFAULT_TRADING_SETTINGS


class SettingsRepository:
    def __init__(self, db: Database | asyncpg.Connection) -> None:
        self._db = db

    async def get(self) -> TradingSettings:
        row = await self._db.fetchrow(
            """
            SELECT total_capital,
                   spot_budget,
                   futures_margin_budget,
                   futures_leverage,
                   quote_asset,
                   spot_maker_base_fee,
                   spot_taker_base_fee,
                   futures_maker_base_fee,
                   futures_taker_base_fee,
                   fee_discount_rate,
                   default_execution_mode,
                   exit_negative_events_threshold,
                   exit_min_positive_persistence,
                   exit_short_window_events,
                   watch_short_mean_threshold,
                   funding_trend_tolerance_rate,
                   candidate_history_days,
                   candidate_min_mean_funding_rate,
                   candidate_min_median_funding_rate,
                   candidate_min_positive_ratio,
                   candidate_min_stability_score,
                   candidate_min_funding_events,
                   candidate_allow_current_negative,
                   candidate_max_current_negative_rate,
                   candidate_require_good_data_quality,
                   candidate_bootstrap_history_days
            FROM trading_settings
            WHERE id = 1
            """
        )
        if row is None:
            return DEFAULT_TRADING_SETTINGS
        return TradingSettings(
            total_capital=Decimal(row["total_capital"]),
            spot_budget=Decimal(row["spot_budget"]),
            futures_margin_budget=Decimal(row["futures_margin_budget"]),
            futures_leverage=int(row["futures_leverage"]),
            quote_asset=str(row["quote_asset"]),
            spot_maker_base_fee=Decimal(row["spot_maker_base_fee"]),
            spot_taker_base_fee=Decimal(row["spot_taker_base_fee"]),
            futures_maker_base_fee=Decimal(row["futures_maker_base_fee"]),
            futures_taker_base_fee=Decimal(row["futures_taker_base_fee"]),
            fee_discount_rate=Decimal(row["fee_discount_rate"]),
            default_execution_mode=ExecutionMode(str(row["default_execution_mode"])),
            exit_negative_events_threshold=int(row["exit_negative_events_threshold"]),
            exit_min_positive_persistence=Decimal(row["exit_min_positive_persistence"]),
            exit_short_window_events=int(row["exit_short_window_events"]),
            watch_short_mean_threshold=Decimal(row["watch_short_mean_threshold"]),
            funding_trend_tolerance_rate=Decimal(row["funding_trend_tolerance_rate"]),
            candidate_history_days=int(row["candidate_history_days"]),
            candidate_min_mean_funding_rate=Decimal(row["candidate_min_mean_funding_rate"]),
            candidate_min_median_funding_rate=Decimal(row["candidate_min_median_funding_rate"]),
            candidate_min_positive_ratio=Decimal(row["candidate_min_positive_ratio"]),
            candidate_min_stability_score=Decimal(row["candidate_min_stability_score"]),
            candidate_min_funding_events=int(row["candidate_min_funding_events"]),
            candidate_allow_current_negative=bool(row["candidate_allow_current_negative"]),
            candidate_max_current_negative_rate=Decimal(row["candidate_max_current_negative_rate"]),
            candidate_require_good_data_quality=bool(row["candidate_require_good_data_quality"]),
            candidate_bootstrap_history_days=int(row["candidate_bootstrap_history_days"]),
        )

    async def update(self, settings: TradingSettings) -> None:
        await self._db.execute(
            """
            INSERT INTO trading_settings (
                id,
                total_capital,
                spot_budget,
                futures_margin_budget,
                futures_leverage,
                quote_asset,
                spot_maker_base_fee,
                spot_taker_base_fee,
                futures_maker_base_fee,
                futures_taker_base_fee,
                fee_discount_rate,
                default_execution_mode,
                exit_negative_events_threshold,
                exit_min_positive_persistence,
                exit_short_window_events,
                watch_short_mean_threshold,
                funding_trend_tolerance_rate,
                candidate_history_days,
                candidate_min_mean_funding_rate,
                candidate_min_median_funding_rate,
                candidate_min_positive_ratio,
                candidate_min_stability_score,
                candidate_min_funding_events,
                candidate_allow_current_negative,
                candidate_max_current_negative_rate,
                candidate_require_good_data_quality,
                candidate_bootstrap_history_days,
                updated_at
            )
            VALUES (
                1, $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                $11, $12, $13, $14, $15, $16, $17, $18, $19, $20,
                $21, $22, $23, $24, $25, $26, NOW()
            )
            ON CONFLICT (id) DO UPDATE SET
                total_capital = EXCLUDED.total_capital,
                spot_budget = EXCLUDED.spot_budget,
                futures_margin_budget = EXCLUDED.futures_margin_budget,
                futures_leverage = EXCLUDED.futures_leverage,
                quote_asset = EXCLUDED.quote_asset,
                spot_maker_base_fee = EXCLUDED.spot_maker_base_fee,
                spot_taker_base_fee = EXCLUDED.spot_taker_base_fee,
                futures_maker_base_fee = EXCLUDED.futures_maker_base_fee,
                futures_taker_base_fee = EXCLUDED.futures_taker_base_fee,
                fee_discount_rate = EXCLUDED.fee_discount_rate,
                default_execution_mode = EXCLUDED.default_execution_mode,
                exit_negative_events_threshold = EXCLUDED.exit_negative_events_threshold,
                exit_min_positive_persistence = EXCLUDED.exit_min_positive_persistence,
                exit_short_window_events = EXCLUDED.exit_short_window_events,
                watch_short_mean_threshold = EXCLUDED.watch_short_mean_threshold,
                funding_trend_tolerance_rate = EXCLUDED.funding_trend_tolerance_rate,
                candidate_history_days = EXCLUDED.candidate_history_days,
                candidate_min_mean_funding_rate = EXCLUDED.candidate_min_mean_funding_rate,
                candidate_min_median_funding_rate = EXCLUDED.candidate_min_median_funding_rate,
                candidate_min_positive_ratio = EXCLUDED.candidate_min_positive_ratio,
                candidate_min_stability_score = EXCLUDED.candidate_min_stability_score,
                candidate_min_funding_events = EXCLUDED.candidate_min_funding_events,
                candidate_allow_current_negative = EXCLUDED.candidate_allow_current_negative,
                candidate_max_current_negative_rate = EXCLUDED.candidate_max_current_negative_rate,
                candidate_require_good_data_quality = EXCLUDED.candidate_require_good_data_quality,
                candidate_bootstrap_history_days = EXCLUDED.candidate_bootstrap_history_days,
                updated_at = NOW()
            """,
            settings.total_capital,
            settings.spot_budget,
            settings.futures_margin_budget,
            settings.futures_leverage,
            settings.quote_asset,
            settings.spot_maker_base_fee,
            settings.spot_taker_base_fee,
            settings.futures_maker_base_fee,
            settings.futures_taker_base_fee,
            settings.fee_discount_rate,
            settings.default_execution_mode.value,
            settings.exit_negative_events_threshold,
            settings.exit_min_positive_persistence,
            settings.exit_short_window_events,
            settings.watch_short_mean_threshold,
            settings.funding_trend_tolerance_rate,
            settings.candidate_history_days,
            settings.candidate_min_mean_funding_rate,
            settings.candidate_min_median_funding_rate,
            settings.candidate_min_positive_ratio,
            settings.candidate_min_stability_score,
            settings.candidate_min_funding_events,
            settings.candidate_allow_current_negative,
            settings.candidate_max_current_negative_rate,
            settings.candidate_require_good_data_quality,
            settings.candidate_bootstrap_history_days,
        )
