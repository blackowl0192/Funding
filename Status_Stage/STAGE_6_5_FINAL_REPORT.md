# Stage 6.5 — Trade Registration

Дата отчёта: 01.12.2026, Europe/Chisinau. Машинные timestamps ниже — UTC.
Проект: `D:\FUNDING\app`. Базовый HEAD: `3699663`.

## 1. Результат и граница

Stage 6.5 реализован и проверен **на отдельной verification-БД**. Stage 6.6 не начат.
Рабочая БД остаётся на миграции **015**, регистрация в ней явно недоступна до отдельного разрешения владельца на 016. Новые таблицы сделок в рабочей БД отсутствуют.
Никаких ордеров, Tiger/private API, account-funding ledger, Telegram, автоматического мониторинга, портфеля или механизма закрытия не добавлено. Commit/push не выполнялись.

Основной Web работает на http://127.0.0.1:8000, PID **18684**. Штатный Collector запущен по отдельному подтверждению пользователя, PID **24944**, расписание не менялось.
Временный Web :18065 и отдельный headless Chrome после проверок остановлены; тестовые данные и материалы сохранены.

**Подтверждённый эксплуатационный инцидент:** финальный `/ready=503`, Collector running, metadata PARTIAL. Ошибка адаптеров: `BINANCE: Binance spot exchangeInfo is unavailable.; BYBIT: Bybit spot instruments-info is unavailable.`.
Последний успешный metadata sync: 2026-11-30T16:19:52.983203+00:00; следующий штатный запуск в снимке: 2026-12-01T13:50:33.361616+00:00.
Причина недоступности/ошибки разбора этих ответов в Stage 6.5 не диагностировалась. Freshness-защита не ослаблялась и состояние не маскировалось как healthy. Это отдельно от успешной регистрации на тестовой БД.

## 2. Пользовательский сценарий

1. Существующие Монеты/ТОП → монета → бюджет/маршрут → Stage 6.3 sizing и Stage 6.4 Economics.
2. «Сохранить первоначальный прогноз» или «Сделка открыта» сохраняет серверный immutable snapshot и открывает форму. Это **не регистрация позиции**.
3. Количества/цены/капитал предварительно заполнены; оплаченные комиссии и времена исполнения не выдумываются. Расчётные комиссии доступны отдельно в исходном прогнозе.
4. Пользователь вводит фактические LONG Spot / SHORT Futures, комиссии, UTC offset, капитал/резерв и выполняет проверку.
5. Сервер показывает расчёт/факт/отклонение, качество хеджа и новую экономику. Только отдельное подтверждение сохраняет сделку транзакцией и делает 303 на «Активная сделка».
6. Исправления требуют причины, подтверждения и актуальной revision. Дополнение первоначально отсутствующей/частично исполненной ноги имеет отдельный `change_kind=COMPLETE_INITIAL_EXECUTION`; оно не может менять уже завершённую ногу или уменьшать ранее открытый объём.
7. Устаревший прогноз, превышение бюджета и реальный высокий mismatch не скрывают существующую экспозицию. Показываются предупреждения; высокий mismatch → INCOMPLETE по прямому подтверждению пользователя.

## 3. Файлы Stage 6.5

Созданы:
- `migrations/016_trade_registration.sql`.
- `src/funding_terminal/domain/trade_registration.py`.
- `src/funding_terminal/repositories/trade_repository.py`.
- `src/funding_terminal/services/trade_registration_service.py`.
- `src/funding_terminal/web/trade_registration.py`.
- `web/templates/trade_registration.html`, `registration_error.html`, `partials/saved_forecast.html`, `partials/registered_economics.html` внутри `src/funding_terminal`.
- `tests/test_trade_registration.py`, `test_trade_registration_postgres.py`, `test_trade_registration_web.py`.
- `Status_Stage/STAGE_6_5_WORK_PLAN.txt` и этот отчёт.

Изменены непосредственно для Stage 6.5:
- `db/migrations.py`: точечная совместимость runtime с 015 при ожидающей 016; проверка остальных старых/неизвестных версий остаётся строгой.
- `domain/hedge_sizing.py`: вынесен общий `hedge_mismatch`, формула не изменена.
- `domain/strategy_economics.py`: необязательный `spot_scenario_price` для разделения фактического cash anchor и сценарной Spot-цены; старый default сохранён.
- `domain/trade_economics.py`: существующие projections/payback/forecasts выделены в общие helpers для planned и actual inputs, без второго PnL-движка.
- `web/routes.py`, `web/static/app.js`, `web/static/styles.css`, `templates/coin.html`, `templates/active_trade.html`, `partials/trade_result.html`: регистрация, correction/confirmation, локальное время и responsive display.
- `tests/test_migrations.py`, `tests/test_schema_compatibility.py`, `tests/test_simple_trading_web.py`: связанные новые контракты.
- `README.md`: актуальный flow и предупреждение о rollout миграции.

