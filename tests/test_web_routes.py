from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from funding_terminal.config import Settings
from funding_terminal.domain.enums import ExecutionMode, MappingStatus
from funding_terminal.web.formatting import (
    format_days_display,
    format_decimal_display,
    format_percent_display,
    format_score,
    format_usdt_display,
)
from funding_terminal.web.routes import router


class FakeDb:
    @asynccontextmanager
    async def transaction(self):
        yield self

    @asynccontextmanager
    async def job_lock(self, name: str):
        yield

    def __init__(self, *, candidate_count: int = 2) -> None:
        self.market_quotes = {}
        self.route_market_snapshots = {}
        self.candidate_count = candidate_count

    async def health_check(self) -> bool:
        return True

    async def fetchrow(self, query: str, *args: object):
        if "FROM route_opportunities" in query:
            return _opportunity_row()
        if "FROM opportunity_refresh_runs" in query:
            return _opportunity_run_row()
        if "FROM funding_settlement_observations" in query:
            return {
                "pending_promised": 0,
                "captured_promised": 1,
                "missed_promised": 0,
                "pending_realized": 0,
                "confirmed_realized": 1,
                "last_observation": datetime.now(UTC),
                "next_due_settlement": None,
            }
        if "FROM trading_settings" in query and "FROM effective_candidates" not in query:
            return {
                "total_capital": Decimal("4000"),
                "spot_budget": Decimal("2000"),
                "futures_margin_budget": Decimal("2000"),
                "futures_leverage": 1,
                "quote_asset": "USDT",
                "spot_maker_base_fee": Decimal("0.001"),
                "spot_taker_base_fee": Decimal("0.001"),
                "futures_maker_base_fee": Decimal("0.0002"),
                "futures_taker_base_fee": Decimal("0.0005"),
                "fee_discount_rate": Decimal("0.45"),
                "default_execution_mode": ExecutionMode.TAKER.value,
                "exit_negative_events_threshold": 3,
                "exit_min_positive_persistence": Decimal("0.50"),
                "exit_short_window_events": 3,
                "watch_short_mean_threshold": Decimal("0.00005"),
                "funding_trend_tolerance_rate": Decimal("0.00005"),
                "candidate_history_days": 14,
                "candidate_min_mean_funding_rate": Decimal("0"),
                "candidate_min_median_funding_rate": Decimal("0"),
                "candidate_min_positive_ratio": Decimal("0.70"),
                "candidate_min_stability_score": Decimal("60"),
                "candidate_min_funding_events": 30,
                "candidate_allow_current_negative": True,
                "candidate_max_current_negative_rate": Decimal("-0.0001"),
                "candidate_require_good_data_quality": True,
                "candidate_bootstrap_history_days": 30,
            }
        if "FROM funding_candidates" in query:
            return {
                "discovered_assets": 2,
                "assets_with_routes": 2,
                "funding_eligible": 1,
                "ready_for_analysis": 1,
                "rejected": 1,
                "last_refresh": datetime.now(UTC),
                "last_successful_funding_sync": datetime.now(UTC),
            }
        if "AS tracked" in query:
            return {
                "tracked": 1,
                "history_synced": 1,
                "failed": 0,
                "current_positive": 1,
                "current_negative": 0,
                "stale": 0,
                "last_sync": datetime.now(UTC),
            }
        if "COUNT(*) FILTER" in query:
            return {
                "total_symbols": 1,
                "eligible_symbols": 1,
                "enabled_symbols": 1,
                "rejected_symbols": 0,
            }
        if "enabled_exchanges" in query:
            return {
                "enabled_exchanges": 2,
                "assets": 1,
                "active_exchange_instruments": 4,
                "eligible_routes": 4,
                "binance_funding_instruments": 1,
                "bybit_funding_instruments": 1,
            }
        if "FROM symbols" in query and "futures_symbol" in query:
            return {
                "id": 1,
                "base_asset": "BTC",
                "futures_symbol": "BTCUSDT",
            }
        if "FROM funding_current" in query:
            return {
                "symbol_id": 1,
                "futures_symbol": "BTCUSDT",
                "mark_price": Decimal("65000"),
                "index_price": Decimal("64990"),
                "last_funding_rate": Decimal("0.0001"),
                "next_funding_time": datetime.now(UTC),
                "interest_rate": Decimal("0.0001"),
                "funding_interval_hours": Decimal("8"),
                "updated_at": datetime.now(UTC),
                "exchange_id": 2,
                "futures_instrument_id": 21,
                "exchange_code": "BYBIT",
            }
        return None

    async def fetchval(self, query: str, *args: object):
        if "FROM route_opportunities" in query and "COUNT" in query:
            return 1
        if "FROM funding_candidates" in query and "COUNT" in query:
            return len(self._filtered_candidate_rows(args))
        if "COUNT(*)" in query:
            return 1
        return None

    async def fetch(self, query: str, *args: object):
        if "FROM route_opportunities" in query:
            rows = [_opportunity_row()]
            int_args = [int(arg) for arg in args if isinstance(arg, int)]
            if len(int_args) >= 2:
                limit, offset = int_args[-2], int_args[-1]
                rows = rows[offset : offset + limit]
            return rows
        if "BOOL_OR" in query:
            return [
                {
                    "base_asset": "BTC",
                    "binance_spot": True,
                    "binance_perpetual": True,
                    "bybit_spot": True,
                    "bybit_perpetual": True,
                }
            ]
        if "FROM market_quotes mq" in query:
            instrument_ids = set(args[0]) if args else set()
            rows = []
            for instrument_id in instrument_ids:
                quote = self.market_quotes.get(instrument_id)
                if quote is None:
                    continue
                rows.append({**quote, **_instrument_meta(instrument_id)})
            return rows
        if "FROM route_market_snapshots" in query:
            route_ids = set(args[0]) if args else set()
            return [
                snapshot
                for route_id, snapshot in self.route_market_snapshots.items()
                if route_id in route_ids
            ]
        if "FROM funding_settlement_observations fso" in query:
            return [
                {
                    "id": 1,
                    "futures_instrument_id": 21,
                    "exchange_id": 2,
                    "futures_symbol": "BTCUSDT",
                    "base_asset": "BTC",
                    "exchange_code": "BYBIT",
                    "funding_time": datetime.now(UTC),
                    "promised_funding_rate": Decimal("0.00052"),
                    "promised_observed_at": datetime.now(UTC),
                    "realized_funding_rate": Decimal("0.00047"),
                    "realized_observed_at": datetime.now(UTC),
                    "promised_status": "CAPTURED",
                    "realized_status": "CONFIRMED",
                    "created_at": datetime.now(UTC),
                    "updated_at": datetime.now(UTC),
                }
            ]
        if "FROM funding_candidates" in query:
            if "base_asset = ANY" in query:
                assets = next((arg for arg in args if isinstance(arg, list)), [])
                rows = [
                    row
                    for row in self._candidate_rows()
                    if str(row["base_asset"]) in set(assets)
                ]
            else:
                rows = self._filtered_candidate_rows(args)
            int_args = [int(arg) for arg in args if isinstance(arg, int)]
            if len(int_args) >= 2:
                limit, offset = int_args[-2], int_args[-1]
                rows = rows[offset : offset + limit]
            return rows
        if "FROM funding_current c" in query:
            return [
                {
                    "symbol_id": 1,
                    "futures_symbol": "BTCUSDT",
                    "mark_price": Decimal("65000"),
                    "index_price": Decimal("64990"),
                    "last_funding_rate": Decimal("0.0001"),
                    "next_funding_time": datetime.now(UTC),
                    "interest_rate": Decimal("0.0001"),
                    "funding_interval_hours": Decimal("8"),
                    "updated_at": datetime.now(UTC),
                    "exchange_id": 2,
                    "futures_instrument_id": 21,
                    "exchange_code": "BYBIT",
                }
            ]
        if "FROM exchange_fee_schedules fs" in query:
            return [
                {
                    "exchange_code": "BINANCE",
                    "execution_broker": "TIGER",
                    "market_type": "SPOT",
                    "maker_base_fee": Decimal("0.00055"),
                    "taker_base_fee": Decimal("0.001"),
                    "discount_rate": Decimal("0"),
                    "rebate_rate": None,
                    "fee_review_required": False,
                },
                {
                    "exchange_code": "BINANCE",
                    "execution_broker": "TIGER",
                    "market_type": "PERPETUAL",
                    "maker_base_fee": Decimal("0.0002"),
                    "taker_base_fee": Decimal("0.0005"),
                    "discount_rate": Decimal("0"),
                    "rebate_rate": None,
                    "fee_review_required": False,
                },
                {
                    "exchange_code": "BYBIT",
                    "execution_broker": "TIGER",
                    "market_type": "SPOT",
                    "maker_base_fee": Decimal("0.001"),
                    "taker_base_fee": Decimal("0.001"),
                    "discount_rate": Decimal("0"),
                    "rebate_rate": None,
                    "fee_review_required": False,
                },
                {
                    "exchange_code": "BYBIT",
                    "execution_broker": "TIGER",
                    "market_type": "PERPETUAL",
                    "maker_base_fee": Decimal("0.0002"),
                    "taker_base_fee": Decimal("0.0005"),
                    "discount_rate": Decimal("0"),
                    "rebate_rate": None,
                    "fee_review_required": False,
                },
            ]
        if "FROM strategy_routes" in query:
            return [
                {
                    "id": 1,
                    "symbol_id": 1,
                    "base_asset": "BTC",
                    "quote_asset": "USDT",
                    "spot_exchange": "BINANCE",
                    "spot_symbol": "BTCUSDT",
                    "spot_instrument_id": 10,
                    "futures_exchange": "BYBIT",
                    "futures_symbol": "BTCUSDT",
                    "futures_instrument_id": 21,
                    "execution_broker": "TIGER",
                    "route_status": "ACTIVE",
                    "route_eligible": True,
                }
            ]
        if "WHERE ei.id = ANY" in query:
            return [
                _instrument_row(10, "BINANCE", "SPOT"),
                _instrument_row(21, "BYBIT", "PERPETUAL"),
            ]
        if "FROM exchange_instruments ei" in query:
            market_type = str(args[0])
            exchange_filter = args[1]
            exchange_code = exchange_filter[0] if exchange_filter else "BINANCE"
            if market_type == "SPOT":
                instrument_id = 10 if exchange_code == "BINANCE" else 11
            else:
                instrument_id = 20 if exchange_code == "BINANCE" else 21
            return [_instrument_row(instrument_id, exchange_code, market_type)]
        if "FROM exchange_capital_allocations ca" in query:
            return [
                {
                    "exchange_code": "BINANCE",
                    "available_capital_usdt": Decimal("4000"),
                    "spot_budget_limit": Decimal("2500"),
                    "futures_margin_budget_limit": Decimal("1500"),
                    "reserve_usdt": Decimal("0"),
                    "futures_leverage": 2,
                    "enabled": True,
                },
                {
                    "exchange_code": "BYBIT",
                    "available_capital_usdt": Decimal("2000"),
                    "spot_budget_limit": Decimal("0"),
                    "futures_margin_budget_limit": Decimal("1500"),
                    "reserve_usdt": Decimal("0"),
                    "futures_leverage": 2,
                    "enabled": True,
                },
            ]
        if "FROM symbols" in query and "funding_statistics st" in query:
            return [
                {
                    "symbol_id": 1,
                    "base_asset": "BTC",
                    "futures_symbol": "BTCUSDT",
                    "futures_instrument_id": 21,
                    "exchange_id": 2,
                    "exchange_code": "BYBIT",
                    "current_symbol_id": 1,
                    "current_futures_symbol": "BTCUSDT",
                    "mark_price": Decimal("65000"),
                    "index_price": Decimal("64990"),
                    "last_funding_rate": Decimal("0.0001"),
                    "next_funding_time": datetime.now(UTC),
                    "interest_rate": Decimal("0.0001"),
                    "current_interval_hours": Decimal("8"),
                    "current_updated_at": datetime.now(UTC),
                    "id": 1,
                    "window_days": 14,
                    "calculated_at": datetime.now(UTC),
                    "event_count": 42,
                    "first_event_at": datetime.now(UTC),
                    "last_event_at": datetime.now(UTC),
                    "mean_rate": Decimal("0.0001"),
                    "median_rate": Decimal("0.0001"),
                    "min_rate": Decimal("0.0001"),
                    "max_rate": Decimal("0.0001"),
                    "stddev_rate": Decimal("0"),
                    "cumulative_rate": Decimal("0.0042"),
                    "positive_count": 42,
                    "negative_count": 0,
                    "zero_count": 0,
                    "positive_ratio": Decimal("1"),
                    "negative_ratio": Decimal("0"),
                    "current_positive_streak": 42,
                    "longest_positive_streak": 42,
                    "current_negative_streak": 0,
                    "longest_negative_streak": 0,
                    "average_positive_rate": Decimal("0.0001"),
                    "average_negative_rate": Decimal("0"),
                    "funding_interval_hours": Decimal("8"),
                    "estimated_events_per_day": Decimal("3"),
                    "estimated_daily_rate": Decimal("0.0003"),
                    "estimated_30d_rate": Decimal("0.009"),
                    "negative_events_last_24h": 0,
                    "negative_events_last_3d": 0,
                    "stability_score": Decimal("99"),
                    "trend": "STABLE",
                    "reversal_warning": False,
                    "data_quality": "GOOD",
                    "st7_id": None,
                    "st14_id": 1,
                    "st14_symbol_id": 1,
                    "st14_window_days": 14,
                    "st14_calculated_at": datetime.now(UTC),
                    "st14_event_count": 42,
                    "st14_first_event_at": datetime.now(UTC),
                    "st14_last_event_at": datetime.now(UTC),
                    "st14_mean_rate": Decimal("0.0001"),
                    "st14_median_rate": Decimal("0.0001"),
                    "st14_min_rate": Decimal("0.0001"),
                    "st14_max_rate": Decimal("0.0001"),
                    "st14_stddev_rate": Decimal("0"),
                    "st14_cumulative_rate": Decimal("0.0042"),
                    "st14_positive_count": 42,
                    "st14_negative_count": 0,
                    "st14_zero_count": 0,
                    "st14_positive_ratio": Decimal("1"),
                    "st14_negative_ratio": Decimal("0"),
                    "st14_current_positive_streak": 42,
                    "st14_longest_positive_streak": 42,
                    "st14_current_negative_streak": 0,
                    "st14_longest_negative_streak": 0,
                    "st14_average_positive_rate": Decimal("0.0001"),
                    "st14_average_negative_rate": Decimal("0"),
                    "st14_funding_interval_hours": Decimal("8"),
                    "st14_estimated_events_per_day": Decimal("3"),
                    "st14_estimated_daily_rate": Decimal("0.0003"),
                    "st14_estimated_30d_rate": Decimal("0.009"),
                    "st14_negative_events_last_24h": 0,
                    "st14_negative_events_last_3d": 0,
                    "st14_stability_score": Decimal("99"),
                    "st14_trend": "STABLE",
                    "st14_reversal_warning": False,
                    "st14_data_quality": "GOOD",
                    "st30_id": 2,
                    "st30_symbol_id": 1,
                    "st30_window_days": 30,
                    "st30_calculated_at": datetime.now(UTC),
                    "st30_event_count": 90,
                    "st30_first_event_at": datetime.now(UTC),
                    "st30_last_event_at": datetime.now(UTC),
                    "st30_mean_rate": Decimal("0.0001"),
                    "st30_median_rate": Decimal("0.0001"),
                    "st30_min_rate": Decimal("0.0001"),
                    "st30_max_rate": Decimal("0.0001"),
                    "st30_stddev_rate": Decimal("0"),
                    "st30_cumulative_rate": Decimal("0.009"),
                    "st30_positive_count": 90,
                    "st30_negative_count": 0,
                    "st30_zero_count": 0,
                    "st30_positive_ratio": Decimal("1"),
                    "st30_negative_ratio": Decimal("0"),
                    "st30_current_positive_streak": 90,
                    "st30_longest_positive_streak": 90,
                    "st30_current_negative_streak": 0,
                    "st30_longest_negative_streak": 0,
                    "st30_average_positive_rate": Decimal("0.0001"),
                    "st30_average_negative_rate": Decimal("0"),
                    "st30_funding_interval_hours": Decimal("8"),
                    "st30_estimated_events_per_day": Decimal("3"),
                    "st30_estimated_daily_rate": Decimal("0.0003"),
                    "st30_estimated_30d_rate": Decimal("0.009"),
                    "st30_negative_events_last_24h": 0,
                    "st30_negative_events_last_3d": 0,
                    "st30_stability_score": Decimal("99"),
                    "st30_trend": "STABLE",
                    "st30_reversal_warning": False,
                    "st30_data_quality": "GOOD",
                    "history_synced_at": datetime.now(UTC),
                    "history_start_at": datetime.now(UTC),
                    "history_end_at": datetime.now(UTC),
                    "last_success_at": datetime.now(UTC),
                    "last_error_at": None,
                    "last_error": None,
                    "events_synced": 90,
                }
            ]
        if "FROM funding_statistics" in query:
            return [
                {
                    "id": 1,
                    "symbol_id": 1,
                    "window_days": 14,
                    "calculated_at": datetime.now(UTC),
                    "event_count": 42,
                    "first_event_at": datetime.now(UTC),
                    "last_event_at": datetime.now(UTC),
                    "mean_rate": Decimal("0.0001"),
                    "median_rate": Decimal("0.0001"),
                    "min_rate": Decimal("0.0001"),
                    "max_rate": Decimal("0.0001"),
                    "stddev_rate": Decimal("0"),
                    "cumulative_rate": Decimal("0.0042"),
                    "positive_count": 42,
                    "negative_count": 0,
                    "zero_count": 0,
                    "positive_ratio": Decimal("1"),
                    "negative_ratio": Decimal("0"),
                    "current_positive_streak": 42,
                    "longest_positive_streak": 42,
                    "current_negative_streak": 0,
                    "longest_negative_streak": 0,
                    "average_positive_rate": Decimal("0.0001"),
                    "average_negative_rate": Decimal("0"),
                    "funding_interval_hours": Decimal("8"),
                    "estimated_events_per_day": Decimal("3"),
                    "estimated_daily_rate": Decimal("0.0003"),
                    "estimated_30d_rate": Decimal("0.009"),
                    "negative_events_last_24h": 0,
                    "negative_events_last_3d": 0,
                    "stability_score": Decimal("99"),
                    "trend": "STABLE",
                    "reversal_warning": False,
                    "data_quality": "GOOD",
                    "exchange_id": 2,
                    "futures_instrument_id": 21,
                    "exchange_code": "BYBIT",
                }
            ]
        if "FROM funding_events" in query:
            return [
                {
                    "symbol_id": 1,
                    "futures_symbol": "BTCUSDT",
                    "funding_time": datetime.now(UTC),
                    "funding_rate": Decimal("0.0001"),
                    "mark_price": Decimal("65000"),
                    "source": "BYBIT_API",
                    "exchange_id": 2,
                    "futures_instrument_id": 21,
                    "exchange_code": "BYBIT",
                }
            ]
        if "FROM symbols" in query:
            return [
                {
                    "id": 1,
                    "base_asset": "BTC",
                    "spot_symbol": "BTCUSDT",
                    "futures_symbol": "BTCUSDT",
                    "spot_status": "TRADING",
                    "futures_status": "TRADING",
                    "mapping_status": MappingStatus.MATCHED.value,
                    "mapping_reason": "ok",
                    "strategy_eligible": True,
                    "enabled": True,
                    "exchange": "BINANCE",
                    "last_checked_at": datetime.now(UTC),
                }
            ]
        return []

    def _filtered_candidate_rows(self, args: tuple[object, ...]) -> list[dict[str, object]]:
        rows = [{**row, "score_version": 2, "inputs_current": True}
                for row in self._candidate_rows()]
        status_filter = next((arg for arg in args if isinstance(arg, list)), None)
        if status_filter:
            rows = [row for row in rows if row["status"] in status_filter]
        search_filter = next(
            (
                str(arg).strip("%").upper()
                for arg in args
                if isinstance(arg, str) and arg.startswith("%") and arg.endswith("%")
            ),
            "",
        )
        if search_filter:
            rows = [row for row in rows if search_filter in str(row["base_asset"])]
        return rows

    def _candidate_rows(self) -> list[dict[str, object]]:
        if self.candidate_count > 2:
            return [
                {
                    "symbol_id": index,
                    "base_asset": f"ASSET{index:03d}",
                    "best_futures_instrument_id": 21,
                    "best_futures_exchange": "BYBIT",
                    "best_futures_symbol": f"ASSET{index:03d}USDT",
                    "status": "READY_FOR_ANALYSIS",
                    "rejection_reason": None,
                    "reliability": "HIGH",
                    "funding_score": Decimal("91.50") - Decimal(index) / Decimal("1000"),
                    "stability_component": Decimal("95"),
                    "positive_ratio_component": Decimal("100"),
                    "funding_strength_component": Decimal("80"),
                    "trend_component": Decimal("70"),
                    "current_funding_rate": Decimal("0.0001"),
                    "mean_funding_rate": Decimal("0.0001"),
                    "median_funding_rate": Decimal("0.0001"),
                    "positive_ratio": Decimal("1"),
                    "stability_score": Decimal("95"),
                    "trend": "STABLE",
                    "funding_event_count": 42,
                    "available_routes_count": 2,
                    "analysis_ready_routes_count": 1,
                    "evaluated_at": datetime.now(UTC),
                }
                for index in range(1, self.candidate_count + 1)
            ]
        return [
            {
                "symbol_id": 1,
                "base_asset": "BTC",
                "best_futures_instrument_id": 21,
                "best_futures_exchange": "BYBIT",
                "best_futures_symbol": "BTCUSDT",
                "status": "READY_FOR_ANALYSIS",
                "rejection_reason": None,
                "reliability": "HIGH",
                "funding_score": Decimal("91.50"),
                "stability_component": Decimal("95"),
                "positive_ratio_component": Decimal("100"),
                "funding_strength_component": Decimal("80"),
                "trend_component": Decimal("70"),
                "current_funding_rate": Decimal("0.0001"),
                "mean_funding_rate": Decimal("0.0001"),
                "median_funding_rate": Decimal("0.0001"),
                "positive_ratio": Decimal("1"),
                "stability_score": Decimal("95"),
                "trend": "STABLE",
                "funding_event_count": 42,
                "available_routes_count": 2,
                "analysis_ready_routes_count": 1,
                "evaluated_at": datetime.now(UTC),
            },
            {
                "symbol_id": 2,
                "base_asset": "ETH",
                "best_futures_instrument_id": None,
                "best_futures_exchange": None,
                "best_futures_symbol": None,
                "status": "REJECTED",
                "rejection_reason": "NO_AVAILABLE_ROUTE",
                "reliability": "LOW",
                "funding_score": Decimal("0"),
                "stability_component": Decimal("0"),
                "positive_ratio_component": Decimal("0"),
                "funding_strength_component": Decimal("0"),
                "trend_component": Decimal("0"),
                "current_funding_rate": None,
                "mean_funding_rate": None,
                "median_funding_rate": None,
                "positive_ratio": None,
                "stability_score": None,
                "trend": None,
                "funding_event_count": 0,
                "available_routes_count": 0,
                "analysis_ready_routes_count": 0,
                "evaluated_at": datetime.now(UTC),
            },
        ]

    async def execute(self, query: str, *args: object) -> str:
        return "OK"

    async def executemany(self, query: str, args):
        rows = tuple(args)
        if "INSERT INTO market_quotes" in query:
            for row in rows:
                self.market_quotes[int(row[0])] = {
                    "instrument_id": int(row[0]),
                    "bid_price": row[1],
                    "bid_quantity": row[2],
                    "ask_price": row[3],
                    "ask_quantity": row[4],
                    "exchange_timestamp": row[5],
                    "received_at": row[6],
                }
        if "INSERT INTO route_market_snapshots" in query:
            for row in rows:
                self.route_market_snapshots[int(row[0])] = {
                    "route_id": int(row[0]),
                    "spot_bid": row[1],
                    "spot_ask": row[2],
                    "futures_bid": row[3],
                    "futures_ask": row[4],
                    "spot_spread_rate": row[5],
                    "futures_spread_rate": row[6],
                    "entry_basis_rate": row[7],
                    "captured_at": row[8],
                    "data_quality": row[9],
                    "spot_quote_age_seconds": row[10],
                    "futures_quote_age_seconds": row[11],
                }
        return None


