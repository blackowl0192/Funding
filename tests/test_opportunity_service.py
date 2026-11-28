from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from funding_terminal.config import Settings
from funding_terminal.domain.enums import (
    CandidateReliability,
    CandidateStatus,
    Exchange,
    ExecutionBroker,
    HedgeSizingStatus,
    MarketType,
    OpportunityReasonCode,
    OpportunityStatus,
    RouteStatus,
)
from funding_terminal.domain.funding_candidates import (
    FundingCandidate,
    FundingCandidateVenueEvaluation,
)
from funding_terminal.domain.routes import (
    ExchangeCapitalAllocation,
    ExchangeInstrumentRecord,
    FeeSchedule,
    StrategyRoute,
)
from funding_terminal.services.opportunity_service import (
    _prefilter_reason,
    _RouteContext,
    _score,
    _sizing_unavailable_result,
)


def test_high_funding_but_negative_economics_is_capped_negative() -> None:
    score, _components, status, reasons = _score(
        net_return=Decimal("-0.001"),
        funding_score=Decimal("95"),
        executable_basis=Decimal("0"),
        spot_slippage=Decimal("0"),
        futures_slippage=Decimal("0"),
        hedge_mismatch=Decimal("0"),
        break_even_days=Decimal("30"),
        net_result=Decimal("-5"),
        settings=Settings(database_url="postgresql://example"),
    )

    assert status == OpportunityStatus.NEGATIVE
    assert score <= Decimal("35")
    assert OpportunityReasonCode.NEGATIVE_ECONOMICS in reasons


def test_lower_funding_but_better_route_can_rank_higher() -> None:
    negative_score, *_ = _score(
        net_return=Decimal("-0.001"),
        funding_score=Decimal("95"),
        executable_basis=Decimal("0"),
        spot_slippage=Decimal("0"),
        futures_slippage=Decimal("0"),
        hedge_mismatch=Decimal("0"),
        break_even_days=Decimal("30"),
        net_result=Decimal("-5"),
        settings=Settings(database_url="postgresql://example"),
    )
    positive_score, _components, status, _reasons = _score(
        net_return=Decimal("0.01"),
        funding_score=Decimal("75"),
        executable_basis=Decimal("0.0001"),
        spot_slippage=Decimal("0"),
        futures_slippage=Decimal("0"),
        hedge_mismatch=Decimal("0"),
        break_even_days=Decimal("2"),
        net_result=Decimal("25"),
        settings=Settings(database_url="postgresql://example"),
    )

    assert positive_score > negative_score
    assert positive_score != Decimal("75")
    assert status in {OpportunityStatus.GOOD, OpportunityStatus.STRONG}


def test_slippage_lowers_score_without_changing_net_input() -> None:
    settings = Settings(database_url="postgresql://example")
    clean_score, *_ = _score(
        net_return=Decimal("0.01"),
        funding_score=Decimal("80"),
        executable_basis=Decimal("0"),
        spot_slippage=Decimal("0"),
        futures_slippage=Decimal("0"),
        hedge_mismatch=Decimal("0"),
        break_even_days=Decimal("2"),
        net_result=Decimal("20"),
        settings=settings,
    )
    high_slippage_score, *_ = _score(
        net_return=Decimal("0.01"),
        funding_score=Decimal("80"),
        executable_basis=Decimal("0"),
        spot_slippage=Decimal("0.003"),
        futures_slippage=Decimal("0.003"),
        hedge_mismatch=Decimal("0"),
        break_even_days=Decimal("2"),
        net_result=Decimal("20"),
        settings=settings,
    )

    assert high_slippage_score < clean_score


def test_score_uses_requested_holding_period_not_default_seven_days() -> None:
    arguments = {
        "net_return": Decimal("0.01"), "funding_score": Decimal("80"),
        "executable_basis": Decimal("0"), "spot_slippage": Decimal("0"),
        "futures_slippage": Decimal("0"), "hedge_mismatch": Decimal("0"),
        "break_even_days": Decimal("5"), "net_result": Decimal("20"),
        "settings": Settings(database_url=""),
    }
    short_score, *_ = _score(**arguments, holding_days=Decimal("3"))
    long_score, *_ = _score(**arguments, holding_days=Decimal("14"))
    assert short_score < long_score