Вспомогательные относительные source-пути относятся к `src/funding_terminal/`.
Старые незакоммиченные Stage 6.1–6.4 сохранены. Как предварительное документирование восстановлен отсутствовавший `STAGE_6_4_FINAL_REPORT.md` из уже сохранённых результатов, без повторного Stage 6.4 live sweep.
Диагностические скрипты/JSON/PNG в ignored `runtime/` не являются production-модулями. Новых зависимостей нет.

## 4. Domain, сервисы и переиспользование

- `ActualFee`: исходная сумма/валюта, nullable USDT equivalent, курс/источник/время. USDT=1 по определению, не внешний FX lookup.
- `ActualLeg`: gross/net/base quantity, optional native contracts, actual average/total, actual margin/leverage/mode, отдельное время/ID ордера и ручная liquidation price.
- `ExecutionFacts`: две optional ноги, общий бюджет, резерв на четырёх счетах, причина/комментарий.
- `ForecastSnapshot`: полный серверный TradeEconomicsResult с schema version, route/instrument IDs, датой/financial revision.
- `HedgeAssessment`, `ActualEconomics`, `RegistrationAnalysis`, `TradeRecord`: typed результат для UI/repository и следующего этапа.
- `TradeRegistrationService`: читает только сохранённые данные конкретного Futures ID и fee schedules; не имеет registry/HTTP клиента, не запускает sizing, TOP, discovery или книги.
- `TradeRepository`: immutable drafts, atomic create/correct, idempotency, single unfinished getter и append-only audit.

Переиспользованы Stage 6.3 DTO/ContractUnits/OpeningBudget, Stage 6.4 `funding_projections/project_forecasts/project_payback`, `calculate_scenario` Strategy Economics, общий Hedge Mismatch, FundingCurrent/Events/StableFunding repositories и realized daily aggregation, fee selection по реальному StrategyRoute, Database transactions и SQL migration runner.
Полный финансовый результат не рассчитывается в JavaScript. Новый JS занимается локальными датами/offset и отключает старое подтверждение при изменении фактов.

## 5. Новая миграция и хранение

Следующий свободный номер был **016**. Миграции 001–015 не изменялись.
Четыре таблицы используются уже сейчас; четвёртая необходима для долговечного прогноза **до** регистрации, без выдуманного DRAFT-статуса у реально открытой сделки.

| Таблица | Назначение и основные поля |
|---|---|
| trade_forecasts | UUID; schema_version=1; symbol/route/Spot/Futures FK IDs; asset; calculated/expires/saved timestamps; configuration_revision; полный JSONB snapshot и payload_hash |
| trades | BIGSERIAL ID; unique forecast/request IDs и request_hash; canonical symbol/route; ACTIVE/INCOMPLETE/CLOSED; typed budget/reserve/used_capital/basis/delta/mismatch/tolerance; reserve allocation JSONB; opened/hedge_completed/registered timestamps; facts/analysis JSONB; reason/comment/revision/updated_at |
| trade_legs | trade/exchange/instrument IDs; SPOT LONG или PERPETUAL SHORT; quantity/net/contracts; entry price/notional/margin/leverage/mode; исходная fee/currency/fee_usdt/FX source/time; opened_at; optional liquidation/order ID; execution_complete |
| trade_events | trade/request ID; REGISTERED/CORRECTED, occurred_at; before/after JSONB, comment и change_kind в new_values |

Деньги/количества — NUMERIC(38,18), leverage NUMERIC(20,8); расчёты — Decimal. JSONB финансовые значения сериализуются строками, не float.
Контракт чтения: TradeRecord восстанавливается из actual_snapshot/analysis_snapshot и immutable forecast; типизированные trades/trade_legs колонки записываются как согласованное SQL-представление той же модели в одной транзакции. Все изменения должны идти через repository: частичные ручные UPDATE только колонок могут развести представления и не поддерживаются. При будущей смене facts/analysis DTO нужен совместимый reader; отдельный автоперенос таких JSON не реализован.
CHECK constraints проверяют положительные количества/цены/капитал, направления, статусы и net≤gross. Unknown fee/USDT value хранится NULL, не 0.
Индексы: unique forecast/request/leg keys, `uq_trades_single_unfinished ON trades((TRUE)) WHERE status IN ('ACTIVE','INCOMPLETE')`, events по trade/time/id и forecasts по saved_at.
FK торговой истории используют **ON DELETE RESTRICT**, включая инструменты/биржи/route/symbol. Деактивация инструмента не меняет историю.
Триггеры запрещают UPDATE/DELETE snapshots и audit, а также замену route/asset/forecast/registration identity у trades. Полноценного close endpoint нет.