def _opportunity_row() -> dict[str, object]:
    return {
        "route_id": 1,
        "asset": "BTC",
        "spot_exchange": "BINANCE",
        "futures_exchange": "BYBIT",
        "funding_score": Decimal("91.5"),
        "funding_reliability": "HIGH",
        "current_funding": Decimal("0.0001"),
        "mean_14d": Decimal("0.0001"),
        "spot_vwap": Decimal("65000"),
        "futures_vwap": Decimal("65010"),
        "executable_basis": Decimal("0.000153846153846154"),
        "spot_slippage": Decimal("0"),
        "futures_slippage": Decimal("0"),
        "hedge_status": "FEASIBLE",
        "hedge_mismatch": Decimal("0"),
        "spot_capital_used": Decimal("2000"),
        "futures_margin_used": Decimal("1000"),
        "futures_notional": Decimal("2000"),
        "expected_funding": Decimal("4.2"),
        "total_fees": Decimal("3"),
        "expected_net_result": Decimal("1.2"),
        "return_on_used_capital": Decimal("0.0004"),
        "break_even_days": Decimal("5.5"),
        "opportunity_score": Decimal("72.25"),
        "opportunity_status": "GOOD",
        "reason_codes": [],
        "net_component": Decimal("2"),
        "funding_component": Decimal("91.5"),
        "execution_component": Decimal("99.2"),
        "liquidity_component": Decimal("100"),
        "hedge_component": Decimal("100"),
        "evaluated_at": datetime.now(UTC),
    }


