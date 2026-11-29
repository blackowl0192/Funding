from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

import uvicorn

from funding_terminal.config import Settings, get_settings
from funding_terminal.db.database import Database
from funding_terminal.db.migrations import MigrationRunner, check_schema_compatibility
from funding_terminal.domain.enums import (
    BasisScenario,
    Exchange,
    ExecutionBroker,
    ExecutionMode,
    FeeDeductionAsset,
    FundingScenario,
    MarketType,
    OpportunityStatus,
)
from funding_terminal.domain.errors import FundingTerminalError
from funding_terminal.domain.models import DashboardStats, TradingSettings
from funding_terminal.domain.routes import ExchangeCapitalAllocation, FeeSchedule
from funding_terminal.exchange.binance.client import BinancePublicClient
from funding_terminal.exchange.registry import ExchangeAdapterRegistry, build_exchange_registry
from funding_terminal.exchange.request_budget import PublicApiBudget
from funding_terminal.main import setup_logging
from funding_terminal.repositories.candidate_repository import FundingCandidateRepository
from funding_terminal.repositories.exchange_repository import (
    CapitalAllocationRepository,
    ExchangeInstrumentRepository,
    FeeScheduleRepository,
    StrategyRouteRepository,
)
from funding_terminal.repositories.funding_repository import (
    FundingCurrentRepository,
    FundingEventRepository,
    FundingSettlementObservationRepository,
    FundingStatisticsRepository,
    FundingSyncRepository,
)
from funding_terminal.repositories.import_repository import ImportRepository
from funding_terminal.repositories.market_repository import (
    MarketQuoteRepository,
    RouteMarketSnapshotRepository,
)
from funding_terminal.repositories.opportunity_repository import OpportunityRepository
from funding_terminal.repositories.settings_repository import SettingsRepository
from funding_terminal.repositories.symbol_repository import SymbolRepository
from funding_terminal.services.collector_service import CollectorService
from funding_terminal.services.exchange_service import (
    InstrumentSyncService,
    RouteGenerationService,
    format_availability_lines,
    format_route_lines,
)
from funding_terminal.services.funding_candidate_service import (
    FundingCandidateDiscoveryService,
    format_candidate_refresh_lines,
    format_candidate_table_lines,
)
from funding_terminal.services.funding_observer_service import (
    FundingSettlementObservationService,
    format_observer_run_lines,
    format_observer_status_lines,
)
from funding_terminal.services.funding_persistence_service import (
    FundingPersistenceService,
    format_funding_persistence_lines,
)
from funding_terminal.services.funding_service import (
    FundingReportService,
    MultiExchangeFundingSyncService,
    format_funding_report_lines,
)
from funding_terminal.services.hedge_sizing_service import (
    HedgeSizingService,
    format_hedge_sizing_lines,
)
from funding_terminal.services.import_service import ImportService
from funding_terminal.services.market_service import (
    MarketDataService,
    MarketWorkflowService,
    OrderBookService,
    RouteMarketService,
    format_market_status_lines,
    format_market_sync_lines,
    format_order_book_analysis_lines,
    format_route_market_lines,
    load_market_status,
)
from funding_terminal.services.opportunity_service import (
    OpportunityRankingService,
    format_opportunity_lines,
    format_opportunity_refresh_lines,
)
from funding_terminal.services.settings_service import format_decimal
from funding_terminal.services.strategy_economics_service import (
    StrategyEconomicsService,
    format_strategy_economics_lines,
)
from funding_terminal.services.universe_service import UniverseService


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    settings = get_settings()
    setup_logging(settings)

    if args.command == "run":
        try:
            asyncio.run(_check_run_database(settings))
        except FundingTerminalError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        uvicorn.run(
            "funding_terminal.main:create_app",
            factory=True,
            host=settings.app_host,
            port=settings.app_port,
            reload=settings.app_debug,
        )
        return 0

    try:
        return asyncio.run(_run_async(args, settings))
    except FundingTerminalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m funding_terminal")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("run")
    subparsers.add_parser("migrate")
    subparsers.add_parser("check-db")
    subparsers.add_parser("check-binance")
    subparsers.add_parser("check-bybit")
    collector_parser = subparsers.add_parser("collector")
    collector_parser.add_argument("--once", action="store_true")
    subparsers.add_parser("collector-status")
    import_parser = subparsers.add_parser(
        "import-universe",
        help=argparse.SUPPRESS,
        description=(
            "Legacy/dev-only manual universe import. "
            "Production workflow uses refresh-candidates."
        ),
    )
    import_parser.add_argument("path")
    subparsers.add_parser("refresh-universe")
    subparsers.add_parser("status")
    sync_instruments_parser = subparsers.add_parser("sync-instruments")
    sync_instruments_parser.add_argument("--exchange", action="append", choices=_exchange_choices())
    sync_instruments_parser.add_argument("--all", action="store_true")
    routes_parser = subparsers.add_parser("routes")
    routes_parser.add_argument("--symbol", default="")
    routes_parser.add_argument("--spot-exchange", choices=_exchange_choices(), default="")
    routes_parser.add_argument("--futures-exchange", choices=_exchange_choices(), default="")
    routes_parser.add_argument("--no-generate", action="store_true")
    sync_funding_parser = subparsers.add_parser("sync-funding")
    sync_funding_parser.add_argument("--days", type=int, default=30)
    sync_funding_parser.add_argument("--symbols", default="")
    sync_funding_parser.add_argument("--current-only", action="store_true")
    sync_funding_parser.add_argument("--history-only", action="store_true")
    sync_funding_parser.add_argument("--exchange", action="append", choices=_exchange_choices())
    sync_funding_parser.add_argument("--all-exchanges", action="store_true")
    funding_status_parser = subparsers.add_parser("funding-status")
    funding_status_parser.add_argument("--exchange", action="append", choices=_exchange_choices())
    funding_observer_status_parser = subparsers.add_parser("funding-observer-status")
    funding_observer_status_parser.add_argument(
        "--exchange", action="append", choices=_exchange_choices()
    )
    funding_observer_status_parser.add_argument("--symbols", default="")
    funding_observer_once_parser = subparsers.add_parser("funding-observer-once")
    funding_observer_once_parser.add_argument(
        "--exchange", action="append", choices=_exchange_choices()
    )
    funding_observer_once_parser.add_argument("--symbols", default="")
    funding_observer_parser = subparsers.add_parser("funding-observer")
    funding_observer_parser.add_argument("--exchange", action="append", choices=_exchange_choices())
    funding_observer_parser.add_argument("--symbols", default="")
    funding_observer_parser.add_argument("--poll-seconds", type=int, default=None)
    refresh_candidates_parser = subparsers.add_parser("refresh-candidates")
    refresh_candidates_parser.add_argument("--saved-only", action="store_true")
    refresh_candidates_parser.add_argument(
        "--exchange", action="append", choices=_exchange_choices()
    )
    candidates_parser = subparsers.add_parser("candidates")
    candidates_parser.add_argument("--show-rejected", action="store_true")
    candidates_parser.add_argument("--limit", type=int, default=20)
    candidates_parser.add_argument(
        "--sort",
        choices=["score", "current", "mean", "positive_ratio", "stability", "base_asset"],
        default="score",
    )
    candidates_parser.add_argument("--direction", choices=["asc", "desc"], default="desc")
    subparsers.add_parser("candidate-status")
    refresh_opportunities_parser = subparsers.add_parser("refresh-opportunities")
    refresh_opportunities_parser.add_argument("--candidate-limit", type=int, default=None)
    refresh_opportunities_parser.add_argument("--holding-days", default="")
    opportunities_parser = subparsers.add_parser("opportunities")
    opportunities_parser.add_argument("--limit", type=int, default=50)
    opportunities_parser.add_argument(
        "--status",
        choices=[status.value for status in OpportunityStatus],
        default="",
    )
    opportunities_parser.add_argument("--spot-exchange", choices=_exchange_choices(), default="")
    opportunities_parser.add_argument("--futures-exchange", choices=_exchange_choices(), default="")
    opportunities_parser.add_argument("--min-score", default="")
    opportunities_parser.add_argument(
        "--min-return",
        default="",
        help="Minimum return on used capital as percent, for example 0.5 for 0.5%%.",
    )
    opportunities_parser.add_argument(
        "--sort",
        choices=["score", "return", "net", "funding", "asset", "updated"],
        default="score",
    )
    opportunities_parser.add_argument("--direction", choices=["asc", "desc"], default="desc")
    funding_report_parser = subparsers.add_parser("funding-report")
    funding_report_parser.add_argument("--window", type=int, choices=[7, 14, 30], default=14)
    funding_report_parser.add_argument("--limit", type=int, default=20)
    funding_report_parser.add_argument("--exchange", choices=_exchange_choices(), default="")
    funding_report_parser.add_argument(
        "--sort",
        choices=["stability", "mean", "cumulative"],
        default="stability",
    )
    funding_health_parser = subparsers.add_parser("funding-health")
    funding_health_parser.add_argument("route_id", type=int)
    funding_health_parser.add_argument("--futures-notional", default="0")
    funding_health_parser.add_argument("--exit-fees", default="0")
    sync_market_parser = subparsers.add_parser("sync-market")
    sync_market_parser.add_argument("--exchange", action="append", choices=_exchange_choices())
    sync_market_parser.add_argument("--all", action="store_true")
    subparsers.add_parser("market-status")
    route_market_parser = subparsers.add_parser("route-market")
    route_market_parser.add_argument("--symbol", default="")
    route_market_parser.add_argument("--limit", type=int, default=20)
    route_market_parser.add_argument("--sort", choices=["basis", "age", "base"], default="basis")
    analyze_route_parser = subparsers.add_parser("analyze-route")
    analyze_route_parser.add_argument("route_id", type=int)
    analyze_route_parser.add_argument("--spot-budget", default="2000")
    analyze_route_parser.add_argument("--limit", type=int, default=100)
    size_route_parser = subparsers.add_parser("size-route")
    size_route_parser.add_argument("route_id", type=int)
    size_route_parser.add_argument("--spot-budget", default="2000")
    size_route_parser.add_argument("--leverage", type=int, choices=[1, 2], default=None)
    size_route_parser.add_argument(
        "--execution-mode",
        choices=[ExecutionMode.MAKER.value, ExecutionMode.TAKER.value],
        default="",
    )
    size_route_parser.add_argument(
        "--fee-deduction-asset",
        choices=[FeeDeductionAsset.BASE.value, FeeDeductionAsset.QUOTE.value],
        default="",
    )
    size_route_parser.add_argument("--limit", type=int, default=100)
    economics_parser = subparsers.add_parser("economics")
    economics_parser.add_argument("route_id", type=int)
    economics_parser.add_argument("--spot-budget", default="2000")
    economics_parser.add_argument("--leverage", type=int, choices=[1, 2], default=2)
    economics_parser.add_argument("--days", default="7")
    economics_parser.add_argument(
        "--funding-scenario",
        choices=["base", "conservative"],
        default="base",
    )
    economics_parser.add_argument(
        "--basis-scenario",
        choices=["convergence", "unchanged", "adverse"],
        default="unchanged",
    )
    economics_parser.add_argument(
        "--execution-mode",
        choices=[ExecutionMode.MAKER.value, ExecutionMode.TAKER.value],
        default="",
    )
    economics_parser.add_argument(
        "--fee-deduction-asset",
        choices=[FeeDeductionAsset.BASE.value, FeeDeductionAsset.QUOTE.value],
        default="",
    )
    economics_parser.add_argument(
        "--adverse-basis-change",
        default="",
        help="Adverse basis change as a decimal rate, for example 0.005 for 0.5%%.",
    )
    return parser