Миграция применена **только** к `funding_terminal_verify_20261130_211304_22fd85`.
Проверенный backup: `D:\FUNDING\app\exports\backups\funding_terminal_20261130_211304_22fd85.backup`; существующий verify-backup механизм экспортировал консистентный snapshot, восстановил новую БД и сравнил таблицы/versions.
После 016 все количества строк существующих таблиц совпали; schema_migrations увеличилась 15→16. В частности, funding_events 367413→367413, symbols 1191→1191, exchange_instruments 5845→5845.
Хэши финансовых настроек совпали. Перед будущим rollout на рабочую БД нужен **новый проверенный backup** и отдельное разрешение, не автоматическое применение при запуске.

## 6. Транзакции, одна сделка, исправления

Создание trades + всех legs + REGISTERED event выполняется одной транзакцией. Ошибка любой ноги откатывает весь блок; сохранённый предварительный forecast остаётся отдельной корректной записью.
Advisory transaction lock сериализует регистрацию/изменения; partial unique index дополнительно защищает между процессами и при обходе серверного lock.
Повторный request UUID с теми же facts/reason/change kind возвращает ту же запись, без второго события. Другие данные с тем же ключом отклоняются.
Нельзя заменить активную сделку другой; приложение явно не может параллельно вести другую уже открытую реальную позицию.
Исправления проверяют expected_revision под row lock. История содержит прежние/новые факты и рассчитанные показатели, не меняя original forecast.
CORRECTION означает исправление/восполнение ранее ошибочно введённых данных; COMPLETE_INITIAL_EXECUTION — окончание первоначально отсутствующей/незавершённой ноги, с запретом изменения завершённых ног.
Увеличение/уменьшение/частичное закрытие уже исполненной позиции не реализовано. Объём на бирже не проверяется автоматически: подтверждение пользователя — источник факта.

## 7. Хедж, капитал, комиссии и cash reconciliation

Hedge delta = net Spot quantity − Futures base quantity.
Mismatch = abs(delta)/net Spot при net Spot>0; Spot отсутствует → ratio недоступен, а SHORT exposure показывается явно.
Применяется прежний `Settings.max_hedge_mismatch_rate=0.001` (0.1%), не новый финансовый порог.
Ориентировочная незахеджированная стоимость = abs(delta) × фактическая входная цена; это **не свежая mark price**.
ACTIVE требует завершённых ног, достаточных фактических данных и MATCHED; остальные случаи INCOMPLETE. Trade status не является гарантией прибыли/защиты от ликвидации.
Ручная actual economics для уже открытой рискованной позиции не подделывает FEASIBLE sizing: она лишь моделирует известную экспозицию с предупреждениями. Planned sizing gates Stage 3.5/4 сохранены.

Used capital = **фактический gross Spot cost + фактически выделенная Futures margin**, не Futures notional. Reserve/paid cash fees отдельно. ROI budget использует весь бюджет.
Резерв вводится по Binance Spot/Futures и Bybit Spot/Futures; сумма четырёх allocations должна точно совпасть с reserve.
Превышение фактического бюджета даёт предупреждение, но не запрещает учёт уже открытых позиций.
Average × quantity сверяется с введённым total: допустима quote-rounding погрешность max(0.01 USDT, 0.000001 × expected total). Точный введённый total используется в cash anchors, а не молча заменяется произведением.

Фактически уплаченные entry fees не заменяются расчётными schedules. Для BASE Spot fee net=gross−fee в монетах; дополнительного USDT cash debit нет.
Для сверки cash flow эффективный Spot PnL anchor = (actual gross cost − BASE fee USDT value)/net quantity, а сценарная Spot-цена отдельно равна raw actual average × заданное изменение. После единственного вычитания entry fee это точно даёт net coins × exit price − gross purchase cost.
Futures cash anchor = actual notional/base quantity. Это сохраняет денежный total при округлённом среднем.
USDT fees имеют известную единицу 1; для BNB/base/другой валюты сохраняются исходные amount/currency и только явно заданная достоверная оценка с source/time. Без неё USDT value неизвестна, полная экономика недоступна.
Удаление ранее известной суммы очищает старую FX-оценку; пустая комиссия не превращается ни в 0, ни в ошибку из-за оставшегося курса.
Ввод отрицательных fee/rebate, nonfinite или технически чрезмерных чисел не поддерживается/отклоняется; это технические границы, не второй hedge threshold.

Exit fee schedules выбираются тем же `execution_broker + exchange + market_type` из snapshot route; для текущих маршрутов это TIGER/BINANCE/BYBIT, но TIGER внутри lookup не подставляется.
Нет schedule или он не подтверждён → нет полной денежной экономики, никакой случайный профиль/ноль не подставляется.
Exit fees остаются оценкой выбранного Maker/Taker режима. Maker не означает гарантированного будущего исполнения.