def _opportunity_run_row() -> dict[str, object]:
    return {
        "id": 1,
        "status": "COMPLETED",
        "started_at": datetime.now(UTC),
        "completed_at": datetime.now(UTC),
        "candidate_limit": 30,
        "holding_days": Decimal("7"),
        "candidates_scanned": 10,
        "routes_considered": 4,
        "routes_prefiltered": 1,
        "routes_analyzed": 3,
        "opportunities_positive": 1,
        "opportunities_negative": 0,
        "unavailable": 1,
        "error_count": 0,
        "duration_seconds": Decimal("1.25"),
    }


class FakeBinance:
    async def check_spot(self) -> bool:
        return True

    async def check_futures(self) -> bool:
        return True

    async def load_exchange_metadata(self):
        from funding_terminal.domain.models import ExchangeMetadata

        return ExchangeMetadata(spot_symbols={}, futures_symbols={}, retrieved_at=datetime.now(UTC))


class FakeExchangeAdapter:
    def __init__(self, exchange) -> None:  # noqa: ANN001
        self.exchange = exchange

    async def health_check(self) -> bool:
        return True

    async def get_best_bid_ask(self, market_type):  # noqa: ANN001
        from funding_terminal.domain.enums import MarketType
        from funding_terminal.exchange.base.models import BestBidAsk

        if market_type == MarketType.SPOT:
            bid, ask = Decimal("64999.90"), Decimal("65000.00")
        else:
            bid, ask = Decimal("65010.00"), Decimal("65010.10")
        return {
            "BTCUSDT": BestBidAsk(
                exchange=self.exchange,
                market_type=market_type,
                instrument_id=None,
                symbol="BTCUSDT",
                bid_price=bid,
                bid_quantity=Decimal("1"),
                ask_price=ask,
                ask_quantity=Decimal("1"),
                timestamp=None,
                received_at=datetime.now(UTC),
            )
        }

    async def get_order_book(self, symbol, market_type, *, limit=100):  # noqa: ANN001
        from funding_terminal.domain.enums import MarketType
        from funding_terminal.exchange.base.models import OrderBookLevel, OrderBookSnapshot

        if market_type == MarketType.SPOT:
            bids = (OrderBookLevel(Decimal("64999"), Decimal("1")),)
            asks = (OrderBookLevel(Decimal("65000"), Decimal("1")),)
        else:
            bids = (OrderBookLevel(Decimal("65010"), Decimal("1")),)
            asks = (OrderBookLevel(Decimal("65011"), Decimal("1")),)
        return OrderBookSnapshot(
            exchange=self.exchange,
            market_type=market_type,
            instrument_id=None,
            symbol=symbol,
            bids=bids,
            asks=asks,
            exchange_timestamp=None,
            received_at=datetime.now(UTC),
        )


