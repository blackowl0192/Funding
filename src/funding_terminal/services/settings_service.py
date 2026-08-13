from __future__ import annotations

from decimal import Decimal, InvalidOperation

from funding_terminal.domain.enums import ExecutionMode
from funding_terminal.domain.errors import SettingsValidationError
from funding_terminal.domain.models import TradingSettings

MAX_CONFIGURED_FEE_RATE = Decimal("0.01")

DEFAULT_TRADING_SETTINGS = TradingSettings(
    total_capital=Decimal("4000"),
    spot_budget=Decimal("2000"),
    futures_margin_budget=Decimal("2000"),
    futures_leverage=1,
    quote_asset="USDT",
    spot_maker_base_fee=Decimal("0.001"),
    spot_taker_base_fee=Decimal("0.001"),
    futures_maker_base_fee=Decimal("0.0002"),
    futures_taker_base_fee=Decimal("0.0005"),
    fee_discount_rate=Decimal("0"),
    default_execution_mode=ExecutionMode.TAKER,
    exit_negative_events_threshold=3,
    exit_min_positive_persistence=Decimal("0.50"),
    exit_short_window_events=3,
    watch_short_mean_threshold=Decimal("0.00005"),
    funding_trend_tolerance_rate=Decimal("0.00005"),
    candidate_history_days=14,
    candidate_min_mean_funding_rate=Decimal("0"),
    candidate_min_median_funding_rate=Decimal("0"),
    candidate_min_positive_ratio=Decimal("0.70"),
    candidate_min_stability_score=Decimal("60"),
    candidate_min_funding_events=30,
    candidate_allow_current_negative=True,
    candidate_max_current_negative_rate=Decimal("-0.0001"),
    candidate_require_good_data_quality=True,
    candidate_bootstrap_history_days=30,
)