## 8. Funding, PnL и время

Nf — **фактический Futures notional**, не margin/общий капитал. Положительный FR даёт SHORT доход; отрицательный — расход.
CURRENT payment = Nf × current rate, current daily = Nf × rate × 24/interval. Число будущих выплат дискретное по next funding/current interval.
HISTORICAL = Nf × mean_daily_14d × days; среднее берётся из завершённых UTC-дней realized funding_events, а не mean_per_event × новый interval.
CONSERVATIVE уменьшает только положительное historical mean выбранным коэффициентом; отрицательные потери не уменьшаются.
Net = funding + Spot PnL + SHORT Futures PnL − четыре комиссии. Spread/slippage не вычитаются второй раз из actual fills/VWAP. Entry basis не добавляется отдельной гарантированной прибылью.
Fee BE = total fees/daily funding, payments = exact ceil(fees/income per payment), при положительном доходе; дата по текущему следующему settlement. Historical counts — эквиваленты расписания, не состоявшиеся выплаты.
Прогнозы 1/3/7/14/30/custom и три basis scenarios используют общий Stage 6.4 engine. Outer projection/forecast.kind определяет CURRENT/HISTORICAL/CONSERVATIVE; вложенный legacy funding_scenario=BASE уже получает подготовленные rates.
Future Spot default равен фактической входной цене; basis процентный F/S−1. Cash anchors и raw scenario price намеренно разделены.

Хранятся Spot/Futures opened_at отдельно. opened_at сделки=min времен ног; hedge_completed_at=max времен завершённых MATCHED ног; registered_at — отдельный DB timestamp.
Прогнозные выплаты допускаются только после evaluation и actual Futures opened_at, не даты регистрации/завершения Spot. Выплаты до evaluation не восстанавливаются по сегодняшней ставке и не выдаются как 0 фактически начисленного дохода.
UI использует локальное время браузера и явные UTC offsets; сервер/БД UTC. Future execution dates отклоняются. Отдельная liquidation price вводится пользователем, приблизительно не вычисляется.

## 9. Проверяемый числовой пример

Абстрактный тест, не рыночная рекомендация: Spot gross=net=10 монет, average=100 USDT, cost=1000 USDT; Futures SHORT=10, average=101 USDT, Nf=1010 USDT, margin=505 USDT, leverage=2; budget=2000 USDT.
Плановая Spot fee=0.50 USDT, фактическая=0.65 USDT; Futures entry fee=0.65 USDT. Closing fee rates Spot=0.001, Futures=0.0005. Current FR=0.0003 за 8h, next через 2h, выход с теми же ценами.
- Entry fees=0.65+0.65=1.30 USDT, не 0.50+0.65.
- Exit fees=10×100×0.001 + 10×101×0.0005=1+0.505=1.505 USDT.
- Total fees=2.805 USDT; used capital=1000+505=1505 USDT, не 2010.
- Funding/payment=1010×0.0003=0.303 USDT; daily=0.909 USDT.
- 7d: 21 выплат, funding=6.363 USDT; basis PnL=0; net=3.558 USDT.
- ROI budget=3.558/2000=0.1779%; ROI used=3.558/1505≈0.236412%.
- Continuous BE=2.805/0.909≈3.08581d; ceil(2.805/0.303)=10 выплат; ожидаемая дата через 2+9×8=74h. Расчёт от margin дал бы вдвое меньший income и был бы ошибкой.

BASE fee пример: gross=10, fee=0.01 монеты, net=9.99; при цене 100 это 1 USDT оценки, не дополнительный USDT-платёж. Matching Futures=9.99 даёт delta=0; Futures=10 дал бы delta=−0.01 и SHORT остаток. Тесты сверяют полное cash+inventory равенство и Spot ±20%, не только величину вычтенной fee.

## 10. Фактический smoke

Рыночные данные публичные, **исполнение синтетическое, только в тестовой БД**. Никаких реальных fills/балансов/комиссий аккаунта этот пример не подтверждает.
В браузере выбран ALPINE из имеющегося ТОП, budget=1000, Binance Spot → Bybit Perp, FI=4955, leverage=1, reserve=100. Для paper sizing явно подтверждались cross-asset identity и Bybit Non-VIP hold rate 0.00055; глобальные настройки не менялись.
Снимок расчёта: 2026-11-30T21:59:31.165648+00:00; сохранён 2026-11-30T21:59:31.267168+00:00; actual projection после исправления: 2026-11-30T21:59:34.296007+00:00. После перезапуска эти значения не пересчитаны по сегодняшнему рынку.

