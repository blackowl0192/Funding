from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from funding_terminal.domain.enums import (
    Exchange,
    ExecutionMode,
    FeeDeductionAsset,
    HedgeSizingStatus,
)
from funding_terminal.domain.market import ExecutionEstimate

ZERO = Decimal("0")
ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class CapitalInput:
    exchange: Exchange
    available_capital_usdt: Decimal
    spot_budget_limit: Decimal
    futures_margin_budget_limit: Decimal
    reserve_usdt: Decimal


@dataclass(frozen=True, slots=True)
class InstrumentFilterInput:
    quantity_step_size: Decimal | None
    minimum_quantity: Decimal | None
    minimum_notional: Decimal | None


@dataclass(frozen=True, slots=True)
class HedgeSizingInput:
    route_id: int
    spot_exchange: Exchange
    futures_exchange: Exchange
    spot_budget_requested: Decimal
    spot_budget_available: Decimal
    spot_execution: ExecutionEstimate
    futures_execution: ExecutionEstimate
    spot_capital: CapitalInput
    futures_capital: CapitalInput
    spot_filter: InstrumentFilterInput
    futures_filter: InstrumentFilterInput
    spot_fee_rate: Decimal
    fee_deduction_asset: FeeDeductionAsset
    leverage: int
    max_hedge_mismatch_rate: Decimal
    execution_mode: ExecutionMode


@dataclass(frozen=True, slots=True)
class HedgeSizingResult:
    route_id: int
    spot_exchange: Exchange
    futures_exchange: Exchange
    spot_budget_requested: Decimal
    spot_budget_available: Decimal
    spot_quote_used: Decimal
    spot_fee: Decimal
    spot_fee_asset: FeeDeductionAsset
    gross_spot_base_quantity: Decimal
    net_spot_base_quantity: Decimal
    futures_quantity: Decimal
    spot_notional: Decimal
    futures_notional: Decimal
    futures_margin_required: Decimal
    futures_margin_available: Decimal
    futures_margin_remaining: Decimal
    leverage: int
    hedge_ratio: Decimal | None
    delta_base: Decimal
    delta_notional: Decimal
    delta_mismatch_rate: Decimal | None
    capital_used_spot: Decimal
    capital_used_futures: Decimal
    total_capital_used: Decimal
    spot_free_capital: Decimal
    futures_free_capital: Decimal
    fully_fillable: bool
    status: HedgeSizingStatus
    warnings: tuple[str, ...]
    suggested_spot_trade_quote_budget: Decimal | None = None