class SettingsService:
    def build_settings(
        self,
        *,
        total_capital: str,
        spot_budget: str,
        futures_margin_budget: str,
        futures_leverage: str,
        quote_asset: str,
        spot_maker_base_fee_percent: str,
        spot_taker_base_fee_percent: str,
        futures_maker_base_fee_percent: str,
        futures_taker_base_fee_percent: str,
        fee_discount_percent: str = "0",
        default_execution_mode: str = ExecutionMode.TAKER.value,
        exit_negative_events_threshold: str = "3",
        exit_min_positive_persistence_percent: str = "50",
        exit_short_window_events: str = "3",
        watch_short_mean_threshold_percent: str = "0.005",
        funding_trend_tolerance_percent: str = "0.005",
        candidate_history_days: str = "14",
        candidate_min_mean_funding_rate_percent: str = "0",
        candidate_min_median_funding_rate_percent: str = "0",
        candidate_min_positive_ratio_percent: str = "70",
        candidate_min_stability_score: str = "60",
        candidate_min_funding_events: str = "30",
        candidate_allow_current_negative: bool = True,
        candidate_max_current_negative_rate_percent: str = "-0.01",
        candidate_require_good_data_quality: bool = True,
        candidate_bootstrap_history_days: str = "30",
    ) -> TradingSettings:
        mode = self._execution_mode(default_execution_mode)
        settings = TradingSettings(
            total_capital=self._positive_decimal(total_capital, "Total capital"),
            spot_budget=self._non_negative_decimal(spot_budget, "Spot budget"),
            futures_margin_budget=self._non_negative_decimal(
                futures_margin_budget,
                "Futures Margin Budget",
            ),
            futures_leverage=self._leverage(futures_leverage),
            quote_asset=quote_asset.strip().upper(),
            spot_maker_base_fee=self.fee_percent_to_fraction(
                spot_maker_base_fee_percent,
                "Spot maker fee",
            ),
            spot_taker_base_fee=self.fee_percent_to_fraction(
                spot_taker_base_fee_percent,
                "Spot taker fee",
            ),
            futures_maker_base_fee=self.fee_percent_to_fraction(
                futures_maker_base_fee_percent,
                "Futures maker fee",
            ),
            futures_taker_base_fee=self.fee_percent_to_fraction(
                futures_taker_base_fee_percent,
                "Futures taker fee",
            ),
            fee_discount_rate=self.percent_to_fraction(fee_discount_percent, "Fee discount"),
            default_execution_mode=mode,
            exit_negative_events_threshold=self._positive_int(
                exit_negative_events_threshold,
                "Exit negative events threshold",
            ),
            exit_min_positive_persistence=self.percent_to_fraction(
                exit_min_positive_persistence_percent,
                "Exit minimum positive persistence",
            ),
            exit_short_window_events=self._positive_int(
                exit_short_window_events,
                "Exit short window events",
            ),
            watch_short_mean_threshold=self.percent_to_fraction(
                watch_short_mean_threshold_percent,
                "Watch short mean threshold",
            ),
            funding_trend_tolerance_rate=self.percent_to_fraction(
                funding_trend_tolerance_percent,
                "Funding trend tolerance",
            ),
            candidate_history_days=self._candidate_history_days(candidate_history_days),
            candidate_min_mean_funding_rate=self.percent_to_fraction(
                candidate_min_mean_funding_rate_percent,
                "Candidate minimum mean funding",
            ),
            candidate_min_median_funding_rate=self.percent_to_fraction(
                candidate_min_median_funding_rate_percent,
                "Candidate minimum median funding",
            ),
            candidate_min_positive_ratio=self.percent_to_fraction(
                candidate_min_positive_ratio_percent,
                "Candidate minimum positive ratio",
            ),
            candidate_min_stability_score=self._bounded_decimal(
                candidate_min_stability_score,
                "Candidate minimum stability score",
                minimum=Decimal("0"),
                maximum=Decimal("100"),
            ),
            candidate_min_funding_events=self._positive_int(
                candidate_min_funding_events,
                "Candidate minimum funding events",
            ),
            candidate_allow_current_negative=candidate_allow_current_negative,
            candidate_max_current_negative_rate=self.signed_percent_to_fraction(
                candidate_max_current_negative_rate_percent,
                "Candidate max current negative funding",
            ),
            candidate_require_good_data_quality=candidate_require_good_data_quality,
            candidate_bootstrap_history_days=self._positive_int(
                candidate_bootstrap_history_days,
                "Candidate bootstrap history days",
            ),
        )
        self.validate(settings)
        return settings

    def validate(self, settings: TradingSettings) -> None:
        if settings.quote_asset != "USDT":
            raise SettingsValidationError("Quote asset must be USDT in Stage 1.")
        if settings.total_capital <= 0:
            raise SettingsValidationError("Total capital must be positive.")
        if settings.spot_budget < 0:
            raise SettingsValidationError("Spot budget cannot be negative.")
        if settings.futures_margin_budget < 0:
            raise SettingsValidationError("Futures Margin Budget cannot be negative.")
        if settings.spot_budget + settings.futures_margin_budget > settings.total_capital:
            raise SettingsValidationError(
                "Spot budget plus Futures Margin Budget cannot exceed Total Capital."
            )
        if settings.futures_leverage not in {1, 2}:
            raise SettingsValidationError("Futures leverage must be 1x or 2x in Stage 1.")
        fees = (
            settings.spot_maker_base_fee,
            settings.spot_taker_base_fee,
            settings.futures_maker_base_fee,
            settings.futures_taker_base_fee,
        )
        if any(fee < 0 for fee in fees):
            raise SettingsValidationError("Configured fees cannot be negative.")
        if any(fee > MAX_CONFIGURED_FEE_RATE for fee in fees):
            raise SettingsValidationError("Configured fees must be 1% or lower.")
        if settings.fee_discount_rate < 0:
            raise SettingsValidationError("Fee discount cannot be negative.")
        if settings.fee_discount_rate >= Decimal("1"):
            raise SettingsValidationError("Fee discount must be less than 100%.")
        if settings.exit_negative_events_threshold < 1:
            raise SettingsValidationError("Exit negative events threshold must be positive.")
        if settings.exit_short_window_events < 1:
            raise SettingsValidationError("Exit short window events must be positive.")
        if settings.exit_min_positive_persistence < 0:
            raise SettingsValidationError("Exit minimum positive persistence cannot be negative.")
        if settings.exit_min_positive_persistence > Decimal("1"):
            raise SettingsValidationError("Exit minimum positive persistence cannot exceed 100%.")
        if settings.watch_short_mean_threshold < 0:
            raise SettingsValidationError("Watch short mean threshold cannot be negative.")
        if settings.funding_trend_tolerance_rate < 0:
            raise SettingsValidationError("Funding trend tolerance cannot be negative.")
        if settings.candidate_history_days not in {7, 14, 30}:
            raise SettingsValidationError("Candidate history days must be one of: 7, 14, 30.")
        if settings.candidate_bootstrap_history_days < settings.candidate_history_days:
            raise SettingsValidationError(
                "Candidate bootstrap history days cannot be lower than analysis history days."
            )
        if settings.candidate_min_mean_funding_rate < 0:
            raise SettingsValidationError("Candidate minimum mean funding cannot be negative.")
        if settings.candidate_min_median_funding_rate < 0:
            raise SettingsValidationError("Candidate minimum median funding cannot be negative.")
        if settings.candidate_min_positive_ratio < 0 or settings.candidate_min_positive_ratio > 1:
            raise SettingsValidationError(
                "Candidate minimum positive ratio must be between 0% and 100%."
            )
        if (
            settings.candidate_min_stability_score < 0
            or settings.candidate_min_stability_score > 100
        ):
            raise SettingsValidationError(
                "Candidate minimum stability score must be between 0 and 100."
            )
        if settings.candidate_min_funding_events < 1:
            raise SettingsValidationError("Candidate minimum funding events must be positive.")
        if settings.candidate_max_current_negative_rate > 0:
            raise SettingsValidationError(
                "Candidate max current negative funding must be zero or negative."
            )

    def percent_to_fraction(self, value: str, label: str = "Fee") -> Decimal:
        percent = self._decimal(value, label)
        if percent < 0:
            raise SettingsValidationError(f"{label} cannot be negative.")
        return percent / Decimal("100")

    def fee_percent_to_fraction(self, value: str, label: str = "Fee") -> Decimal:
        fee = self.percent_to_fraction(value, label)
        if fee > MAX_CONFIGURED_FEE_RATE:
            raise SettingsValidationError(f"{label} must be 1% or lower.")
        return fee

    def signed_percent_to_fraction(self, value: str, label: str = "Rate") -> Decimal:
        return self._decimal(value, label) / Decimal("100")

    def fraction_to_percent(self, value: Decimal) -> Decimal:
        return value * Decimal("100")

    def _non_negative_decimal(self, value: str, label: str) -> Decimal:
        decimal_value = self._decimal(value, label)
        if decimal_value < 0:
            raise SettingsValidationError(f"{label} cannot be negative.")
        return decimal_value

    def _positive_decimal(self, value: str, label: str) -> Decimal:
        decimal_value = self._decimal(value, label)
        if decimal_value <= 0:
            raise SettingsValidationError(f"{label} must be positive.")
        return decimal_value

    def _bounded_decimal(
        self,
        value: str,
        label: str,
        *,
        minimum: Decimal,
        maximum: Decimal,
    ) -> Decimal:
        decimal_value = self._decimal(value, label)
        if decimal_value < minimum or decimal_value > maximum:
            raise SettingsValidationError(f"{label} must be between {minimum} and {maximum}.")
        return decimal_value

    def _decimal(self, value: str, label: str) -> Decimal:
        try:
            decimal_value = Decimal(value.strip())
        except (InvalidOperation, AttributeError) as exc:
            raise SettingsValidationError(f"{label} must be a valid decimal number.") from exc
        if not decimal_value.is_finite():
            raise SettingsValidationError(f"{label} must be a finite decimal number.")
        return decimal_value

    def _leverage(self, value: str) -> int:
        normalized = value.strip()
        if normalized not in {"1", "2"}:
            raise SettingsValidationError("Futures leverage must be 1x or 2x in Stage 1.")
        return int(normalized)

    def _positive_int(self, value: str, label: str) -> int:
        try:
            parsed = int(value.strip())
        except (AttributeError, ValueError) as exc:
            raise SettingsValidationError(f"{label} must be a whole number.") from exc
        if parsed < 1:
            raise SettingsValidationError(f"{label} must be positive.")
        return parsed

    def _candidate_history_days(self, value: str) -> int:
        parsed = self._positive_int(value, "Candidate history days")
        if parsed not in {7, 14, 30}:
            raise SettingsValidationError("Candidate history days must be one of: 7, 14, 30.")
        return parsed

    def _execution_mode(self, value: str) -> ExecutionMode:
        try:
            return ExecutionMode(value.strip().upper())
        except ValueError as exc:
            allowed = ", ".join(mode.value for mode in ExecutionMode)
            raise SettingsValidationError(f"Execution mode must be one of: {allowed}.") from exc


def format_decimal(value: Decimal) -> str:
    normalized = value.normalize()
    return format(normalized, "f")