def _exchange_choices() -> list[str]:
    return [exchange.value for exchange in Exchange]


async def _check_run_database(settings: Settings) -> None:
    db = Database(settings.database_url)
    await db.connect()
    try:
        await check_schema_compatibility(db, settings.migrations_dir)
    finally:
        await db.close()


async def _run_async(args: argparse.Namespace, settings: Settings) -> int:
    if args.command == "migrate":
        applied = await MigrationRunner(settings).run()
        if applied:
            for migration in applied:
                print(f"applied migration: {migration.name}")
        else:
            print("migrations: up to date")
        return 0

    if args.command == "check-binance":
        client = BinancePublicClient(settings)
        try:
            spot_ok, futures_ok = await asyncio.gather(client.check_spot(), client.check_futures())
        finally:
            await client.aclose()
        print(f"binance_spot: {'OK' if spot_ok else 'ERROR'}")
        print(f"binance_futures: {'OK' if futures_ok else 'ERROR'}")
        return 0 if spot_ok and futures_ok else 1

    if args.command == "check-bybit":
        registry = build_exchange_registry(settings)
        try:
            ok = await registry.get(Exchange.BYBIT).health_check()
        finally:
            await registry.aclose()
        print(f"bybit_public: {'OK' if ok else 'ERROR'}")
        return 0 if ok else 1

    db = Database(settings.database_url)
    await db.connect()
    try:
        await check_schema_compatibility(db, settings.migrations_dir)
    except Exception:
        await db.close()
        raise
    client = BinancePublicClient(settings, budget=PublicApiBudget(
        db, Exchange.BINANCE, settings.binance_request_interval_seconds
    ))
    registry = build_exchange_registry(settings, binance_client=client, db=db)
    try:
        if args.command == "collector":
            await CollectorService(
                db, registry, settings, _candidate_discovery_service(db, registry, settings),
                _funding_observer_service(db, registry, settings),
                _opportunity_service(db, registry, settings),
            ).run(once=args.once)
            return 0
        if args.command == "collector-status":
            rows = await db.fetch("SELECT * FROM collector_jobs ORDER BY name")
            for row in rows:
                print(
                    f"{row['name']}: {row['status']} last_success={row['last_success_at']} "
                    f"next={row['next_run_at']} duration={row['duration_seconds']} "
                    f"error={row['error']}"
                )
            if not rows:
                print("collector: not started")
            return 0
        if args.command == "check-db":
            ok = await db.health_check()
            print(f"database: {'OK' if ok else 'ERROR'}")
            return 0 if ok else 1
        if args.command == "import-universe":
            return await _import_universe(settings, db, client, Path(args.path))
        if args.command == "refresh-universe":
            entries = await UniverseService(SymbolRepository(db), client).refresh_universe()
            print(f"refreshed_symbols: {len(entries)}")
            return 0
        if args.command == "sync-instruments":
            return await _sync_instruments(db, registry, args)
        if args.command == "routes":
            return await _routes(db, args)
        if args.command == "sync-funding":
            return await _sync_funding(db, registry, args)
        if args.command == "funding-status":
            return await _funding_status(db, args)
        if args.command == "funding-observer-status":
            return await _funding_observer_status(db, registry, settings, args)
        if args.command == "funding-observer-once":
            return await _funding_observer_once(db, registry, settings, args)
        if args.command == "funding-observer":
            return await _funding_observer(db, registry, settings, args)
        if args.command == "refresh-candidates":
            return await _refresh_candidates(db, registry, settings, args)
        if args.command == "candidates":
            return await _candidates(db, args)
        if args.command == "candidate-status":
            return await _candidate_status(db)
        if args.command == "refresh-opportunities":
            return await _refresh_opportunities(db, registry, settings, args)
        if args.command == "opportunities":
            return await _opportunities(db, args)
        if args.command == "funding-report":
            return await _funding_report(db, args)
        if args.command == "funding-health":
            return await _funding_health(db, registry, args)
        if args.command == "sync-market":
            return await _sync_market(db, registry, settings, args)
        if args.command == "market-status":
            return await _market_status(db, settings)
        if args.command == "route-market":
            return await _route_market(db, settings, args)
        if args.command == "analyze-route":
            return await _analyze_route(db, registry, args)
        if args.command == "size-route":
            return await _size_route(db, registry, settings, args)
        if args.command == "economics":
            return await _economics(db, registry, settings, args)
        if args.command == "status":
            return await _status(db, registry, client)
    finally:
        await registry.aclose()
        await db.close()
    return 1