class FakeExchangeRegistry:
    def __init__(self) -> None:
        from funding_terminal.domain.enums import Exchange

        self.adapters = {
            Exchange.BINANCE: FakeExchangeAdapter(Exchange.BINANCE),
            Exchange.BYBIT: FakeExchangeAdapter(Exchange.BYBIT),
        }

    def get(self, exchange):  # noqa: ANN001
        return self.adapters[exchange]

    def select(self, exchanges=None):  # noqa: ANN001
        if not exchanges:
            return tuple(self.adapters.values())
        return tuple(self.adapters[exchange] for exchange in exchanges)


def _client(db: FakeDb | None = None) -> TestClient:
    app = FastAPI()
    app.mount(
        "/static",
        StaticFiles(
            directory=Path(__file__).resolve().parents[1] / "src/funding_terminal/web/static"
        ),
        name="static",
    )
    app.state.settings = Settings(database_url="postgresql://example")
    app.state.db = db or FakeDb()
    app.state.binance_client = FakeBinance()
    app.state.exchange_registry = FakeExchangeRegistry()
    app.include_router(router)
    return TestClient(app)


def test_dashboard_200() -> None:
    response = _client().get("/dashboard")
    assert response.status_code == 200
    assert "Funding Arbitrage Terminal" in response.text
    assert "Обзор" in response.text
    assert "Лучшие возможности" in response.text
    assert "Как пользоваться" in response.text
    assert "Импорт" not in response.text
    assert "Рћ" not in response.text


