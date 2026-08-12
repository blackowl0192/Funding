# Stage 4.6 Summary

Stage 4.6 implements reliability fixes and compact promised-vs-realized funding observation
history. It does not start Stage 5 and does not add ranking or execution.

Key changes:

- Route market freshness is recalculated at read time against current UTC time.
- Russian Web labels are verified as UTF-8.
- `fee_review_required` fee schedules block Strategy Economics.
- Route discovery availability is separated from planning feasibility.
- Default execution mode is sourced from trading settings and defaults to `TAKER`.
- `funding_settlement_observations` stores one row per futures instrument and funding settlement.
- Observer CLI commands are available:
  - `python -m funding_terminal funding-observer-status`
  - `python -m funding_terminal funding-observer-once`
  - `python -m funding_terminal funding-observer`
- Manual DB backup script added: `backup_database.bat`.