async def _import_universe(
    settings: Settings,
    db: Database,
    client: BinancePublicClient,
    path: Path,
) -> int:
    try:
        filename, content = await asyncio.to_thread(_read_import_file, path)
    except FileNotFoundError:
        print(f"error: file not found: {path}", file=sys.stderr)
        return 1
    result = await ImportService(
        settings,
        SymbolRepository(db),
        ImportRepository(db),
        client,
    ).import_universe(filename, content)
    print(f"total_rows: {result.total_rows}")
    print(f"matched: {result.matched_count}")
    print(f"rejected: {result.rejected_count}")
    print(f"duplicates: {result.duplicate_count}")
    print(f"invalid: {result.invalid_count}")
    return 0


def _read_import_file(path: Path) -> tuple[str, bytes]:
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(path)
    return path.name, path.read_bytes()


async def _sync_instruments(
    db: Database,
    registry: ExchangeAdapterRegistry,
    args: argparse.Namespace,
) -> int:
    exchanges = None if args.all else _parse_exchange_filters(args.exchange)
    result = await InstrumentSyncService(
        registry,
        ExchangeInstrumentRepository(db),
    ).sync_instruments(exchanges)
    print(f"exchanges: {result.total_exchanges}")
    print(f"success: {result.success}")
    print(f"failed: {result.failed}")
    print(f"instruments_upserted: {result.instruments_upserted}")
    for item in result.results:
        print(
            f"{item.exchange.value}: spot={item.spot_count} "
            f"perpetual={item.perpetual_count} upserted={item.upserted_count}"
        )
        if item.error:
            print(f"error {item.exchange.value}: {item.error}")
    return 0 if result.failed == 0 else 1