def test_symbols_200() -> None:
    response = _client().get("/symbols")
    assert response.status_code == 200
    assert "BTC" in response.text
    assert "Оценка фандинга" in response.text
    assert "Подходящие по фандингу" in response.text
    assert "Ручной импорт" not in response.text


def test_symbols_hide_rejected_by_default_and_can_show_them() -> None:
    default_response = _client().get("/symbols")
    rejected_response = _client().get("/symbols?show_rejected=1")

    assert "ETH" not in default_response.text
    assert "ETH" in rejected_response.text
    assert "Нет доступного маршрута" in rejected_response.text
    assert "Фактическое значение" in rejected_response.text


def test_symbols_pagination_uses_page_size_50() -> None:
    response = _client(FakeDb(candidate_count=333)).get(
        "/symbols?page=2&sort=score&direction=desc"
    )

    assert response.status_code == 200
    assert "Показано 51-100 из 333" in response.text
    assert "Страница 2 из 7" in response.text
    assert "sort=score" in response.text
    assert "direction=desc" in response.text


def test_funding_200() -> None:
    response = _client().get("/funding")
    assert response.status_code == 200
    assert "Фандинг" in response.text
    assert "Средний за 14 дней" in response.text
    assert "Оценка funding rate 30д" in response.text
    assert "История обещанного и фактического фандинга" in response.text
    assert "Показано 1-1 из 1" in response.text