| Параметр | Факт тестовой записи |
|---|---:|
| Spot average / Futures average, USDT | 0.24644 / 0.24146505 |
| Spot net / Futures base quantity | 1852.5 / 1852.5 ALPINE |
| Spot cost / Futures notional, USDT | 456.5301 / 447.31400512 |
| Actual margin / used capital, USDT | 447.31400512 / 903.84410512 |
| Actual entry basis | -2.01872667% |
| Actual Spot / Futures entry fee, USDT | 0.75 / 0.65 |
| Estimated Spot / Futures exit fee, USDT | 0.29674456 / 0.3354855 |
| Total fees, USDT | 2.03223007 |
| Hedge delta / quality / trade status | 0 / MATCHED / ACTIVE |

Первая оплаченная Spot fee была 0.65 USDT, затем исправлена на 0.75; в audit два события, revision=2. Цены/количество отличаются от первоначального расчёта.
Фактический used capital+paid cash fees+reserve=1005.24410512 USDT > budget1000: запись разрешена с предупреждением, без скрытия позиции.
Исходный current FR=0.001154840000000000 доли за 4.00000000h, source BYBIT FI4955; next=2026-12-01T00:00:00+00:00. Это **снимок 30 ноября**, не текущая ставка на дату отчёта.

| Сценарий | Daily rate, % | USDT/payment | USDT/day | BE payments | BE days |
|---|---:|---:|---:|---:|---:|
| CURRENT | 0.692904 | 0.51657611 | 3.09945663 | 4 | 0.65567301 |
| HISTORICAL | 0.33044829 | 0.24635691 | 1.47814146 | 9 | 1.37485493 |
| CONSERVATIVE | 0.16522414 | 0.12317846 | 0.73907073 | 17 | 2.74970985 |

| 7d, unchanged basis | Funding USDT | Net USDT | ROI budget, % | ROI used, % |
|---|---:|---:|---:|---:|
| CURRENT | 21.69619644 | 19.66396636 | 1.96639664 | 2.1755927 |
| HISTORICAL | 10.34699023 | 8.31476016 | 0.83147602 | 0.919933 |
| CONSERVATIVE | 5.17349512 | 3.14126504 | 0.3141265 | 0.34754501 |

Исторический 7d сценарий по базису (точные сохранённые Decimal):
| Basis | PnL USDT | Net USDT |
|---|---:|---:|
| CONVERGENCE | -9.216094879999999999999999995 | -0.908246788247334399999999995 |
| UNCHANGED | -4.99999999999999999500E-9 | 8.314760157908915600000000000 |
| ADVERSE | -2.282650504999999999999999995 | 6.030397670033915600000000005 |

Отрицательный entry basis в этом примере делает convergence **убыточным**. Остаток порядка 5e−9 USDT в unchanged связан с округлённым введённым quote total, а не spread income.

API для адресного подготовки fixture ALPINE: {"BYBIT /v5/market/tickers":1,"BYBIT /v5/market/instruments-info":1,"BYBIT /v5/market/funding/history":1}, incremental history received=5, inserted=1, pages=1, backfill=false. Это 3 публичных запроса, только один FI; не массовое discovery.
Начальный калькулятор использовал сохранённые метрики `[["BINANCE /api/v3/depth",1],["BYBIT /v5/market/orderbook",1]]`. Actual registration/preview/GET не обращаются к биржам и не загружают книги. Отдельно штатный Collector выполняет прежние фоновые задачи, его запросы не входят в request-local метрику калькулятора.

## 11. Восстановление и тестовые данные

Trade ID=30, forecast UUID=1a4b9400-54c2-4e85-a311-ba15371f9678, status=ACTIVE, revision=2.
После реального перезапуска временного Web запись загружена из PostgreSQL, без browser/RAM state и без нового market calculation. Хэши считаются от UTF-8 результата domain.snapshot_json: sort_keys, ensure_ascii, Decimal-строки и UTC ISO timestamps; это семантически канонизированный DTO, не бинарный hash PostgreSQL JSONB.
Original snapshot SHA256 **ec1d21c556b28d6f71a8741d27f0a81ab2c0120fc0852d76476a8211778b6d99** и полный TradeRecord SHA256 **8d3ac83b33206c3694ddc058beefdb1373de7413253fd49b7d80db242dc2c4c1** до/после совпали.
Повторные UI/SQL tests не заменяли исходный forecast. Unsaved preview после рестарта требуется сформировать повторно; durable forecast/зарегистрированная сделка остаются.