def test_critical_sizing_status_maps_to_unavailable_opportunity() -> None:
    result = _sizing_unavailable_result(
        _context(),
        HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH,
        SimpleNamespace(
            result=SimpleNamespace(
                status=HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH,
                delta_mismatch_rate=Decimal("0.02"),
            ),
            analysis=SimpleNamespace(
                spot_estimate=SimpleNamespace(
                    vwap_price=Decimal("100"),
                    slippage_rate=Decimal("0"),
                ),
                futures_estimate=SimpleNamespace(
                    vwap_price=Decimal("101"),
                    slippage_rate=Decimal("0"),
                ),
                executable_vwap_basis_rate=Decimal("0.01"),
            ),
        ),  # type: ignore[arg-type]
    )

    assert result.opportunity_status == OpportunityStatus.UNAVAILABLE
    assert result.hedge_status == HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH.value
    assert result.reason_codes == (OpportunityReasonCode.SIZING_UNAVAILABLE,)


def test_cross_exchange_prefilter_checks_only_used_legs() -> None:
    context = _context()

    assert (
        _prefilter_reason(
            context,
            schedules=(
                _fee(Exchange.BINANCE, MarketType.SPOT),
                _fee(Exchange.BYBIT, MarketType.PERPETUAL),
            ),
            allocations=(
                _allocation(Exchange.BINANCE, spot="2000", futures="0"),
                _allocation(Exchange.BYBIT, spot="0", futures="1000"),
            ),
            instruments={
                10: _instrument(10, Exchange.BINANCE, MarketType.SPOT),
                21: _instrument(21, Exchange.BYBIT, MarketType.PERPETUAL),
            },
        )
        is None
    )


def test_missing_used_fee_is_prefiltered_before_orderbook() -> None:
    reason = _prefilter_reason(
        _context(),
        schedules=(_fee(Exchange.BINANCE, MarketType.SPOT),),
        allocations=(
            _allocation(Exchange.BINANCE, spot="2000", futures="0"),
            _allocation(Exchange.BYBIT, spot="0", futures="1000"),
        ),
        instruments={
            10: _instrument(10, Exchange.BINANCE, MarketType.SPOT),
            21: _instrument(21, Exchange.BYBIT, MarketType.PERPETUAL),
        },
    )

    assert reason == OpportunityReasonCode.FEE_NOT_CONFIGURED


def test_zero_used_capital_is_prefiltered_before_orderbook() -> None:
    reason = _prefilter_reason(
        _context(),
        schedules=(
            _fee(Exchange.BINANCE, MarketType.SPOT),
            _fee(Exchange.BYBIT, MarketType.PERPETUAL),
        ),
        allocations=(
            _allocation(Exchange.BINANCE, spot="0", futures="1000"),
            _allocation(Exchange.BYBIT, spot="0", futures="1000"),
        ),
        instruments={
            10: _instrument(10, Exchange.BINANCE, MarketType.SPOT),
            21: _instrument(21, Exchange.BYBIT, MarketType.PERPETUAL),
        },
    )

    assert reason == OpportunityReasonCode.SPOT_CAPITAL_NOT_CONFIGURED


def test_stale_funding_quality_is_prefiltered_before_orderbook() -> None:
    context = _context(data_quality="STALE")

    assert (
        _prefilter_reason(
            context,
            schedules=(
                _fee(Exchange.BINANCE, MarketType.SPOT),
                _fee(Exchange.BYBIT, MarketType.PERPETUAL),
            ),
            allocations=(
                _allocation(Exchange.BINANCE, spot="2000", futures="0"),
                _allocation(Exchange.BYBIT, spot="0", futures="1000"),
            ),
            instruments={
                10: _instrument(10, Exchange.BINANCE, MarketType.SPOT),
                21: _instrument(21, Exchange.BYBIT, MarketType.PERPETUAL),
            },
        )
        == OpportunityReasonCode.DATA_UNAVAILABLE
    )