async def _routes(db: Database, args: argparse.Namespace) -> int:
    instrument_repo = ExchangeInstrumentRepository(db)
    route_repo = StrategyRouteRepository(db)
    if not args.no_generate:
        generation = await RouteGenerationService(instrument_repo, route_repo).generate_routes()
        print(f"routes_generated: {generation.total_routes}")
        print(f"eligible_routes: {generation.eligible_routes}")
    availability = await instrument_repo.availability_matrix()
    for line in format_availability_lines(availability):
        print(line)
    routes = await route_repo.list_routes(
        base_asset=args.symbol or None,
        spot_exchange=_parse_optional_exchange(args.spot_exchange),
        futures_exchange=_parse_optional_exchange(args.futures_exchange),
        eligible_only=True,
    )
    for line in format_route_lines(routes):
        print(line)
    return 0


async def _sync_funding(
    db: Database,
    registry: ExchangeAdapterRegistry | None,
    args: argparse.Namespace,
) -> int:
    if args.current_only and args.history_only:
        print("error: --current-only and --history-only are mutually exclusive", file=sys.stderr)
        return 2
    if args.days < 1:
        print("error: --days must be positive", file=sys.stderr)
        return 2
    if registry is None:
        return 2
    exchanges = _parse_funding_exchanges(args)
    service = _funding_sync_service(db, registry)
    result = await service.sync_funding_universe(
        days=args.days,
        symbols=_parse_symbol_list(args.symbols),
        exchanges=exchanges,
        current_only=args.current_only,
        history_only=args.history_only,
    )
    print(f"total: {result.total}")
    print(f"success: {result.success}")
    print(f"failed: {result.failed}")
    print(f"events_inserted: {result.events_inserted}")
    print(f"events_existing: {result.events_existing}")
    print(f"statistics_updated: {result.statistics_updated}")
    print(f"current_updated: {result.current_updated}")
    for error in result.errors:
        print(f"error {error.symbol}: {error.error}")
    return 0 if result.failed == 0 else 1


async def _funding_status(db: Database, args: argparse.Namespace) -> int:
    exchanges = _parse_exchange_filters(args.exchange)
    summary = await FundingReportService(
        SettingsRepository(db),
        FundingStatisticsRepository(db),
        FundingSyncRepository(db),
    ).status_summary(exchanges=exchanges)
    print(f"tracked: {summary.tracked}")
    print(f"history_synced: {summary.history_synced}")
    print(f"failed: {summary.failed}")
    print(f"current_positive: {summary.current_positive}")
    print(f"current_negative: {summary.current_negative}")
    print(f"stale: {summary.stale}")
    print(f"last_sync: {summary.last_sync or 'never'}")
    return 0


async def _funding_observer_status(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
    args: argparse.Namespace,
) -> int:
    summary = await _funding_observer_service(db, registry, settings).status(
        symbols=_parse_symbol_list(args.symbols),
        exchanges=_parse_observer_exchanges(args),
    )
    for line in format_observer_status_lines(summary):
        print(line)
    return 0