В verification-БД после всех проверок: forecasts=9, trades=5, legs=10, events=6; незавершённая ровно 1.
Четыре CLOSED — синтетические concurrency fixtures; CLOSED проставлялся только тестовым SQL, не реализованным механизмом закрытия. Для финального suite наша UI-фикстура временно исключалась из singleton-набора и восстанавливалась с тем же полным хэшем. Ничего не удалялось.
В рабочей БД новых trade-таблиц/тестовых позиций нет. Funding events выросли 367413→367701 из-за штатного сбора, не чистки/пересоздания.

Хэши рабочей финансовой конфигурации совпали с baseline:
```json
{
  "trading_settings": "efe1aec56ee25241870dc550a4faaddf415fdd37a4d0938e18b5c06028908e60",
  "exchange_fee_schedules": "4f7ffae5cb7425d80fc9751c9207d754519d0aff2805395f816bbf09d2116b83",
  "exchange_capital_allocations": "ccddbd7b0457ee4517f87cf2a0bbf05acf4204b4c1e64ee6c3414b77b8a712ff"
}
```

## 12. Проверки и UI

| Проверка | Результат |
|---|---|
| Финальный pytest | **605 passed**, 1 существующий Starlette/httpx deprecation warning, **14.07s** |
| ruff check . | All checks passed |
| mypy src | Success: 82 source files |
| git diff --check | exit 0; использован временный -c core.safecrlf=false без изменения git config |
| Migration | только отдельная verification DB; старые counts/финансовые hashes сохранены |
| PostgreSQL concurrency | два независимых соединения: один success, один conflict; DB unique constraint отдельно подтверждён без серверного lock |
| Atomicity | реальная CHECK-ошибка при сохранении Futures leg откатывает trades/legs/event; durable forecast остаётся |
| Immutable/history | запрещены snapshot/audit updates и route replacement; deactivation не ломает сохранённую сделку |
| Fees | actual .50→.65; BASE 10−.01=9.99; BNB amount/rate/source/time/USDT; unknown fee не 0; clearing old FX regression |
| Source/time | wrong Futures source скрывается, времена ног отдельные, future dates rejected, stale прогноз допускает запись |
| Full flow | save forecast → actual preview → confirm → active → correction → real Web restart → exact restore |
| Browser | Chrome headless/CDP, без установки зависимостей; desktop1440×960 и mobile390×844 |
| Layout/JS | просмотрены PNG; нет document overflow, таблицы прокручиваются внутри; resumed JS/app HTTP errors=0, timezone roundtrip=true |
| Confirmation | изменение данных отключает старое подтверждение; unknown fee preview=INCOMPLETE/полная экономика unavailable, без сохранения |
| Main HTTP | /live, /, /active-trade, /symbols, /funding, /routes, /routes/173, /settings =200; /ready=503 из-за metadata incident, не HTTP500 |

Первый полный browser flow обнаружил конфликт очищенной fee с прежним FX rate; он исправлен, добавлен regression test, повторный desktop/mobile preview прошёл. Также сообщение stale-прогноза до commit не заявляет, что новая сделка уже сохранена.
Сначала были промежуточные 603/604 full passes; указан финальный результат **после** последнего исправления. Native browser connector оказался недоступен, использован отдельный стандартный Chrome CDP test profile, обычные пользовательские вкладки не затрагивались.
OS/Windows restart, закрытие реального браузера пользователя, приватная сверка fills и реальные торговые операции не выполнялись. Восстановление после Web process restart и нового repository/ASGI app проверено фактически.

## 13. Ограничения и предположения

- Эксплуатационный metadata incident описан в начале: требуется восстановить успешный штатный сбор до новых исполнимых sizing-инструкций; не отключать freshness ради наполнения списка.
- Профили Tiger и четыре баланса остаются ручными сохранёнными значениями. Старый review=false не является новым подтверждением реального аккаунта; пользовательские фактические балансы/конечные комиссии в этой работе не верифицировались.
- Facts/FX/liquidation price — заявления пользователя. Нет private order/fill reconciliation, automatic FX pricing, borrow, collateral/maintenance tiers или liquidation model.
- Fee schedules при preview могут отличаться от исходного snapshot; actual projected economics фиксируется на своём evaluated_at/revision и не обновляется при каждом GET. Изменение рынка/fees после preview не превращает эти числа в текущий гарантированный результат; повторить preview для новой оценки.
- Actual exit — ценовой сценарий, не свежий executable VWAP. Используется сохранённый Spot step для sellable quantity/dust; будущие фильтры, ликвидность, Maker fills не гарантируются.
- Funding forecast entry-notional approximation: будущий mark notional/rate/интервал изменятся. Public realized funding_events — история ставок биржи, **не account payouts**.
- Исторический payback использует суточные realized sums; эквивалентные payment counts/даты зависят от текущего расписания.
- Timestamps агрегированной ноги вводятся вручную; не хранится полноценная последовательность всех exchange fills/изменений количества между settlement. Для частичного исполнения на следующем этапе нельзя механически считать весь конечный notional участвовавшим в более ранних выплатах.
- Допускаются только собственный LONG Spot + USDT-linear SHORT маршрута с подтверждёнными units; unknown multipliers/alias как в Stage6.3 не угадываются.
- Отрицательные rebates/fees и чрезмерные/неfinite inputs не поддерживаются, нельзя заменять их нулём. Cash-flow/quote rounding tolerance явно указан выше.
- Несохранённый калькулятор/preview RAM token может потеряться при рестарте/вытеснении (лимит64). Durable snapshot нужно сохранить заранее. Утерянный первоначальный прогноз приложение не восстанавливает; новый расчёт имеет настоящий новый timestamp, его нельзя считать прогнозом до исполнения.
- Изменение валютного/сетевого окружения, остановка Windows/Collector и фактическое исполнение/закрытие в Tiger остаются вне автоматической проверки.
- CLOSED подготовлен только как значение schema/domain. Пока нет закрытия, вручную закрытая на бирже позиция сама не освобождает singleton в приложении. Не удалять history для обхода этого ограничения.
- Сохранённые verification DB/backup/runtime diagnostics занимают место; автоматическая очистка намеренно не добавлена. Приложение остаётся локальным single-user инструментом, не публичным authenticated сервисом.