def calculate_max_feasible_hedge(sizing_input: HedgeSizingInput) -> HedgeSizingResult:
    warnings: list[str] = []
    status = HedgeSizingStatus.FEASIBLE
    spot_price = sizing_input.spot_execution.vwap_price
    futures_price = sizing_input.futures_execution.vwap_price
    if (
        spot_price is None
        or futures_price is None
        or spot_price <= ZERO
        or futures_price <= ZERO
        or sizing_input.spot_execution.quote_used <= ZERO
        or sizing_input.spot_execution.filled_base_quantity <= ZERO
    ):
        return _empty_result(sizing_input, HedgeSizingStatus.INVALID_MARKET_DATA)

    if not sizing_input.spot_execution.fully_fillable:
        status = HedgeSizingStatus.LIMITED_BY_SPOT_LIQUIDITY
        warnings.append("Spot order book depth is lower than requested trade quote.")

    gross_base = floor_to_step(
        sizing_input.spot_execution.filled_base_quantity,
        sizing_input.spot_filter.quantity_step_size,
    )
    spot_notional = gross_base * spot_price
    if not _passes_filter(gross_base, spot_notional, sizing_input.spot_filter):
        return _empty_result(
            sizing_input,
            HedgeSizingStatus.BELOW_MIN_NOTIONAL,
            warnings=("Spot quantity or notional is below instrument minimum.",),
        )

    if sizing_input.fee_deduction_asset == FeeDeductionAsset.BASE:
        spot_fee = gross_base * sizing_input.spot_fee_rate
        net_base = gross_base - spot_fee
        capital_used_spot = spot_notional
    else:
        spot_fee = spot_notional * sizing_input.spot_fee_rate
        net_base = gross_base
        capital_used_spot = spot_notional + spot_fee

    if capital_used_spot > sizing_input.spot_budget_available:
        suggested = _quote_fee_trade_budget(
            sizing_input.spot_budget_available,
            sizing_input.spot_fee_rate,
            sizing_input.fee_deduction_asset,
        )
        return _empty_result(
            sizing_input,
            HedgeSizingStatus.LIMITED_BY_SPOT_CAPITAL,
            warnings=("Spot quote plus fee exceeds available spot budget.",),
            suggested_spot_trade_quote_budget=suggested,
        )

    futures_margin_available = _futures_margin_available(sizing_input, capital_used_spot)
    if futures_margin_available <= ZERO:
        return _empty_result(
            sizing_input,
            HedgeSizingStatus.LIMITED_BY_FUTURES_MARGIN,
            warnings=("No futures margin remains after venue reserve and spot allocation.",),
        )

    if (
        not sizing_input.futures_execution.fully_fillable
        and sizing_input.futures_execution.filled_base_quantity < net_base
    ):
        ratio = (
            sizing_input.futures_execution.filled_base_quantity / net_base
            if net_base > ZERO
            else Decimal("0.5")
        )
        return _empty_result(
            sizing_input,
            HedgeSizingStatus.LIMITED_BY_FUTURES_LIQUIDITY,
            spot_quote_used=capital_used_spot,
            gross_spot_base_quantity=gross_base,
            net_spot_base_quantity=net_base,
            warnings=("Futures order book depth is lower than target hedge quantity.",),
            suggested_spot_trade_quote_budget=_reduced_budget(
                sizing_input.spot_execution.quote_used,
                ratio,
            ),
        )

    futures_quantity = _best_futures_quantity(
        target_base=net_base,
        price=futures_price,
        available_margin=futures_margin_available,
        leverage=sizing_input.leverage,
        filters=sizing_input.futures_filter,
    )
    if futures_quantity is None:
        target_margin = (net_base * futures_price) / Decimal(sizing_input.leverage)
        ratio = (
            futures_margin_available / target_margin
            if target_margin > ZERO
            else Decimal("0.5")
        )
        return _empty_result(
            sizing_input,
            HedgeSizingStatus.LIMITED_BY_FUTURES_MARGIN,
            spot_quote_used=capital_used_spot,
            gross_spot_base_quantity=gross_base,
            net_spot_base_quantity=net_base,
            warnings=("Futures margin capacity is below the matching hedge requirement.",),
            suggested_spot_trade_quote_budget=_reduced_budget(
                sizing_input.spot_execution.quote_used,
                ratio,
            ),
        )

    futures_notional = futures_quantity * futures_price
    futures_margin_required = futures_notional / Decimal(sizing_input.leverage)
    futures_margin_remaining = futures_margin_available - futures_margin_required
    delta_base = net_base - futures_quantity
    delta_notional = delta_base * spot_price
    hedge_ratio = futures_quantity / net_base if net_base > ZERO else None
    mismatch_rate = abs(delta_base) / net_base if net_base > ZERO else None
    if mismatch_rate is not None and mismatch_rate > sizing_input.max_hedge_mismatch_rate:
        status = HedgeSizingStatus.HEDGE_MISMATCH_TOO_HIGH
        warnings.append("Hedge mismatch is above configured tolerance.")

    same_exchange = sizing_input.spot_exchange == sizing_input.futures_exchange
    total_capital_used = (
        capital_used_spot + futures_margin_required
        if same_exchange
        else capital_used_spot + futures_margin_required
    )
    spot_free_capital = _free_spot_capital(sizing_input, capital_used_spot)
    futures_free_capital = _free_futures_capital(
        sizing_input,
        capital_used_spot,
        futures_margin_required,
    )
    fully_fillable = (
        sizing_input.spot_execution.fully_fillable
        and sizing_input.futures_execution.fully_fillable
        and status
        not in {
            HedgeSizingStatus.LIMITED_BY_SPOT_LIQUIDITY,
            HedgeSizingStatus.LIMITED_BY_FUTURES_LIQUIDITY,
        }
    )
    return HedgeSizingResult(
        route_id=sizing_input.route_id,
        spot_exchange=sizing_input.spot_exchange,
        futures_exchange=sizing_input.futures_exchange,
        spot_budget_requested=sizing_input.spot_budget_requested,
        spot_budget_available=sizing_input.spot_budget_available,
        spot_quote_used=capital_used_spot,
        spot_fee=spot_fee,
        spot_fee_asset=sizing_input.fee_deduction_asset,
        gross_spot_base_quantity=gross_base,
        net_spot_base_quantity=net_base,
        futures_quantity=futures_quantity,
        spot_notional=spot_notional,
        futures_notional=futures_notional,
        futures_margin_required=futures_margin_required,
        futures_margin_available=futures_margin_available,
        futures_margin_remaining=futures_margin_remaining,
        leverage=sizing_input.leverage,
        hedge_ratio=hedge_ratio,
        delta_base=delta_base,
        delta_notional=delta_notional,
        delta_mismatch_rate=mismatch_rate,
        capital_used_spot=capital_used_spot,
        capital_used_futures=futures_margin_required,
        total_capital_used=total_capital_used,
        spot_free_capital=spot_free_capital,
        futures_free_capital=futures_free_capital,
        fully_fillable=fully_fillable,
        status=status,
        warnings=tuple(warnings),
    )