async def _funding_observer_once(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
    args: argparse.Namespace,
) -> int:
    result = await _funding_observer_service(db, registry, settings).run_once(
        symbols=_parse_symbol_list(args.symbols),
        exchanges=_parse_observer_exchanges(args),
    )
    for line in format_observer_run_lines(result):
        print(line)
    return 0


async def _funding_observer(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
    args: argparse.Namespace,
) -> int:
    await _funding_observer_service(db, registry, settings).run_forever(
        symbols=_parse_symbol_list(args.symbols),
        exchanges=_parse_observer_exchanges(args),
        poll_seconds=args.poll_seconds,
    )
    return 0


async def _refresh_candidates(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
    args: argparse.Namespace,
) -> int:
    discovery = _candidate_discovery_service(db, registry, settings)
    if args.saved_only:
        if args.exchange:
            print(
                "error: --saved-only evaluates all saved venues; omit --exchange", file=sys.stderr
            )
            return 2
        candidates, evaluations = await discovery.refresh_saved()
        print("mode: SAVED_DATA_ONLY")
        print(f"assets: {len(candidates)}")
        print(f"venues: {len(evaluations)}")
        return 0
    result = await discovery.refresh(
        exchanges=_parse_candidate_exchanges(args),
    )
    for line in format_candidate_refresh_lines(result):
        print(line)
    return 0 if result.run.status.value != "FAILED" else 1


async def _candidates(db: Database, args: argparse.Namespace) -> int:
    if args.limit < 1:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    rows = await FundingCandidateRepository(
        db, current_stale_seconds=get_settings().current_funding_stale_seconds
    ).list_candidates(
        show_rejected=args.show_rejected,
        sort=args.sort,
        direction=args.direction,
        limit=args.limit,
    )
    for line in format_candidate_table_lines(rows):
        print(line)
    return 0


async def _candidate_status(db: Database) -> int:
    summary = await FundingCandidateRepository(
        db, current_stale_seconds=get_settings().current_funding_stale_seconds
    ).status_summary()
    print(f"discovered_assets: {summary.discovered_assets}")
    print(f"assets_with_routes: {summary.assets_with_routes}")
    print(f"funding_eligible: {summary.funding_eligible}")
    print(f"ready_for_analysis: {summary.ready_for_analysis}")
    print(f"rejected: {summary.rejected}")
    print(f"last_refresh: {summary.last_refresh or 'never'}")
    print(
        "last_successful_funding_sync: "
        f"{summary.last_successful_funding_sync or 'never'}"
    )
    return 0


