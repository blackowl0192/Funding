-- Stage 5.1.1: exchange fee and capital model simplification.
--
-- This migration is intentionally non-destructive. Legacy columns such as
-- discount_rate, rebate_rate, available_capital_usdt, and reserve_usdt remain
-- in place for compatibility with older migrations and repositories.
--
-- Active application logic treats maker_base_fee/taker_base_fee as final
-- user-entered fees and ignores discount_rate in financial calculations.
-- The Settings UI save path writes discount_rate = 0 and fee_review_required = false
-- for all manually configured TIGER + exchange + market schedules.

SELECT 1;
