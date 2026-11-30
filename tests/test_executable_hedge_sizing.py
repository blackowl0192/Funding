from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from test_hedge_sizing import _sizing_input
from test_hedge_sizing_service import (
    FakeCapitalRepo,
    FakeFeeRepo,
    FakeRouteRepo,
    _instrument,
)

from funding_terminal.config import Settings
from funding_terminal.domain.enums import Exchange, FeeDeductionAsset, HedgeSizingStatus, MarketType
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.domain.hedge_sizing import calculate_max_feasible_hedge
from funding_terminal.exchange.base.models import OrderBookLevel, OrderBookSnapshot
from funding_terminal.services.hedge_sizing_service import HedgeSizingService
from funding_terminal.services.market_service import OrderBookService

D = Decimal


class BookAdapter:
    def __init__(self, exchange, asks, bids):  # noqa: ANN001
        self.exchange, self.asks, self.bids = exchange, asks, bids

    async def get_order_book(self, symbol, market_type, *, limit=100):  # noqa: ANN001
        return OrderBookSnapshot(
            exchange=self.exchange,
            market_type=market_type,
            instrument_id=None,
            symbol=symbol,
            bids=tuple(OrderBookLevel(D(price), D(qty)) for price, qty in self.bids),
            asks=tuple(OrderBookLevel(D(price), D(qty)) for price, qty in self.asks),
            exchange_timestamp=None,
            received_at=datetime.now(UTC),
        )


async def _size(
    budget="1004",
    *,
    spot_step="0.0001",
    futures_step="10",
    fee="0",
    fee_asset=FeeDeductionAsset.BASE,
    margin="1000",
    spot_min="1",
    futures_min="0.0001",
    spot_asks=(("1", "10000"),),
    futures_bids=(("1", "10000"),),
    tolerance="0.001",
):
    class Instruments:
        async def get_by_ids(self, _ids):  # noqa: ANN001
            return (
                replace(
                    _instrument(10, Exchange.BINANCE, MarketType.SPOT),
                    quantity_step_size=D(spot_step) if spot_step is not None else None,
                    minimum_notional=D(spot_min),
                ),
                replace(
                    _instrument(20, Exchange.BYBIT, MarketType.PERPETUAL),
                    quantity_step_size=D(futures_step) if futures_step is not None else None,
                    minimum_quantity=D(futures_min),
                ),
            )

    class Capital(FakeCapitalRepo):
        async def list_allocations(self):
            rows = await super().list_allocations()
            return rows[0], replace(rows[1], futures_margin_budget_limit=D(margin))

    class Fees(FakeFeeRepo):
        async def list_schedules(self):
            return tuple(
                replace(row, maker_base_fee=D(fee), taker_base_fee=D(fee))
                for row in await super().list_schedules()
            )

    class Registry:
        def get(self, exchange):  # noqa: ANN001
            return BookAdapter(exchange, spot_asks, futures_bids)

    routes = FakeRouteRepo()
    registry = Registry()
    books = OrderBookService(registry, routes)  # type: ignore[arg-type]
    computation = await HedgeSizingService(
        registry,
        routes,
        Instruments(),
        Capital(),
        Fees(),  # type: ignore[arg-type]
        Settings(database_url="", max_hedge_mismatch_rate=D(tolerance)),
        order_books=books,
    ).size_route(1, spot_budget=D(budget), leverage=2, fee_deduction_asset=fee_asset)
    if computation.result.status == HedgeSizingStatus.FEASIBLE:
        result, analysis = computation.result, computation.analysis
        assert result.fully_fillable
        assert result.delta_mismatch_rate <= D(tolerance)
        assert result.spot_quote_used <= D(budget)
        assert result.futures_margin_required <= D(margin)
        assert analysis.spot_estimate.fully_fillable and analysis.futures_estimate.fully_fillable
        assert result.gross_spot_base_quantity == analysis.spot_estimate.requested_base_quantity
        assert result.futures_quantity == analysis.futures_estimate.requested_base_quantity
        assert result.spot_notional == analysis.spot_estimate.quote_used
        assert result.futures_notional == analysis.futures_estimate.quote_used
    assert books.request_counts == {Exchange.BINANCE: 1, Exchange.BYBIT: 1}
    return computation


def test_mismatch_is_still_critical_until_a_smaller_pair_is_repriced() -> None:
    result = calculate_max_feasible_hedge(
        _sizing_input(
            spot_budget=D("1004"),
            spot_quote_used=D("1004"),
            spot_base=D("1004"),
            futures_base=D("1004"),
            futures_step=D("10"),
        )
    )
    assert result.status == HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH
    assert result.suggested_spot_base_quantity == 1000


@pytest.mark.parametrize("budget", ["1004", "1006"])
async def test_coarse_futures_lot_reduces_spot_instead_of_raising_tolerance(budget: str) -> None:
    result = (await _size(budget)).result
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.net_spot_base_quantity == result.futures_quantity == 1000
    assert result.delta_mismatch_rate == 0
    assert "reduced" in " ".join(result.warnings)


@pytest.mark.parametrize("fee_asset", [FeeDeductionAsset.BASE, FeeDeductionAsset.QUOTE])
async def test_reduction_preserves_fee_units_and_budget(fee_asset: FeeDeductionAsset) -> None:
    result = (await _size(fee="0.001", fee_asset=fee_asset)).result
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.futures_quantity == 1000
    if fee_asset == FeeDeductionAsset.BASE:
        assert result.net_spot_base_quantity == result.gross_spot_base_quantity * D("0.999")
        assert result.spot_quote_used == result.spot_notional
    else:
        assert result.spot_fee == 1
        assert result.spot_quote_used == 1001


