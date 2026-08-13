# Stage 5.1.2 UX Usability

Stage 5.1.2 is a web/operational usability cleanup before Stage 5.2. It does not add a trading
strategy, auto trading, opportunity scoring, or new financial formulas.

## Workflow

The user workflow is now:

1. Configure capital and fees.
2. Open `Монеты` and run `Обновить кандидатов`.
3. Review funding candidates.
4. Open `Маршруты` for Spot -> Perp routes tied to funding candidates.
5. Open a route detail page and manually check market data, sizing, economics, and hold/exit
   state.
6. If acceptable, execute manually through Tiger.

Manual universe import is removed from the web UI. The legacy `import-universe` CLI command remains
available for dev compatibility, but it is hidden from normal CLI help and is not part of the
production workflow.

## Pagination

Long web tables use server-side pagination with:

```text
DEFAULT_PAGE_SIZE = 50
```

Pagination uses count queries plus `LIMIT/OFFSET`. Sort and filter query parameters are preserved
in pagination links. Applied tables include candidates, funding analytics, route list, funding
events, and promised/realized funding observations.

## Display Formatting

Display formatting is centralized in `funding_terminal.web.formatting` and is presentation-only.
It does not modify Decimal calculations, stored values, funding formulas, sizing, basis, fees, or
economics.

Rules:

- ordinary Decimal values: up to 3 decimals without trailing zeros
- funding/fees/basis/spread rates: percent display with 4 decimals, more only for tiny non-zero
  values
- money: grouped USDT display, usually 2 decimals
- scores: up to 2 decimals
- quantities: up to 8 decimals
- duration days: fraction `<= 0.5` rounds down; fraction `> 0.5` rounds up

## UI Cleanup

- `Импорт` navigation and `/import` web page were removed.
- Availability matrix display was removed from frontend pages.
- Backend instrument availability and route generation logic remain unchanged.
- `Монеты` defaults to funding-eligible candidates. Rejected candidates are hidden by default and
  can be shown explicitly.
- `Маршруты` defaults to routes for funding-eligible candidates and shows `Предварительный
  приоритет`.
- `Предварительный приоритет` is not profitability and not Stage 5.2 opportunity scoring. It is a
  temporary ordering based on existing funding candidate score, market freshness, basis, and symbol
  tie-breakers.
- Settings are grouped by capital, exchange fees, execution, candidate filtering, and hold/exit
  thresholds.

## Limitations

- Stage 5.2 route opportunity score is intentionally not implemented.
- Full portfolio ranking is intentionally not implemented.
- Import database tables and migrations remain as historical/legacy data structures.
- Route detail remains a preview and manual decision support screen, not an execution interface.