def test_funding_detail_200() -> None:
    response = _client().get("/funding/BTC")
    assert response.status_code == 200
    assert "Текущий funding" in response.text
    assert "Доступность на биржах" not in response.text
    assert "Последние расчёты обещанного и фактического фандинга" in response.text
    assert "Реализованные платежи funding" in response.text


def test_routes_200() -> None:
    response = _client().get("/routes")
    assert response.status_code == 200
    assert "Оценка сделки" in response.text
    assert "Обновить возможности" in response.text
    assert "Хорошая" in response.text
    assert "Матрица доступности" not in response.text


def test_route_detail_200() -> None:
    response = _client().get("/routes/1")
    assert response.status_code == 200
    assert "Текущий рынок" in response.text
    assert "Симулятор исполнения" in response.text
    assert "Экономика сделки" in response.text
    assert "Состояние фандинга" in response.text
    assert "Оценка удержания" in response.text
    assert "Opportunity Score" in response.text
    assert "Плановая готовность" in response.text
    assert "Наблюдать" in response.text


def test_route_sizing_preview_works() -> None:
    response = _client().post(
        "/routes/1/size",
        data={
            "spot_budget": "2000",
            "leverage": "2",
            "execution_mode": "TAKER",
            "fee_deduction_asset": "BASE",
        },
    )
    assert response.status_code == 200
    assert "Статус sizing" in response.text
    assert "Требуемая futures margin" in response.text