@pytest.mark.parametrize("limits", [{"spot_min": "1001"}, {"futures_min": "1005"}])
async def test_minimum_filters_prevent_fictitious_feasible_pair(limits: dict) -> None:
    result = (await _size(**limits)).result
    assert result.status == HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH
    assert result.suggested_spot_base_quantity is None


async def test_different_spot_and_futures_grids_produce_smaller_common_quantity() -> None:
    result = (await _size("10.9", spot_step="3", futures_step="2")).result
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.gross_spot_base_quantity == result.futures_quantity == 6


async def test_margin_cap_remains_on_futures_venue_after_lot_reduction() -> None:
    result = (await _size(margin="499")).result
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.futures_quantity == 990
    assert result.futures_margin_required == 495


async def test_final_vwap_uses_final_size_on_multilevel_books() -> None:
    computation = await _size(
        "1604",
        spot_step="1",
        futures_step="100",
        spot_asks=(("1", "500"), ("2", "1000")),
        futures_bids=(("1.1", "500"), ("0.9", "1000")),
    )
    result, analysis = computation.result, computation.analysis
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.gross_spot_base_quantity == result.futures_quantity == 1000
    assert result.spot_notional == 1500 and result.futures_notional == 1000
    assert analysis.spot_estimate.vwap_price == D("1.5")
    assert analysis.futures_estimate.vwap_price == 1
    assert analysis.executable_vwap_basis_rate == D("1") / D("1.5") - 1


async def test_rounded_up_futures_quantity_is_priced_at_its_actual_depth() -> None:
    computation = await _size(
        "1000.6",
        futures_step="1",
        futures_bids=(("1", "1000.7"), ("0.5", "1000")),
    )
    assert computation.result.status == HedgeSizingStatus.FEASIBLE
    assert computation.result.futures_quantity == 1001
    assert computation.result.futures_notional == D("1000.85")


async def test_rounded_up_futures_quantity_cannot_overstate_depth() -> None:
    result = (await _size("1000.6", futures_step="1", futures_bids=(("1", "1000.7"),))).result
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.futures_quantity == result.net_spot_base_quantity == 1000


async def test_actual_repriced_margin_is_rechecked() -> None:
    result = (
        await _size(
            "1000.4",
            futures_step="1",
            margin="499.7",
            futures_bids=(("1", "999.5"), ("0.1", "1000")),
        )
    ).result
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.futures_quantity == 999
    assert result.futures_margin_required == D("499.5")


@pytest.mark.parametrize("thin_side", ["spot", "futures"])
async def test_partial_budget_can_only_become_feasible_at_a_fully_executable_size(
    thin_side: str,
) -> None:
    args = (
        {"spot_asks": (("1", "500"),)}
        if thin_side == "spot"
        else {
            "futures_bids": (("1", "500"),),
        }
    )
    result = (await _size(**args)).result
    assert result.status == HedgeSizingStatus.FEASIBLE
    assert result.futures_quantity == result.net_spot_base_quantity == 500


async def test_empty_futures_book_remains_unavailable() -> None:
    result = (await _size(futures_bids=())).result
    assert result.status == HedgeSizingStatus.INVALID_MARKET_DATA


async def test_strict_unachievable_mismatch_stops_after_bounded_attempts() -> None:
    result = (await _size(fee="0.001", spot_step="0.001", tolerance="0")).result
    assert result.status != HedgeSizingStatus.FEASIBLE


@pytest.mark.parametrize("step", [None, "0", "-1", "NaN", "Infinity"])
@pytest.mark.parametrize("market", ["spot_step", "futures_step"])
async def test_unknown_or_invalid_step_cannot_be_reported_as_executable(step, market) -> None:
    with pytest.raises(FundingTerminalError, match="quantity step"):
        await _size(**{market: step})


@pytest.mark.parametrize("minimum", ["-1", "NaN", "Infinity"])
async def test_invalid_minimum_filter_cannot_be_reported_as_executable(minimum: str) -> None:
    with pytest.raises(FundingTerminalError, match="minimum filter"):
        await _size(spot_min=minimum)


async def test_nonconvergent_quantity_pricing_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from funding_terminal.services import hedge_sizing_service as module

    original = module.calculate_max_feasible_hedge
    calls = 0

    def oscillating(sizing_input):
        nonlocal calls
        calls += 1
        result = original(sizing_input)
        quantity = (
            D("1000")
            if sizing_input.futures_execution.requested_base_quantity == 1001
            else D("1001")
        )
        return replace(result, futures_quantity=quantity, status=HedgeSizingStatus.FEASIBLE)

    monkeypatch.setattr(module, "calculate_max_feasible_hedge", oscillating)
    result = (await _size("1000", futures_step="1")).result
    assert calls == module.MAX_SOLVER_ATTEMPTS
    assert result.status == HedgeSizingStatus.INVALID_MARKET_DATA
    assert not result.fully_fillable
    assert any("did not converge" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    "message",
    [
        "Spot size reduced to match Futures lot size.",
        "Rounded Futures quantity exceeds executable order book depth.",
        "Actual executable Futures notional exceeds margin capacity.",
        "Exact quantity pricing did not converge safely.",
        "Instrument quantity step is unavailable or invalid.",
        "Instrument minimum filter is invalid.",
    ],
)
def test_sizing_diagnostics_have_russian_text(message: str) -> None:
    from funding_terminal.web.routes import _text_ru

    assert _text_ru(message) != message