async def _refresh_opportunities(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
    args: argparse.Namespace,
) -> int:
    if args.candidate_limit is not None and args.candidate_limit < 1:
        print("error: --candidate-limit must be positive", file=sys.stderr)
        return 2
    try:
        holding_days = (
            _positive_decimal(args.holding_days, "--holding-days")
            if args.holding_days
            else None
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = await _opportunity_service(db, registry, settings).refresh(
        candidate_limit=args.candidate_limit,
        holding_days=holding_days,
    )
    for line in format_opportunity_refresh_lines(result):
        print(line)
    return 0 if result.run.status != "FAILED" else 1


async def _opportunities(db: Database, args: argparse.Namespace) -> int:
    if args.limit < 1:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    try:
        min_score = (
            _non_negative_decimal(args.min_score, "--min-score") if args.min_score else None
        )
        min_return = (
            _non_negative_decimal(args.min_return, "--min-return") / Decimal("100")
            if args.min_return
            else None
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    rows = await OpportunityRepository(
        db, current_stale_seconds=get_settings().current_funding_stale_seconds
    ).list_results(
        status=OpportunityStatus(args.status) if args.status else None,
        spot_exchange=_parse_optional_exchange(args.spot_exchange),
        futures_exchange=_parse_optional_exchange(args.futures_exchange),
        min_score=min_score,
        min_return=min_return,
        sort=args.sort,
        direction=args.direction,
        limit=args.limit,
    )
    for line in format_opportunity_lines(rows):
        print(line)
    return 0


async def _funding_report(db: Database, args: argparse.Namespace) -> int:
    settings_repo = SettingsRepository(db)
    settings = await settings_repo.get()
    rows = await FundingReportService(
        settings_repo,
        FundingStatisticsRepository(db),
        FundingSyncRepository(db),
    ).table_rows(
        window_days=args.window,
        sort=args.sort,
        direction="desc",
        limit=args.limit,
        exchange=_parse_optional_exchange(args.exchange),
    )
    for line in format_funding_report_lines(rows, quote_asset=settings.quote_asset):
        print(line)
    return 0


async def _funding_health(
    db: Database,
    registry: ExchangeAdapterRegistry | None,
    args: argparse.Namespace,
) -> int:
    try:
        futures_notional = _non_negative_decimal(args.futures_notional, "--futures-notional")
        exit_fees = _non_negative_decimal(args.exit_fees, "--exit-fees")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    computation = await FundingPersistenceService(
        StrategyRouteRepository(db),
        SettingsRepository(db),
        FundingEventRepository(db),
        FundingCurrentRepository(db),
        FundingStatisticsRepository(db),
        FeeScheduleRepository(db),
        registry,
    ).assess_route(
        args.route_id,
        futures_notional=futures_notional,
        estimated_future_exit_costs=exit_fees,
    )
    for line in format_funding_persistence_lines(computation):
        print(line)
    return 0


async def _sync_market(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
    args: argparse.Namespace,
) -> int:
    exchanges = None if args.all else _parse_exchange_filters(args.exchange)
    workflow = MarketWorkflowService(
        MarketDataService(registry, ExchangeInstrumentRepository(db), MarketQuoteRepository(db)),
        RouteMarketService(
            StrategyRouteRepository(db),
            MarketQuoteRepository(db),
            RouteMarketSnapshotRepository(db),
            settings,
        ),
    )
    result = await workflow.sync_and_rebuild(exchanges)
    for line in format_market_sync_lines(result):
        print(line)
    return 0 if result.failed == 0 else 1


async def _market_status(db: Database, settings: Settings) -> int:
    summary = await load_market_status(
        MarketQuoteRepository(db),
        RouteMarketSnapshotRepository(db),
        stale_seconds=settings.market_data_stale_seconds,
    )
    for line in format_market_status_lines(summary):
        print(line)
    return 0


async def _route_market(db: Database, settings: Settings, args: argparse.Namespace) -> int:
    if args.limit < 1:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    rows = await RouteMarketSnapshotRepository(db).list_route_market_rows(
        base_asset=args.symbol or None,
        limit=args.limit,
        sort=args.sort,
        stale_seconds=settings.market_data_stale_seconds,
    )
    for line in format_route_market_lines(rows):
        print(line)
    return 0


async def _analyze_route(
    db: Database,
    registry: ExchangeAdapterRegistry,
    args: argparse.Namespace,
) -> int:
    try:
        spot_budget = _positive_decimal(args.spot_budget, "--spot-budget")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.limit < 1:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    analysis = await OrderBookService(
        registry,
        StrategyRouteRepository(db),
    ).analyze_route(args.route_id, spot_budget=spot_budget, limit=args.limit)
    for line in format_order_book_analysis_lines(analysis):
        print(line)
    print("note: Preliminary execution preview - final hedge sizing is Stage 3.5.")
    return 0


async def _size_route(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
    args: argparse.Namespace,
) -> int:
    try:
        spot_budget = _positive_decimal(args.spot_budget, "--spot-budget")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.limit < 1:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    trading_settings = await SettingsRepository(db).get()
    execution_mode = (
        ExecutionMode(args.execution_mode)
        if args.execution_mode
        else trading_settings.default_execution_mode
    )
    computation = await HedgeSizingService(
        registry,
        StrategyRouteRepository(db),
        ExchangeInstrumentRepository(db),
        CapitalAllocationRepository(db),
        FeeScheduleRepository(db),
        settings,
    ).size_route(
        args.route_id,
        spot_budget=spot_budget,
        leverage=args.leverage,
        execution_mode=execution_mode,
        fee_deduction_asset=(
            FeeDeductionAsset(args.fee_deduction_asset)
            if args.fee_deduction_asset
            else None
        ),
        limit=args.limit,
    )
    for line in format_hedge_sizing_lines(computation):
        print(line)
    return 0


async def _economics(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
    args: argparse.Namespace,
) -> int:
    try:
        spot_budget = _positive_decimal(args.spot_budget, "--spot-budget")
        holding_days = _positive_decimal(args.days, "--days")
        adverse_basis_change = (
            _non_negative_decimal(args.adverse_basis_change, "--adverse-basis-change")
            if args.adverse_basis_change
            else None
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    trading_settings = await SettingsRepository(db).get()
    execution_mode = (
        ExecutionMode(args.execution_mode)
        if args.execution_mode
        else trading_settings.default_execution_mode
    )
    computation = await StrategyEconomicsService(
        registry,
        StrategyRouteRepository(db),
        ExchangeInstrumentRepository(db),
        CapitalAllocationRepository(db),
        FeeScheduleRepository(db),
        SettingsRepository(db),
        FundingStatisticsRepository(db),
        FundingSyncRepository(db),
        settings,
    ).calculate(
        args.route_id,
        spot_budget=spot_budget,
        leverage=args.leverage,
        holding_days=holding_days,
        funding_scenario=FundingScenario(args.funding_scenario.upper()),
        basis_scenario=BasisScenario(args.basis_scenario.upper()),
        execution_mode=execution_mode,
        fee_deduction_asset=(
            FeeDeductionAsset(args.fee_deduction_asset)
            if args.fee_deduction_asset
            else None
        ),
        adverse_basis_change_rate=adverse_basis_change,
    )
    for line in format_strategy_economics_lines(computation):
        print(line)
    return 0


def _funding_sync_service(
    db: Database,
    registry: ExchangeAdapterRegistry,
) -> MultiExchangeFundingSyncService:
    events = FundingEventRepository(db)
    current = FundingCurrentRepository(db)
    statistics = FundingStatisticsRepository(db)
    sync_state = FundingSyncRepository(db)
    return MultiExchangeFundingSyncService(sync_state, events, current, statistics, registry, db=db)


def _funding_observer_service(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
) -> FundingSettlementObservationService:
    sync_repo = FundingSyncRepository(db)
    current_repo = FundingCurrentRepository(db)
    return FundingSettlementObservationService(
        registry,
        sync_repo,
        current_repo,
        FundingSettlementObservationRepository(db),
        MultiExchangeFundingSyncService(
            sync_repo,
            FundingEventRepository(db),
            current_repo,
            FundingStatisticsRepository(db),
            registry,
            db=db,
        ),
        settings,
        db=db,
    )


def _candidate_discovery_service(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
) -> FundingCandidateDiscoveryService:
    sync_repo = FundingSyncRepository(db)
    current_repo = FundingCurrentRepository(db)
    statistics_repo = FundingStatisticsRepository(db)
    return FundingCandidateDiscoveryService(
        settings=settings,
        registry=registry,
        symbols=SymbolRepository(db),
        instruments=ExchangeInstrumentRepository(db),
        routes=StrategyRouteRepository(db),
        settings_repo=SettingsRepository(db),
        candidates=FundingCandidateRepository(
            db, current_stale_seconds=settings.current_funding_stale_seconds
        ),
        funding_sync=MultiExchangeFundingSyncService(
            sync_repo,
            FundingEventRepository(db),
            current_repo,
            statistics_repo,
            registry,
            db=db,
        ),
        funding_statistics=statistics_repo,
        funding_sync_repo=sync_repo,
        fee_schedules=FeeScheduleRepository(db),
        capital_allocations=CapitalAllocationRepository(db),
        route_markets=RouteMarketSnapshotRepository(db),
        db=db,
    )


def _opportunity_service(
    db: Database,
    registry: ExchangeAdapterRegistry,
    settings: Settings,
) -> OpportunityRankingService:
    return OpportunityRankingService(
        settings=settings,
        registry=registry,
        settings_repo=SettingsRepository(db),
        candidates=FundingCandidateRepository(
            db, current_stale_seconds=settings.current_funding_stale_seconds
        ),
        instruments=ExchangeInstrumentRepository(db),
        routes=StrategyRouteRepository(db),
        fee_schedules=FeeScheduleRepository(db),
        capital_allocations=CapitalAllocationRepository(db),
        market_quotes=MarketQuoteRepository(db),
        route_markets=RouteMarketSnapshotRepository(db),
        funding_statistics=FundingStatisticsRepository(db),
        funding_sync=FundingSyncRepository(db),
        opportunities=OpportunityRepository(
            db, current_stale_seconds=settings.current_funding_stale_seconds
        ),
        db=db,
        candidate_refresh=_candidate_discovery_service(db, registry, settings).refresh_saved,
    )


def _parse_symbol_list(raw_symbols: str) -> tuple[str, ...]:
    if not raw_symbols.strip():
        return ()
    return tuple(symbol.strip().upper() for symbol in raw_symbols.split(",") if symbol.strip())


def _parse_exchange_filters(raw_exchanges: list[str] | None) -> tuple[Exchange, ...]:
    if not raw_exchanges:
        return ()
    return tuple(Exchange(item.upper()) for item in raw_exchanges)


def _parse_funding_exchanges(args: argparse.Namespace) -> tuple[Exchange, ...]:
    if getattr(args, "all_exchanges", False):
        return tuple(Exchange)
    parsed = _parse_exchange_filters(getattr(args, "exchange", None))
    return parsed or (Exchange.BINANCE,)


def _parse_observer_exchanges(args: argparse.Namespace) -> tuple[Exchange, ...]:
    parsed = _parse_exchange_filters(getattr(args, "exchange", None))
    return parsed or tuple(Exchange)


def _parse_candidate_exchanges(args: argparse.Namespace) -> tuple[Exchange, ...]:
    parsed = _parse_exchange_filters(getattr(args, "exchange", None))
    return parsed or tuple(Exchange)


def _parse_optional_exchange(value: str | None) -> Exchange | None:
    if not value:
        return None
    return Exchange(value.upper())


def _positive_decimal(value: str, label: str) -> Decimal:
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be a decimal value") from exc
    if parsed <= 0:
        raise ValueError(f"{label} must be positive")
    return parsed


def _non_negative_decimal(value: str, label: str) -> Decimal:
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be a decimal value") from exc
    if parsed < 0:
        raise ValueError(f"{label} must be non-negative")
    return parsed


async def _status(
    db: Database,
    registry: ExchangeAdapterRegistry,
    client: BinancePublicClient,
) -> int:
    settings_repo = SettingsRepository(db)
    symbol_repo = SymbolRepository(db)
    trading_settings = await settings_repo.get()
    stats = await symbol_repo.dashboard_stats(trading_settings)
    exchange_stats = await ExchangeInstrumentRepository(db).dashboard_stats()
    fee_schedules = await FeeScheduleRepository(db).list_schedules()
    allocations = await CapitalAllocationRepository(db).list_allocations()
    opportunity_run = await OpportunityRepository(db).last_run()
    database_ok, spot_ok, futures_ok, bybit_ok = await asyncio.gather(
        db.health_check(),
        client.check_spot(),
        client.check_futures(),
        registry.get(Exchange.BYBIT).health_check(),
    )
    for line in format_status_lines(
        stats,
        trading_settings,
        database_ok,
        spot_ok,
        futures_ok,
        fee_schedules=fee_schedules,
        allocations=allocations,
    ):
        print(line)
    print(f"bybit_public: {'OK' if bybit_ok else 'ERROR'}")
    print("multi_exchange:")
    print(f"  enabled_exchanges: {exchange_stats.enabled_exchanges}")
    print(f"  assets: {exchange_stats.assets}")
    print(f"  active_exchange_instruments: {exchange_stats.active_exchange_instruments}")
    print(f"  eligible_routes: {exchange_stats.eligible_routes}")
    print(f"  binance_funding_instruments: {exchange_stats.binance_funding_instruments}")
    print(f"  bybit_funding_instruments: {exchange_stats.bybit_funding_instruments}")
    print(f"  execution_broker: {ExecutionBroker.TIGER.value}")
    print(f"  fee_schedules: {len(fee_schedules)}")
    print(f"  capital_allocations: {len(allocations)}")
    print("opportunity_ranking:")
    if opportunity_run is None:
        print("  last_run: never")
    else:
        print(f"  last_run: {opportunity_run.started_at.isoformat()}")
        print(f"  status: {opportunity_run.status}")
        print(f"  candidate_limit: {opportunity_run.candidate_limit}")
        print(f"  routes_analyzed: {opportunity_run.routes_analyzed}")
        print(f"  positive: {opportunity_run.opportunities_positive}")
        print(f"  negative: {opportunity_run.opportunities_negative}")
        print(f"  unavailable: {opportunity_run.unavailable}")
        print(f"  errors: {opportunity_run.error_count}")
        duration = opportunity_run.duration_seconds or Decimal("0")
        print(f"  duration_seconds: {format_decimal(duration)}")
    return 0 if database_ok and spot_ok and futures_ok and bybit_ok else 1


def format_status_lines(
    stats: DashboardStats,
    settings: TradingSettings,
    database_ok: bool,
    spot_ok: bool,
    futures_ok: bool,
    *,
    fee_schedules: tuple[FeeSchedule, ...] = (),
    allocations: tuple[ExchangeCapitalAllocation, ...] = (),
) -> list[str]:
    quote_asset = settings.quote_asset
    lines = [
        f"database: {'OK' if database_ok else 'ERROR'}",
        f"binance_spot: {'OK' if spot_ok else 'ERROR'}",
        f"binance_futures: {'OK' if futures_ok else 'ERROR'}",
        f"total_symbols: {stats.total_symbols}",
        f"eligible_symbols: {stats.eligible_symbols}",
        f"enabled_symbols: {stats.enabled_symbols}",
        f"rejected_symbols: {stats.rejected_symbols}",
        "capital:",
    ]
    if allocations:
        total = sum(
            (item.total_capital_usdt for item in allocations if item.enabled),
            Decimal("0"),
        )
        for exchange in (Exchange.BINANCE, Exchange.BYBIT):
            allocation = next((item for item in allocations if item.exchange == exchange), None)
            if allocation is None:
                continue
            lines.extend(
                [
                    f"  {exchange.value.lower()}_spot: "
                    f"{format_decimal(allocation.spot_capital_usdt)} {quote_asset}",
                    f"  {exchange.value.lower()}_futures_margin: "
                    f"{format_decimal(allocation.futures_capital_usdt)} {quote_asset}",
                    f"  {exchange.value.lower()}_total: "
                    f"{format_decimal(allocation.total_capital_usdt)} {quote_asset}",
                ]
            )
        lines.append(f"  total: {format_decimal(total)} {quote_asset}")
    else:
        lines.extend(
            [
                f"  total: {format_decimal(settings.total_capital)} {quote_asset}",
                f"  spot_capital: {format_decimal(settings.spot_budget)} {quote_asset}",
                "  futures_margin: "
                f"{format_decimal(settings.futures_margin_budget)} {quote_asset}",
            ]
        )
    lines.extend(
        [
            f"  leverage: {settings.futures_leverage}x",
            f"  futures_capacity: {format_decimal(settings.max_futures_notional)} {quote_asset}",
            "  max_hedged_notional: "
            f"{format_decimal(settings.max_hedged_notional)} {quote_asset}",
            "fees:",
        ]
    )
    if fee_schedules:
        for exchange in (Exchange.BINANCE, Exchange.BYBIT):
            for market_type in (MarketType.SPOT, MarketType.PERPETUAL):
                schedule = next(
                    (
                        item
                        for item in fee_schedules
                        if item.execution_broker == ExecutionBroker.TIGER
                        and item.exchange == exchange
                        and item.market_type == market_type
                    ),
                    None,
                )
                if schedule is None:
                    lines.append(f"  {exchange.value.lower()}_{market_type.value.lower()}: missing")
                    continue
                suffix = "review_required" if schedule.fee_review_required else "configured"
                key = f"{exchange.value.lower()}_{market_type.value.lower()}"
                lines.extend(
                    [
                        f"  {key}_maker: {format_decimal(schedule.effective_maker_fee * 100)}%",
                        f"  {key}_taker: {format_decimal(schedule.effective_taker_fee * 100)}%",
                        f"  {key}_status: {suffix}",
                    ]
                )
    else:
        lines.extend(
            [
                f"  spot_maker: {format_decimal(settings.effective_spot_maker_fee * 100)}%",
                f"  spot_taker: {format_decimal(settings.effective_spot_taker_fee * 100)}%",
                f"  futures_maker: {format_decimal(settings.effective_futures_maker_fee * 100)}%",
                f"  futures_taker: {format_decimal(settings.effective_futures_taker_fee * 100)}%",
            ]
        )
    lines.append(f"last_import: {stats.last_import_at or 'never'}")
    return lines


if __name__ == "__main__":
    raise SystemExit(main())