## 14. Передача следующему этапу и остановка

`TradeRepository.get_unfinished()` отдаёт единственную ACTIVE/INCOMPLETE запись: Trade ID, canonical asset и native IDs, actual quantities/prices/times/fees, margin/leverage/mode, reserve allocations, hedge/basis/used capital, liquidation price, immutable original forecast и сохранённые estimated exit fees/projections.
Нет новой Collector job, trade funding-payment table, мониторингового статуса «работает», фиктивного накопленного funding или auto orders. На Active Trade явно написано, что мониторинг будет подключён на Stage 6.6; actual accumulated funding — «не проверен».
Stage 6.5 завершён на тестовой БД. **Остановка перед Stage 6.6.** Ввод регистрации в рабочую БД требует отдельного согласования 016 и нового проверенного backup.

## 15. Git и диагностические материалы

Весь worktree содержит предыдущие Stage 6.1–6.4 и текущий 6.5; diff не является isolated Stage6.5 patch. Ничего не staged/committed/pushed.
`git diff --stat` не включает новые untracked source/templates/tests/отчёты:
```text
.env.example                                       |   2 +
 README.md                                          |  59 +++-
 src/funding_terminal/config.py                     |   1 +
 src/funding_terminal/db/migrations.py              |  15 +-
 src/funding_terminal/domain/hedge_sizing.py        |  18 +-
 src/funding_terminal/domain/routes.py              |   2 +
 src/funding_terminal/domain/strategy_economics.py  | 121 ++++++-
 src/funding_terminal/exchange/binance/client.py    |   3 +
 src/funding_terminal/exchange/bybit/client.py      |   3 +
 .../repositories/exchange_repository.py            |   3 +
 src/funding_terminal/services/collector_service.py |  14 +-
 .../services/hedge_sizing_service.py               |  26 +-
 src/funding_terminal/services/market_service.py    |  19 +-
 src/funding_terminal/services/readiness_service.py |  12 +-
 .../services/strategy_economics_service.py         |  49 ++-
 src/funding_terminal/web/routes.py                 | 365 ++++++++++++++++++++-
 src/funding_terminal/web/static/app.js             | 257 ++++++++++++++-
 src/funding_terminal/web/static/styles.css         | 186 ++++++++++-
 src/funding_terminal/web/templates/base.html       |  27 +-
 .../web/templates/partials/settings_form.html      |  38 +--
 tests/test_migrations.py                           |   2 +
 tests/test_schema_compatibility.py                 |  16 +
 tests/test_web_routes.py                           |   8 +-
 23 files changed, 1172 insertions(+), 74 deletions(-)
```