def _context(*, data_quality: str | None = "GOOD") -> _RouteContext:
    return _RouteContext(
        route=StrategyRoute(
            id=1,
            symbol_id=1,
            base_asset="ADA",
            quote_asset="USDT",
            spot_exchange=Exchange.BINANCE,
            spot_symbol="ADAUSDT",
            spot_instrument_id=10,
            futures_exchange=Exchange.BYBIT,
            futures_symbol="ADAUSDT",
            futures_instrument_id=21,
            execution_broker=ExecutionBroker.TIGER,
            route_status=RouteStatus.ACTIVE,
            route_eligible=True,
        ),
        candidate=FundingCandidate(
            symbol_id=1,
            base_asset="ADA",
            status=CandidateStatus.FUNDING_ELIGIBLE,
            reliability=CandidateReliability.HIGH,
            funding_score=Decimal("80"),
            stability_component=Decimal("80"),
            positive_ratio_component=Decimal("80"),
            funding_strength_component=Decimal("80"),
            trend_component=Decimal("80"),
            best_futures_instrument_id=21,
            best_futures_exchange=Exchange.BYBIT,
            best_futures_symbol="ADAUSDT",
            current_funding_rate=Decimal("0.0001"),
            mean_funding_rate=Decimal("0.0001"),
            median_funding_rate=Decimal("0.0001"),
            positive_ratio=Decimal("1"),
            stability_score=Decimal("90"),
            trend=None,
            funding_event_count=42,
            available_routes_count=1,
            analysis_ready_routes_count=1,
            rejection_reason=None,
            evaluated_at=datetime.now(UTC),
        ),
        venue=FundingCandidateVenueEvaluation(
            symbol_id=1,
            base_asset="ADA",
            futures_instrument_id=21,
            futures_symbol="ADAUSDT",
            futures_exchange=Exchange.BYBIT,
            status=CandidateStatus.FUNDING_ELIGIBLE,
            reliability=CandidateReliability.HIGH,
            funding_score=Decimal("80"),
            stability_component=Decimal("80"),
            positive_ratio_component=Decimal("80"),
            funding_strength_component=Decimal("80"),
            trend_component=Decimal("80"),
            current_funding_rate=Decimal("0.0001"),
            mean_funding_rate=Decimal("0.0001"),
            median_funding_rate=Decimal("0.0001"),
            positive_ratio=Decimal("1"),
            stability_score=Decimal("90"),
            trend=None,
            data_quality=data_quality,
            funding_event_count=42,
            rejection_reason=None,
            evaluated_at=datetime.now(UTC),
        ),
    )


def _fee(exchange: Exchange, market_type: MarketType) -> FeeSchedule:
    return FeeSchedule(
        execution_broker=ExecutionBroker.TIGER,
        exchange=exchange,
        market_type=market_type,
        maker_base_fee=Decimal("0.0002"),
        taker_base_fee=Decimal("0.0005"),
        discount_rate=Decimal("0"),
        rebate_rate=None,
        fee_review_required=False,
    )


def _allocation(exchange: Exchange, *, spot: str, futures: str) -> ExchangeCapitalAllocation:
    return ExchangeCapitalAllocation(
        exchange=exchange,
        available_capital_usdt=Decimal(spot) + Decimal(futures),
        spot_budget_limit=Decimal(spot),
        futures_margin_budget_limit=Decimal(futures),
        reserve_usdt=Decimal("0"),
        futures_leverage=2,
        enabled=True,
    )


def _instrument(
    identifier: int,
    exchange: Exchange,
    market_type: MarketType,
) -> ExchangeInstrumentRecord:
    return ExchangeInstrumentRecord(
        id=identifier,
        exchange=exchange,
        exchange_id=1 if exchange == Exchange.BINANCE else 2,
        market_type=market_type,
        exchange_symbol="ADAUSDT",
        base_asset="ADA",
        quote_asset="USDT",
        status="TRADING",
        trading_allowed=True,
        contract_type="PERPETUAL" if market_type == MarketType.PERPETUAL else None,
        margin_asset="USDT" if market_type == MarketType.PERPETUAL else None,
        quantity_step_size=Decimal("0.0001"),
        minimum_quantity=Decimal("0.0001"),
        minimum_notional=Decimal("1"),
    )