def test_route_economics_preview_works() -> None:
    response = _client().post(
        "/routes/1/economics",
        data={
            "spot_budget": "2000",
            "leverage": "2",
            "execution_mode": "TAKER",
            "fee_deduction_asset": "BASE",
            "holding_days": "7",
            "custom_holding_days": "",
            "funding_scenario": "BASE",
            "basis_scenario": "UNCHANGED",
            "adverse_basis_change_percent": "0.5",
        },
    )
    assert response.status_code == 200
    assert "Расчет экономики" in response.text
    assert "Ожидаемый итог" in response.text
    assert "Доп. результат удержания" in response.text


def test_route_exit_preview_works() -> None:
    response = _client().post(
        "/routes/1/exit-preview",
        data={
            "spot_budget": "2000",
            "leverage": "2",
            "execution_mode": "TAKER",
            "fee_deduction_asset": "BASE",
        },
    )
    assert response.status_code == 200
    assert "Предварительный расчет выхода" in response.text
    assert "VWAP продажи Spot" in response.text
    assert "VWAP покупки Futures" in response.text


def test_refresh_market_works() -> None:
    client = _client()
    response = client.post("/routes/refresh-market", follow_redirects=False)
    assert response.status_code == 303
    refreshed = client.get("/routes")
    assert refreshed.status_code == 200
    assert "0.0154%" in refreshed.text


def test_settings_200() -> None:
    response = _client().get("/settings")
    assert response.status_code == 200
    assert "Общий капитал" in response.text
    assert "Binance — комиссии" in response.text
    assert "Bybit — комиссии" in response.text
    assert "Введите фактическую комиссию после всех скидок, %" in response.text
    assert "Расширенные настройки" in response.text
    assert "Скидка" not in response.text


def test_settings_saves_exchange_capital_and_final_fees() -> None:
    response = _client().post(
        "/settings",
        headers={"HX-Request": "true"},
        data={
            "binance_spot_capital": "1500",
            "binance_futures_capital": "500",
            "bybit_spot_capital": "1000",
            "bybit_futures_capital": "1000",
            "futures_leverage": "2",
            "default_execution_mode": "TAKER",
            "binance_spot_maker_fee": "0.08",
            "binance_spot_taker_fee": "0.10",
            "binance_futures_maker_fee": "0.02",
            "binance_futures_taker_fee": "0.05",
            "bybit_spot_maker_fee": "0.10",
            "bybit_spot_taker_fee": "0.10",
            "bybit_futures_maker_fee": "0.02",
            "bybit_futures_taker_fee": "0.055",
            "exit_negative_events_threshold": "3",
            "exit_min_positive_persistence": "50",
            "exit_short_window_events": "3",
            "watch_short_mean_threshold": "0.005",
            "funding_trend_tolerance": "0.005",
        },
    )
    assert response.status_code == 200
    assert "Настройки сохранены." in response.text
    assert "1500" in response.text
    assert "4000" in response.text
    assert "0.055" in response.text