`git status --short` перед созданием этого отчёта (после сохранения сам отчёт добавится как untracked):
```text
M .env.example
 M README.md
 M src/funding_terminal/config.py
 M src/funding_terminal/db/migrations.py
 M src/funding_terminal/domain/hedge_sizing.py
 M src/funding_terminal/domain/routes.py
 M src/funding_terminal/domain/strategy_economics.py
 M src/funding_terminal/exchange/binance/client.py
 M src/funding_terminal/exchange/bybit/client.py
 M src/funding_terminal/repositories/exchange_repository.py
 M src/funding_terminal/services/collector_service.py
 M src/funding_terminal/services/hedge_sizing_service.py
 M src/funding_terminal/services/market_service.py
 M src/funding_terminal/services/readiness_service.py
 M src/funding_terminal/services/strategy_economics_service.py
 M src/funding_terminal/web/routes.py
 M src/funding_terminal/web/static/app.js
 M src/funding_terminal/web/static/styles.css
 M src/funding_terminal/web/templates/base.html
 M src/funding_terminal/web/templates/partials/settings_form.html
 M tests/test_migrations.py
 M tests/test_schema_compatibility.py
 M tests/test_web_routes.py
?? Status_Stage/STAGE_6_1_FINAL_REPORT.md
?? Status_Stage/STAGE_6_1_WORK_PLAN.txt
?? Status_Stage/STAGE_6_2_FINAL_REPORT.md
?? Status_Stage/STAGE_6_2_WORK_PLAN.txt
?? Status_Stage/STAGE_6_3_FINAL_REPORT.md
?? Status_Stage/STAGE_6_3_WORK_PLAN.txt
?? Status_Stage/STAGE_6_4_FINAL_REPORT.md
?? Status_Stage/STAGE_6_4_WORK_PLAN.txt
?? Status_Stage/STAGE_6_5_WORK_PLAN.txt
?? migrations/016_trade_registration.sql
?? src/funding_terminal/domain/stable_funding.py
?? src/funding_terminal/domain/trade_calculator.py
?? src/funding_terminal/domain/trade_economics.py
?? src/funding_terminal/domain/trade_registration.py
?? src/funding_terminal/exchange/request_metrics.py
?? src/funding_terminal/repositories/stable_funding_repository.py
?? src/funding_terminal/repositories/trade_repository.py
?? src/funding_terminal/services/stable_funding_refresh_service.py
?? src/funding_terminal/services/stable_funding_service.py
?? src/funding_terminal/services/trade_budget_service.py
?? src/funding_terminal/services/trade_calculator_service.py
?? src/funding_terminal/services/trade_registration_service.py
?? src/funding_terminal/web/simple_trading.py
?? src/funding_terminal/web/stable_scanner.py
?? src/funding_terminal/web/static/LICENSE-LUCIDE.txt
?? src/funding_terminal/web/static/lucide.svg
?? src/funding_terminal/web/templates/active_trade.html
?? src/funding_terminal/web/templates/calculation_error.html
?? src/funding_terminal/web/templates/coin.html
?? src/funding_terminal/web/templates/coins.html
?? src/funding_terminal/web/templates/partials/calculator_accounts.html
?? src/funding_terminal/web/templates/partials/calculator_form.html
?? src/funding_terminal/web/templates/partials/calculator_selection.html
?? src/funding_terminal/web/templates/partials/calculator_spot.html
?? src/funding_terminal/web/templates/partials/coin_funding.html
?? src/funding_terminal/web/templates/partials/coins_content.html
?? src/funding_terminal/web/templates/partials/funding_refresh_status.html
?? src/funding_terminal/web/templates/partials/registered_economics.html
?? src/funding_terminal/web/templates/partials/saved_forecast.html
?? src/funding_terminal/web/templates/partials/trade_economics.html
?? src/funding_terminal/web/templates/partials/trade_economics_comparison.html
?? src/funding_terminal/web/templates/partials/trade_result.html
?? src/funding_terminal/web/templates/partials/ui_icons.html
?? src/funding_terminal/web/templates/registration_error.html
?? src/funding_terminal/web/templates/trade_history.html
?? src/funding_terminal/web/templates/trade_registration.html
?? src/funding_terminal/web/trade_calculator.py
?? src/funding_terminal/web/trade_registration.py
?? tests/test_public_request_metrics.py
?? tests/test_simple_trading_web.py
?? tests/test_stable_funding.py
?? tests/test_stable_funding_refresh.py
?? tests/test_stable_scanner_postgres.py
?? tests/test_stable_scanner_service.py
?? tests/test_trade_budget.py
?? tests/test_trade_calculator_service.py
?? tests/test_trade_calculator_web.py
?? tests/test_trade_economics.py
?? tests/test_trade_economics_service.py
?? tests/test_trade_economics_web.py
?? tests/test_trade_registration.py
?? tests/test_trade_registration_postgres.py
?? tests/test_trade_registration_web.py
```

Ignored evidence: `runtime/stage65-db-baseline.json`, `stage65-migration-results.json`, `stage65-selected-refresh.json`, `stage65-final-pytest.txt`, `stage65-evidence-before.json`, `stage65-evidence-after.json`; `runtime/stage65-ui/` содержит desktop/mobile PNG и `browser-resume-report.json`.
Последовательность WORK_PLAN содержит промпты для каждого пункта. Старые отчёты не заменяют проверку кода/фактических результатов; финансовая корректность прогнозов остаётся ограниченной перечисленными предположениями.