def spot_trade_quote_budget_for_cap(
    spot_budget_available: Decimal,
    spot_fee_rate: Decimal,
    fee_deduction_asset: FeeDeductionAsset,
) -> Decimal:
    return _quote_fee_trade_budget(spot_budget_available, spot_fee_rate, fee_deduction_asset)


def floor_to_step(value: Decimal, step: Decimal | None) -> Decimal:
    if step is None or step <= ZERO:
        return value
    return (value // step) * step


def ceil_to_step(value: Decimal, step: Decimal | None) -> Decimal:
    if step is None or step <= ZERO:
        return value
    floored = floor_to_step(value, step)
    if floored == value:
        return value
    return floored + step


def _best_futures_quantity(
    *,
    target_base: Decimal,
    price: Decimal,
    available_margin: Decimal,
    leverage: int,
    filters: InstrumentFilterInput,
) -> Decimal | None:
    candidates = {
        floor_to_step(target_base, filters.quantity_step_size),
        ceil_to_step(target_base, filters.quantity_step_size),
    }
    valid: list[Decimal] = []
    for quantity in candidates:
        notional = quantity * price
        required_margin = notional / Decimal(leverage)
        if (
            quantity > ZERO
            and _passes_filter(quantity, notional, filters)
            and required_margin <= available_margin
        ):
            valid.append(quantity)
    if not valid:
        return None
    return min(valid, key=lambda candidate: abs(target_base - candidate))


def _passes_filter(
    quantity: Decimal,
    notional: Decimal,
    filters: InstrumentFilterInput,
) -> bool:
    if quantity <= ZERO or notional <= ZERO:
        return False
    if filters.minimum_quantity is not None and quantity < filters.minimum_quantity:
        return False
    return not (
        filters.minimum_notional is not None and notional < filters.minimum_notional
    )


def _quote_fee_trade_budget(
    spot_budget_available: Decimal,
    spot_fee_rate: Decimal,
    fee_deduction_asset: FeeDeductionAsset,
) -> Decimal:
    if fee_deduction_asset == FeeDeductionAsset.QUOTE:
        return spot_budget_available / (ONE + spot_fee_rate)
    return spot_budget_available


def _futures_margin_available(
    sizing_input: HedgeSizingInput,
    capital_used_spot: Decimal,
) -> Decimal:
    if sizing_input.spot_exchange == sizing_input.futures_exchange:
        remaining_after_spot_and_reserve = (
            sizing_input.spot_capital.available_capital_usdt
            - sizing_input.spot_capital.reserve_usdt
            - capital_used_spot
        )
        return min(
            sizing_input.futures_capital.futures_margin_budget_limit,
            max(remaining_after_spot_and_reserve, ZERO),
        )
    return min(
        sizing_input.futures_capital.futures_margin_budget_limit,
        max(
            sizing_input.futures_capital.available_capital_usdt
            - sizing_input.futures_capital.reserve_usdt,
            ZERO,
        ),
    )


def _free_spot_capital(
    sizing_input: HedgeSizingInput,
    capital_used_spot: Decimal,
) -> Decimal:
    if sizing_input.spot_exchange == sizing_input.futures_exchange:
        return max(
            sizing_input.spot_capital.available_capital_usdt
            - sizing_input.spot_capital.reserve_usdt
            - capital_used_spot,
            ZERO,
        )
    return max(sizing_input.spot_capital.available_capital_usdt - capital_used_spot, ZERO)


def _free_futures_capital(
    sizing_input: HedgeSizingInput,
    capital_used_spot: Decimal,
    futures_margin_required: Decimal,
) -> Decimal:
    if sizing_input.spot_exchange == sizing_input.futures_exchange:
        return max(
            sizing_input.spot_capital.available_capital_usdt
            - sizing_input.spot_capital.reserve_usdt
            - capital_used_spot
            - futures_margin_required,
            ZERO,
        )
    return max(
        sizing_input.futures_capital.available_capital_usdt
        - sizing_input.futures_capital.reserve_usdt
        - futures_margin_required,
        ZERO,
    )


def _reduced_budget(current_budget: Decimal, ratio: Decimal) -> Decimal:
    bounded = min(max(ratio, Decimal("0.01")), Decimal("0.999"))
    return current_budget * bounded


def _empty_result(
    sizing_input: HedgeSizingInput,
    status: HedgeSizingStatus,
    *,
    spot_quote_used: Decimal = ZERO,
    gross_spot_base_quantity: Decimal = ZERO,
    net_spot_base_quantity: Decimal = ZERO,
    warnings: tuple[str, ...] = (),
    suggested_spot_trade_quote_budget: Decimal | None = None,
) -> HedgeSizingResult:
    return HedgeSizingResult(
        route_id=sizing_input.route_id,
        spot_exchange=sizing_input.spot_exchange,
        futures_exchange=sizing_input.futures_exchange,
        spot_budget_requested=sizing_input.spot_budget_requested,
        spot_budget_available=sizing_input.spot_budget_available,
        spot_quote_used=spot_quote_used,
        spot_fee=ZERO,
        spot_fee_asset=sizing_input.fee_deduction_asset,
        gross_spot_base_quantity=gross_spot_base_quantity,
        net_spot_base_quantity=net_spot_base_quantity,
        futures_quantity=ZERO,
        spot_notional=spot_quote_used,
        futures_notional=ZERO,
        futures_margin_required=ZERO,
        futures_margin_available=ZERO,
        futures_margin_remaining=ZERO,
        leverage=sizing_input.leverage,
        hedge_ratio=None,
        delta_base=net_spot_base_quantity,
        delta_notional=ZERO,
        delta_mismatch_rate=None,
        capital_used_spot=spot_quote_used,
        capital_used_futures=ZERO,
        total_capital_used=spot_quote_used,
        spot_free_capital=max(
            sizing_input.spot_capital.available_capital_usdt - spot_quote_used,
            ZERO,
        ),
        futures_free_capital=max(
            sizing_input.futures_capital.available_capital_usdt
            - sizing_input.futures_capital.reserve_usdt,
            ZERO,
        ),
        fully_fillable=False,
        status=status,
        warnings=warnings,
        suggested_spot_trade_quote_budget=suggested_spot_trade_quote_budget,
    )