def test_invalid_capital_shows_error() -> None:
    response = _client().post(
        "/settings",
        headers={"HX-Request": "true"},
        data={
            "binance_spot_capital": "-1",
            "binance_futures_capital": "500",
            "bybit_spot_capital": "1000",
            "bybit_futures_capital": "1000",
            "futures_leverage": "1",
            "default_execution_mode": "TAKER",
            "binance_spot_maker_fee": "0.1",
            "binance_spot_taker_fee": "0.1",
            "binance_futures_maker_fee": "0.02",
            "binance_futures_taker_fee": "0.05",
            "bybit_spot_maker_fee": "0.1",
            "bybit_spot_taker_fee": "0.1",
            "bybit_futures_maker_fee": "0.02",
            "bybit_futures_taker_fee": "0.055",
            "exit_negative_events_threshold": "3",
            "exit_min_positive_persistence": "50",
            "exit_short_window_events": "3",
            "watch_short_mean_threshold": "0.005",
            "funding_trend_tolerance": "0.005",
        },
    )
    assert response.status_code == 400
    assert "значение не может быть отрицательным" in response.text


def test_settings_saves_configured_fee_without_discount() -> None:
    response = _client().post(
        "/settings",
        headers={"HX-Request": "true"},
        data={
            "binance_spot_capital": "2000",
            "binance_futures_capital": "1000",
            "bybit_spot_capital": "0",
            "bybit_futures_capital": "1000",
            "futures_leverage": "1",
            "default_execution_mode": "TAKER",
            "binance_spot_maker_fee": "0.055",
            "binance_spot_taker_fee": "0.055",
            "binance_futures_maker_fee": "0.02",
            "binance_futures_taker_fee": "0.05",
            "bybit_spot_maker_fee": "0",
            "bybit_spot_taker_fee": "0",
            "bybit_futures_maker_fee": "0.02",
            "bybit_futures_taker_fee": "0.055",
            "exit_negative_events_threshold": "3",
            "exit_min_positive_persistence": "50",
            "exit_short_window_events": "3",
            "watch_short_mean_threshold": "0.005",
            "funding_trend_tolerance": "0.005",
        },
    )
    assert response.status_code == 200
    assert "Скидка" not in response.text
    assert "0.055" in response.text


def test_health_endpoint() -> None:
    response = _client().get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_live_is_local_identity_without_dependency_probes() -> None:
    response = _client().get("/live")
    assert response.status_code == 200
    assert response.json()["application"] == "funding-arbitrage-terminal"
    assert response.json()["project_root"] == str(Path(__file__).resolve().parents[1])


def test_readiness_reports_missing_collector() -> None:
    response = _client().get("/ready")
    assert response.status_code == 503
    assert response.json()["collector"] == "stopped_or_stale"


def test_import_route_removed_from_user_workflow() -> None:
    response = _client().get("/import")

    assert response.status_code == 404


def test_display_formatting_helpers() -> None:
    assert format_decimal_display(Decimal("6.166666666666666666")) == "6.167"
    assert format_days_display(Decimal("6.16")) == "6 дн."
    assert format_days_display(Decimal("6.50")) == "6 дн."
    assert format_days_display(Decimal("6.51")) == "7 дн."
    assert format_percent_display(Decimal("0.000131")) == "0.0131%"
    assert format_usdt_display(Decimal("1986.126600")) == "1 986.13 USDT"
    assert format_score(Decimal("86.650000")) == "86.65"


def _instrument_meta(instrument_id: int) -> dict[str, object]:
    if instrument_id == 10:
        return {
            "exchange_symbol": "BTCUSDT",
            "market_type": "SPOT",
            "exchange_code": "BINANCE",
        }
    if instrument_id == 11:
        return {
            "exchange_symbol": "BTCUSDT",
            "market_type": "SPOT",
            "exchange_code": "BYBIT",
        }
    if instrument_id == 20:
        return {
            "exchange_symbol": "BTCUSDT",
            "market_type": "PERPETUAL",
            "exchange_code": "BINANCE",
        }
    return {
        "exchange_symbol": "BTCUSDT",
        "market_type": "PERPETUAL",
        "exchange_code": "BYBIT",
    }


def _instrument_row(
    instrument_id: int,
    exchange_code: str,
    market_type: str,
) -> dict[str, object]:
    return {
        "id": instrument_id,
        "exchange_id": 1 if exchange_code == "BINANCE" else 2,
        "exchange_code": exchange_code,
        "market_type": market_type,
        "exchange_symbol": "BTCUSDT",
        "base_asset": "BTC",
        "quote_asset": "USDT",
        "status": "TRADING",
        "trading_allowed": True,
        "contract_type": "PERPETUAL" if market_type == "PERPETUAL" else None,
        "margin_asset": "USDT" if market_type == "PERPETUAL" else None,
        "price_tick_size": Decimal("0.01"),
        "quantity_step_size": Decimal("0.001"),
        "minimum_quantity": Decimal("0.001"),
        "minimum_notional": Decimal("5"),
    }
