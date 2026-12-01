# Stage 6.3 — Trade Calculator: итоговый отчёт

Дата проверки: 2026-11-30. Основной проект: `D:\FUNDING\app`, не старая Desktop-копия.
Stage 6.3 реализован и проверен в пределах перечисленных ниже ограничений. Stage 6.4 не начат. Commit/push не выполнялись.

## 1. Что реализовано

Калькулятор открытия LONG Spot + SHORT USDT-linear Perpetual для ручного исполнения через Tiger. На странице монеты задаются общий бюджет, Spot/Futures площадки и точный Futures instrument ID, плечо 1x/2x, резерв и независимые Maker/Taker режимы. Бюджет изначально пустой; значения по умолчанию: 1x, резерв 10%, Taker/Taker.

Поддержаны четыре существующих маршрута Binance/Bybit, если активны реальные инструменты с согласованными единицами, валидными и свежими спецификациями. Не создаются фиктивные маршруты/ID и не подставляется другая Futures-площадка.

Результат: BUY Spot до комиссии и полученные net coins, SELL/SHORT native/base quantity, окончательные VWAP, номиналы, маржа, комиссии, распределение бюджета, отдельный резерв и Order Cost, остатки двух счетов, проверка ликвидности и mismatch. Подробности содержат best Ask/Bid, базис, slippage, время снимков и исходный sizing status.

Явное сравнение максимум четырёх маршрутов использует тот же бюджет/плечо/резерв, переиспользует свежие общие стаканы и не ранжирует по прибыли. Открытие страницы не запускает расчёт или запросы стаканов.

Параметры копируются с точными quantity steps, без округления размера позиции. Копируемые цены — ориентиры по price tick, НЕ обещанные лимитные Maker-цены; VWAP показывается отдельно. Перед копированием сервер проверяет подпись параметров, TTL, финансовую revision, актуальность маршрута и спецификаций.

## 2. Файлы Stage 6.3

Созданы:
- `src/funding_terminal/domain/trade_calculator.py`: TradeParameters, ContractUnits, OpeningBudget, TradeCalculation, статусы, Bybit hold.
- `src/funding_terminal/services/trade_budget_service.py`: ограничение общего бюджета поверх существующего sizing.
- `src/funding_terminal/services/trade_calculator_service.py`: выбранный маршрут, валидация, общий book cache, сравнение, revision/TTL, временные токены.
- `src/funding_terminal/exchange/request_metrics.py`: счётчик физических HTTP attempts через ContextVar.
- `src/funding_terminal/web/trade_calculator.py`: разбор формы, маршруты/лимиты для UI, точные строки копирования.
- `web/templates/calculation_error.html` и `web/templates/partials/{coin_funding,calculator_form,calculator_spot,calculator_accounts,calculator_selection,trade_result}.html` внутри `src/funding_terminal`.
- `tests/test_trade_budget.py`, `tests/test_trade_calculator_service.py`, `tests/test_trade_calculator_web.py`, `tests/test_public_request_metrics.py`.
- `Status_Stage/STAGE_6_3_WORK_PLAN.txt` и этот отчёт.

Изменены:
- `domain/hedge_sizing.py`: общий helper оценки Spot-комиссии в USDT; формула сохранена.
- `services/strategy_economics_service.py`: использует этот helper, без изменения economics-формул.
- `services/hedge_sizing_service.py`: публичный prepared context и size_prepared_route; существующий sizing/VWAP/лотность переиспользуются без повторных SQL на каждой итерации.
- `services/market_service.py`: prepared routes и восстановление после ошибочного/устаревшего cached book.
- `domain/routes.py`, `repositories/exchange_repository.py`: чтение уже существующего metadata_updated_at; DDL не добавлен.
- `exchange/binance/client.py`, `exchange/bybit/client.py`: счётчик непосредственно перед физическим GET.
- `web/routes.py`: calculator GET/POST и validation; прежняя страница/advanced routes сохранены.
- `web/templates/coin.html`: вместо неактивного блока — работающий калькулятор; история Stage 6.2 сохранена.
- `web/static/app.js`, `styles.css`, `lucide.svg`: режимы/загрузка, OOB selection, invalidation/copy, responsive instruction, официальный Lucide copy icon.

Пути с сокращением domain/services/web относятся к `src/funding_terminal/`.
В worktree ДО этой работы уже были несохранённые в Git Stage 6.1/6.2. Например, изменения README, .env.example, config, collector/readiness, base/settings templates и прежних тестов не являются новым функционалом Stage 6.3. Они сохранены, не отменены.

В `runtime/` находятся игнорируемые диагностические скрипты/JSON/скриншоты; это не новые production-компоненты и не зависимости проекта.

## 3. Переиспользование и путь данных

Сохранённый Stage 6.2 scanner/history → реальные StrategyRoute и ExchangeInstrumentRecord → точный fee key + два ручных wallet cap → свежие публичные книги только выбранного актива → прежний HedgeSizingService → бюджетная проверка OpeningBudget → единый TradeCalculation → Jinja/HTMX → временная серверная проверка перед копированием.

История funding, суточные статистики, фильтры ТОП и scoring НЕ переписаны. Использованы StableFundingService/Repository, ExchangeInstrument/Route/Fee/Capital repositories, существующие adapters/HTTP clients/PublicApiBudget, order-book VWAP и sizing engine. Новый отдельный движок PnL/окупаемости не создавался.

Основные новые HTTP routes:
- GET `/coins/{asset}`: сохранённый funding + форма, без запросов к биржам.
- GET `/coins/{asset}/calculator-selection`: выбранный Futures источник, совместимые Spot, комиссии/балансы; бюджет и риск-параметры не сбрасывает.
- POST `/coins/{asset}/calculate`: один маршрут или action=compare, максимум четыре.
- POST `/trade-calculations/{token}/validate`: только проверка существующего результата, не market refresh.
Новых CLI-команд нет.

## 4. Точная логика бюджета

Все финансовые вычисления используют Decimal. JS не рассчитывает деньги.

Обозначения: B — введённый общий бюджет, r — резервная доля, R=B×r, L — плечо; qg — gross Spot quantity, qn — Spot после комиссии, qf — Futures base quantity; Ps/Pf — VWAP окончательных округлённых количеств.
- Рабочий бюджет W=B−R.
- Spot notional Ns=qg×Ps по фактическим уровням asks; Futures notional Nf=qf×Pf по bids.
- BASE Spot fee: Cs_base=qg×fs; qn=qg−Cs_base; её USDT-оценка Cs_base×Ps уже содержится в купленных монетах. Дополнительный USDT cash debit = 0.
- QUOTE Spot fee: Cs_cash=Ns×fs; qn=qg. Spot счёт должен покрывать Ns+Cs_cash.
- Futures margin M=Nf/L; платимая входная Futures fee Cf=Nf×ff.
- Капитал позиции C=Ns+M. Не Ns+Nf и не сумма одинаковых USDT notionals.
- Денежные затраты открытия O=C+Cs_cash+Cf.
- Для Binance дополнительный Bybit-style hold не добавляется.
- Bybit SHORT: Hclose=Nf×(1+1/L)×f_nonVIP. Дополнительный opening hold Hopen=Nf×max(f_taker−ff,0).
- Дополнительное удержание H=Hclose+Hopen, необходимые начальные средства I=O+H.
- Всего выделено A=I+R. Неиспользованный бюджет U=B−A, обязательно U≥0.
- Spot remaining=Spot cap−Ns−Cs_cash.
- Futures free after protected reserve=Futures cap−M−Cf−H−R.
Оба remaining обязательно неотрицательны. Деньги Spot/другой биржи не используются как Futures collateral.

Резерв целиком размещается на выбранном Futures-счёте и НЕ используется для открытия. Это консервативное рабочее допущение: вопрос о размещении резерва отдельно не был отвечен. Не обещается защита от ликвидации.

Ограничитель доступной Futures margin:
`(Futures cap−R)/(1+L×f_open_reservation+(L+1)×f_nonVIP)`
для Bybit; для Binance f_nonVIP=0 и f_open_reservation=ff. При Bybit f_open_reservation=max(ff,f_taker).

Внешний поиск ограничен 32 budget trials и вызывает прежний sizing, а не новый алгоритм округления. Сначала проверяется верхний допустимый Spot cap, затем сужается диапазон. Каждая принятая позиция повторно проверяется по бюджету, обоим счетам, финальному VWAP, фильтрам и FEASIBLE/fully_fillable. Максимальность глобального решения для произвольных ступенчатых стаканов математически не доказана.

Справочные примеры без комиссий, равные цены: B=1000, R=100; 1x → Ns=450, M=450; 2x → Ns=600, M=300, Nf=600. Эти два примера проверены тестами, не выданы за текущие цены рынка.

## 5. Комиссии, единицы и hedge

Fee key строго `execution_broker + exchange + market_type` из реального route. Отсутствующий/неподтверждённый schedule, невалидные rates или legacy discount не подставляются как ноль: FEES_NOT_CONFIGURED, без готовой инструкции.

Существующие ручные профили, которые НЕ изменялись:
| TIGER / рынок | Maker, доля | Taker, доля |
|---|---:|---:|
| BINANCE SPOT | 0.00065 | 0.00065 |
| BINANCE PERPETUAL | 0.00014 | 0.00035 |
| BYBIT SPOT | 0.00014 | 0.00035 |
| BYBIT PERPETUAL | 0.000625 | 0.00075 |

Все четыре ручных wallet cap — по 1000 USDT. Это значения БД, не фактически проверенные балансы/комиссии аккаунта Tiger. Флаг review=false уже находился в БД; калькулятор не менял его и не подтверждал комиссии от имени пользователя.

Пользователь подтвердил:
- Maker — только условная комиссия по Taker VWAP. Он не имеет статуса готовой инструкции, цены реального Maker исполнения не моделируются; кнопок копирования нет.
- Для Bybit есть отдельный ввод Non-VIP Taker ставки резервирования. Пустое значение не равно нулю. Введённая, но не подтверждённая ставка допускает предварительный сценарий без копирования.

Для стандартных согласованных USDT-linear инструментов native qty выражена в базовом токене. Проверяются base/quote/contract/margin asset, native symbols, source exchange и instrument ID. Неизвестные/неподтверждённые множители и нестандартные алиасы блокируются. Числовой префикс не используется для угадывания множителя; коэффициент 1000 проверен как чистое преобразование ContractUnits, но торговля такими контрактами НЕ объявлена поддержанной.

Межбиржевая идентичность актива требует явного ручного подтверждения в форме. Сопоставление metadata по тикеру не считается доказательством идентичности токена.

Mismatch использует прежний движок: Δ=qn−qf; mismatch=abs(Δ)/qn. Текущий MAX_HEDGE_MISMATCH_RATE=0.001, то есть 0.1%, не 1%. Только FEASIBLE + fully_fillable может стать готовым сценарием. Строгое равенство количеств не обещается.

Spread/slippage содержатся в asks/bids и окончательных VWAP; повторного вычитания отдельной комиссией нет. Entry basis=Pf/Ps−1 — показатель цены входа, не гарантированная прибыль. Отрицательный funding не препятствует чисто бюджетному sizing, но SHORT при отрицательной ставке платит funding; UI предупреждает. CALCULATED не означает прибыльную рекомендацию.

## 6. Ликвидность и защита актуальности

Проверяются положительные конечные цены/количества, непустые обе стороны книг, корректный bid/ask, источник каждого рынка, активность, steps/minima, metadata_updated_at. Metadata TTL равен существующему collector_metadata_seconds: 6 часов. Book TTL — существующие 10 секунд; учитываются received/exchange timestamps и допустимое прежнее clock skew.

Финальная цена считается по округлённому объёму, а не умножением всей позиции на top price. При нехватке глубины размер может быть уменьшен. При недопустимом hedge/ликвидности/minimum/данных торговые параметры не выдаются. Пример BLUR ниже действительно прошёл более одного ценового уровня Futures: slippage не был искусственно нулевым.

Изменение любого raw input немедленно инвалидирует прежний результат. Запоздавший HTMX ответ со старой подписью не становится актуальным. Смена биржи сбрасывает подтверждения единиц/Bybit ставки, но сохраняет бюджет/плечо. Финансовая revision/изменение route/spec проверяются сервером перед копированием и раз в 2 секунды в течение короткого срока результата. SQL validation не запрашивает новые книги. Недоступность проверки не разрешает copy.

Кэш результатов только RAM, максимум 64 токена. После рестарта Web старый токен невалиден. Книги переиспользуются в пределах TTL, failed/stale cache может восстановиться. Advisory lock защищает повторный расчёт одного asset. Загрузка, ошибочный ввод, provider failures и busy не превращаются в фиктивные нулевые позиции.

## 7. Внешние данные и source of truth

| Площадка / endpoint | Ключевые данные | Использование |
|---|---|---|
| Binance Spot GET /api/v3/depth | bids/asks: price, quantity | BUY asks, depth, VWAP |
| Binance Futures GET /fapi/v1/depth | bids/asks, timestamps | SHORT bids, VWAP |
| Bybit GET /v5/market/orderbook?category=spot | b/a, ts/cts, native symbol | Spot книга |
| Bybit GET /v5/market/orderbook?category=linear | b/a, ts/cts, native symbol | USDT-linear SHORT |

В расчёте source of truth цены/ликвидности — публичная книга выбранного native-инструмента. Её receipt time и доступный exchange timestamp сохраняются в существующей in-memory модели; новый DB snapshot/таблица не создаётся.

Фильтры/доступность берутся из существующей metadata DB, обновляемой штатным Collector через exchangeInfo/instruments-info. Funding — сохранённый funding_current точного Futures instrument ID и реализованные funding_events/суточные окна Stage 6.2. Прогноз за выплату не подменяет realized history. При смене Futures venue меняются funding source, filters и fee profile. В книге funding не запрашивается.

Source of truth финансовых допущений — ручные настройки БД и revision. Реальные приватные балансы, брокерские скидки и ликвидационная цена публичными API не подтверждены.

Bybit reservation formula сверена с [официальным Order Cost](https://www.bybit.com/en/help-center/article/Order-Cost-USDT-Contract). Различие margin/notional и единиц USDT контрактов: [Binance Futures](https://www.binance.com/en/support/faq/detail/437059503f11472a8c92aa4533f7859c).
Это модель резервирования, не обещание совпадения Tiger UI с произвольным типом аккаунта/маржи.

## 8. Контролируемый live smoke

Время: 2026-11-30 16:20:51.592095+00:00 — 2026-11-30 16:21:15.037649+00:00, UTC. Только публичные данные, без ордеров. Монеты: BTC, ETH, ADA, 0G, BLUR; текущие интервалы 8/4/1 час. Несколько ценовых диапазонов и бюджетов.

Для этого smoke ЯВНО заданы тестовые подтверждения идентичности и Bybit f_nonVIP=0.00055 (0.055%). Эта ставка — условный ввод проверки, НЕ верификация комиссии/Order Cost конкретного аккаунта пользователя. Она не записана в финансовые настройки.

40/40 основных сценариев имели исполнимый hedge и не превышали общий бюджет или два ручных cap. Это готовность на момент вычисления в рамках тестовых допущений; все эти снимки уже исторические и не подходят для открытия сделки сейчас.

В таблицах количества и денежные значения приведены без изменения исходного Decimal; mismatch и funding — ДОЛИ, а не проценты.

### Пять подробных примеров

#### BTC: BINANCE Spot → BINANCE Futures

B=1000 USDT; 1x; Futures ID 5; WARNING; 2026-11-30 16:21:00.565120+00:00 UTC.
Funding source: BINANCE, instrument 5.

| Поле | Значение |
|---|---:|
| Spot VWAP, USDT | 59176.01 |
| Futures VWAP, USDT | 59150 |
| Gross Spot qty | 0.007 |
| Net Spot qty | 0.00699545 |
| Futures base/native qty | 0.007 |
| Spot notional, USDT | 414.23207 |
| Futures notional, USDT | 414.05 |
| Futures margin, USDT | 414.05 |
| Spot fee, BASE | 0.00000455 |
| Spot fee value, USDT (не второй cash debit) | 0.2692508455 |
| Spot fee cash, USDT | 0 |
| Futures entry fee, USDT | 0.1449175 |
| Bybit closing hold, USDT | 0 |
| Reserve, USDT | 100 |
| Total allocated, USDT | 928.4269875 |
| Unused budget, USDT | 71.5730125 |
| Spot remaining, USDT | 585.76793 |
| Futures free after reserve, USDT | 485.8050825 |
| Mismatch, доля | 0.0006504227748036223545304447891 |
| Entry basis, доля | -0.0004395362242232958930485513 |
| Futures slippage, доля | 0 |
| Funding rate за выплату, доля | 0.00004694 |
| Интервал, ч | 8 |
| Spot step | 0.00001 |
| Futures step | 0.001 |

Предупреждения: Размер ограничен балансами, ликвидностью или допустимыми шагами.

#### ETH: BYBIT Spot → BINANCE Futures

B=1500 USDT; 2x; Futures ID 6; CALCULATED; 2026-11-30 16:21:04.871370+00:00 UTC.
Funding source: BINANCE, instrument 6.

| Поле | Значение |
|---|---:|
| Spot VWAP, USDT | 1641.59 |
| Futures VWAP, USDT | 1641.05 |
| Gross Spot qty | 0.54827 |
| Net Spot qty | 0.5480781055 |
| Futures base/native qty | 0.548 |
| Spot notional, USDT | 900.0345493 |
| Futures notional, USDT | 899.2954 |
| Futures margin, USDT | 449.6477 |
| Spot fee, BASE | 0.0001918945 |
| Spot fee value, USDT (не второй cash debit) | 0.315012092255 |
| Spot fee cash, USDT | 0 |
| Futures entry fee, USDT | 0.31475339 |
| Bybit closing hold, USDT | 0 |
| Reserve, USDT | 150 |
| Total allocated, USDT | 1499.99700269 |
| Unused budget, USDT | 0.00299731 |
| Spot remaining, USDT | 99.9654507 |
| Futures free after reserve, USDT | 400.03754661 |
| Mismatch, доля | 0.0001425079732545528586162433376 |
| Entry basis, доля | -0.0003289493722549479468076682 |
| Futures slippage, доля | 0 |
| Funding rate за выплату, доля | 0.00004826 |
| Интервал, ч | 8 |
| Spot step | 0.00001 |
| Futures step | 0.001 |

#### ADA: BINANCE Spot → BYBIT Futures

B=2000 USDT; 2x; Futures ID 4937; WARNING; 2026-11-30 16:21:07.623431+00:00 UTC.
Funding source: BYBIT, instrument 4937.

| Поле | Значение |
|---|---:|
| Spot VWAP, USDT | 0.144 |
| Futures VWAP, USDT | 0.1437 |
| Gross Spot qty | 6944.4 |
| Net Spot qty | 6939.88614 |
| Futures base/native qty | 6940 |
| Spot notional, USDT | 999.9936 |
| Futures notional, USDT | 997.278 |
| Futures margin, USDT | 498.639 |
| Spot fee, BASE | 4.51386 |
| Spot fee value, USDT (не второй cash debit) | 0.64999584 |
| Spot fee cash, USDT | 0 |
| Futures entry fee, USDT | 0.7479585 |
| Bybit closing hold, USDT | 0.82275435 |
| Reserve, USDT | 200 |
| Total allocated, USDT | 1700.20331285 |
| Unused budget, USDT | 299.79668715 |
| Spot remaining, USDT | 0.0064 |
| Futures free after reserve, USDT | 299.79028715 |
| Mismatch, доля | 0.0000164066092300471085250398647 |
| Entry basis, доля | -0.0020833333333333333333333333 |
| Futures slippage, доля | 0 |
| Funding rate за выплату, доля | 0.0001 |
| Интервал, ч | 8 |
| Spot step | 0.1 |
| Futures step | 1 |

Предупреждения: Размер ограничен балансами, ликвидностью или допустимыми шагами.

#### 0G: BYBIT Spot → BYBIT Futures

B=750 USDT; 1x; Futures ID 4908; CALCULATED; 2026-11-30 16:21:10.082060+00:00 UTC.
Funding source: BYBIT, instrument 4908.

| Поле | Значение |
|---|---:|
| Spot VWAP, USDT | 0.1027 |
| Futures VWAP, USDT | 0.1023 |
| Gross Spot qty | 3290.2 |
| Net Spot qty | 3289.04843 |
| Futures base/native qty | 3289 |
| Spot notional, USDT | 337.90354 |
| Futures notional, USDT | 336.4647 |
| Futures margin, USDT | 336.4647 |
| Spot fee, BASE | 1.15157 |
| Spot fee value, USDT (не второй cash debit) | 0.118266239 |
| Spot fee cash, USDT | 0 |
| Futures entry fee, USDT | 0.252348525 |
| Bybit closing hold, USDT | 0.37011117 |
| Reserve, USDT | 75 |
| Total allocated, USDT | 749.990699695 |
| Unused budget, USDT | 0.009300305 |
| Spot remaining, USDT | 662.09646 |
| Futures free after reserve, USDT | 587.912840305 |
| Mismatch, доля | 0.0000147246235592827679949972643 |
| Entry basis, доля | -0.0038948393378773125608568647 |
| Futures slippage, доля | 0 |
| Funding rate за выплату, доля | 0.00005 |
| Интервал, ч | 4 |
| Spot step | 0.01 |
| Futures step | 0.1 |

#### BLUR: BINANCE Spot → BINANCE Futures

B=500 USDT; 1x; Futures ID 3854; CALCULATED; 2026-11-30 16:21:12.171298+00:00 UTC.
Funding source: BINANCE, instrument 3854.

| Поле | Значение |
|---|---:|
| Spot VWAP, USDT | 0.00395 |
| Futures VWAP, USDT | 0.003919569086487148531135723409 |
| Gross Spot qty | 57190.6 |
| Net Spot qty | 57153.42611 |
| Futures base/native qty | 57153 |
| Spot notional, USDT | 225.90287 |
| Futures notional, USDT | 224.015132 |
| Futures margin, USDT | 224.015132 |
| Spot fee, BASE | 37.17389 |
| Spot fee value, USDT (не второй cash debit) | 0.1468368655 |
| Spot fee cash, USDT | 0 |
| Futures entry fee, USDT | 0.0784052962 |
| Bybit closing hold, USDT | 0 |
| Reserve, USDT | 50 |
| Total allocated, USDT | 499.9964072962 |
| Unused budget, USDT | 0.0035927038 |
| Spot remaining, USDT | 774.09713 |
| Futures free after reserve, USDT | 725.9064627038 |
| Mismatch, доля | 0.000007455546045129296974004276364 |
| Entry basis, доля | -0.0077040287374307516112092635 |
| Futures slippage, доля | 0.000109939001799217742130027 |
| Funding rate за выплату, доля | -0.00043617 |
| Интервал, ч | 1 |
| Spot step | 0.1 |
| Futures step | 1 |

### Ручная сверка ADA Binance Spot → Bybit Futures, 2x

B=2000 USDT; R=200; Spot/Futures cap по 1000 USDT.
1. qg=6944.4 ADA; Ps=0.144 USDT/ADA; Ns=999.9936 USDT.
2. Spot fee=6944.4×0.00065=4.51386 ADA; qn=6939.88614 ADA.
3. qf=6940 ADA, шаг 1 ADA; Δ=−0.11386 ADA.
4. abs(Δ)/qn=0.0000164066092300… = 0.00164066092300…%, меньше 0.1%.
5. Pf=0.1437; Nf=6940×0.1437=997.278 USDT; M=997.278/2=498.639 USDT.
6. Cf=997.278×0.00075=0.7479585 USDT.
7. Hclose=997.278×(1+1/2)×0.00055=0.82275435 USDT; Hopen=0.
8. C=999.9936+498.639=1498.6326 USDT.
9. O=C+0+0.7479585=1499.3805585 USDT.
10. I=O+0.82275435=1500.20331285; A=I+200=1700.20331285 USDT.
11. U=2000−A=299.79668715 USDT.
12. Spot remaining=0.0064 USDT; Futures free after reserve=299.79028715 USDT.

Spot fee value=4.51386×0.144=0.64999584 USDT — справочная стоимость удержанных монет, повторно не списывается как cash.
Недоиспользование общего бюджета вызвано Spot cap и лотностью: нельзя заменить нехватку Spot средствами Futures.
Funding 0.0001 за 8ч относится к BYBIT ID4937; доход/PnL в этом Stage не рассчитываются.
Entry basis=0.1437/0.144−1=−0.002083333333…; это не гарантированный PnL.

### Все 40 сценариев

BN=Binance, BY=Bybit; Spot→Futures. Все строки прошли budget/cap/lot/mismatch/source assertions.
| Asset | Маршрут | B USDT | L | Gross Spot | Futures qty | Margin USDT | Allocated USDT | Статус |
|---|---|---:|---:|---:|---:|---:|---:|---|
| BTC | BN→BN | 1000 | 1 | 0.007 | 0.007 | 414.05 | 928.4269875 | WARNING |
| BTC | BY→BN | 1000 | 1 | 0.007002 | 0.007 | 414.05 | 928.5592735 | WARNING |
| BTC | BN→BY | 1000 | 1 | 0.007 | 0.007 | 414.0605 | 929.058581925 | WARNING |
| BTC | BY→BY | 1000 | 1 | 0.007002 | 0.007 | 414.0605 | 929.190867925 | WARNING |
| BTC | BN→BN | 1000 | 2 | 0.01 | 0.01 | 295.75 | 987.717125 | WARNING |
| BTC | BY→BN | 1000 | 2 | 0.010003 | 0.01 | 295.75 | 987.914559 | WARNING |
| BTC | BN→BY | 1000 | 2 | 0.01 | 0.01 | 295.7575 | 988.449236125 | WARNING |
| BTC | BY→BY | 1000 | 2 | 0.010003 | 0.01 | 295.7575 | 988.646670125 | WARNING |
| ETH | BN→BN | 1500 | 1 | 0.4113 | 0.411 | 674.47155 | 1499.9223730425 | CALCULATED |
| ETH | BY→BN | 1500 | 1 | 0.41114 | 0.411 | 674.47155 | 1499.6309276425 | WARNING |
| ETH | BN→BY | 1500 | 1 | 0.4102 | 0.41 | 672.7362 | 1497.38969397 | WARNING |
| ETH | BY→BY | 1500 | 1 | 0.41014 | 0.41 | 672.7362 | 1497.26248457 | WARNING |
| ETH | BN→BN | 1500 | 2 | 0.5482 | 0.548 | 449.6477 | 1499.92046539 | CALCULATED |
| ETH | BY→BN | 1500 | 2 | 0.54827 | 0.548 | 449.6477 | 1499.99700269 | CALCULATED |
| ETH | BN→BY | 1500 | 2 | 0.5403 | 0.54 | 443.0214 | 1481.40581541 | WARNING |
| ETH | BY→BY | 1500 | 2 | 0.54018 | 0.54 | 443.0214 | 1481.17100361 | WARNING |
| ADA | BN→BN | 2000 | 1 | 5564.9 | 5561 | 799.6718 | 1801.29728513 | WARNING |
| ADA | BY→BN | 2000 | 1 | 5563.28 | 5561 | 799.6718 | 1801.06400513 | WARNING |
| ADA | BN→BY | 2000 | 1 | 5560.4 | 5556 | 798.3972 | 1800.57183482 | WARNING |
| ADA | BY→BY | 2000 | 1 | 5558.81 | 5556 | 798.3972 | 1800.34287482 | WARNING |
| ADA | BN→BN | 2000 | 2 | 6944.4 | 6940 | 498.986 | 1699.3288902 | WARNING |
| ADA | BY→BN | 2000 | 2 | 6944.44 | 6942 | 499.1298 | 1699.47855086 | WARNING |
| ADA | BN→BY | 2000 | 2 | 6944.4 | 6940 | 498.639 | 1700.20331285 | WARNING |
| ADA | BY→BY | 2000 | 2 | 6944.44 | 6942 | 498.7827 | 1700.353225505 | WARNING |
| 0G | BN→BN | 750 | 1 | 3293.64 | 3291 | 336.7706 | 749.89940771 | WARNING |
| 0G | BY→BN | 750 | 1 | 3292.22 | 3291 | 336.7706 | 749.99946371 | CALCULATED |
| 0G | BN→BY | 750 | 1 | 3291.88 | 3289.7 | 336.53631 | 749.9890881735 | WARNING |
| 0G | BY→BY | 750 | 1 | 3290.2 | 3289 | 336.4647 | 749.990699695 | CALCULATED |
| 0G | BN→BN | 750 | 2 | 4388.45 | 4386 | 224.39455 | 749.999551185 | CALCULATED |
| 0G | BY→BN | 750 | 2 | 4386.55 | 4385 | 224.3434 | 749.99912538 | CALCULATED |
| 0G | BN→BY | 750 | 2 | 4385.34 | 4382.5 | 224.164875 | 749.99952235625 | CALCULATED |
| 0G | BY→BY | 750 | 2 | 4383.3 | 4381.8 | 224.12907 | 749.9999865705 | CALCULATED |
| BLUR | BN→BN | 500 | 1 | 57190.6 | 57153 | 224.015132 | 499.9964072962 | CALCULATED |
| BLUR | BY→BN | 500 | 1 | 57074.14 | 57054 | 223.627151 | 499.99997010285 | CALCULATED |
| BLUR | BN→BY | 500 | 1 | 57215.7 | 57179 | 223.584281 | 499.99992691985 | CALCULATED |
| BLUR | BY→BY | 500 | 1 | 57099.11 | 57079 | 223.193381 | 499.99996925485 | CALCULATED |
| BLUR | BN→BN | 500 | 2 | 76144.6 | 76095 | 149.124415 | 499.9999720905 | CALCULATED |
| BLUR | BY→BN | 500 | 2 | 75929.07 | 75902 | 148.7462315 | 499.99897556205 | CALCULATED |
| BLUR | BN→BY | 500 | 2 | 76143.9 | 76094 | 148.761508 | 499.9985117502 | CALCULATED |
| BLUR | BY→BY | 500 | 2 | 75928.49 | 75902 | 148.386244 | 499.9999797686 | CALCULATED |

Дополнительно BTC B=1 USDT, 1x: BELOW_MINIMUM, ready=false; инструменты не выдуманы и 0 вместо количества не подставлен. У BTC Futures min notional в использованной metadata=50 USDT, quantity step=0.001 BTC. У BTC при B=1000 gross=0.007 BTC; остаётся 71.5730125 USDT, предупреждение о лотности/лимитах. Это настоящий пример ограничения по количеству.

BLUR включён как отрицательный прогнозный funding-пример: −0.00043617 за час. Его CALCULATED означает только корректный размер/бюджет, не выгодность SHORT. Цена Futures VWAP=0.003919569086487… и slippage=0.000109939001799… показывают реальное потребление глубины, а не вымышленную top-price оценку.

### Запросы и время

Основные 40 сценариев: 20 физических GET (по четыре разные книги на актив), ошибок API в этой партии не наблюдалось. Два плеча и несколько trial одного маршрута не требуют повторных книг в пределах TTL. Дополнительный minimum-check после истечения BTC cache сделал ещё 2 GET; всего эта контролируемая партия — 22. UI smoke имел дополнительные явные нажатия и не включён в эти 22.

Чистое _calculate по строке: min≈0.001027s, mean≈0.290974s, max≈1.439995s. Вся партия с загрузкой saved scanner/SQL и minimum-check: 23.445635s. Эти числа не являются p95/p99 или обещанием времени при rate limiting. Показанный UI request duration не включает предварительную SQL/scanner загрузку.

До успешного smoke отдельно проверено просроченное metadata: все 40 попыток вернули UNAVAILABLE, 0 запросов стаканов. Обнаружено отсутствие старого Collector PID22412. Collector запущен вручную через существующий runtime-manager, штатная metadata job завершилась 16:19:52 UTC, без нового ручного discovery/backfill. Обхода TTL/подмены timestamps не было.

## 9. Автоматические и UI проверки

Полный validation:
- pytest: **520 passed, 1 warning, 13.91s**, без skips; verification DB `funding_terminal_verify_20261129_204226_b91530`, транзакции откатываются. Production DB не использовалась как test target.
- ruff check .: **All checks passed!**
- mypy src: **Success: no issues found in 77 source files**.
- git diff --check: exit 0, whitespace ошибок нет. Git предупреждает о будущем LF→CRLF при checkout/add; line-ending config не менялся.
- После этого дополнен диагностический HTML (best Ask/Bid, проверки, отрицательный FR) и один регрессионный тест NaN funding; для конечного шаблона адресно выполнено **17 passed, 1.72s** в test_trade_calculator_web.py, его ruff check также прошёл. Полный suite повторно не запускался. NaN не сравнивается с нулём в шаблоне и не вызывает HTTP500. Итого это 520 прошедших тестов полного запуска плюс новый адресно проверенный regression; не утверждается, что полный запуск из 521 теста был выполнен.

Покрыты обязательные 16 групп: 1x/2x эталон, неодинаковые цены, QUOTE/BASE fees, ручные cap, low-depth, разные steps/mismatch, minima, stale books, native Futures source/fees/filters, смена бюджета, чистое multiplier conversion/блокировка неизвестного, неприкосновенный Futures reserve, неизменность настроек, NaN/Infinity/нулевые/отрицательные значения и отсутствующие fees.
Дополнительно: max4 shared books, нет повторного route SQL в trials, provider recovery/не вечный failed-cache, revision/metadata/route invalidation, batch result expired до ответа, malformed validation JSON, проценты формы и точное copy formatting. Счётчик HTTP retries проверен MockTransport для Binance/Bybit 503→200.

Предупреждение pytest: StarletteDeprecationWarning о текущем httpx TestClient. Зависимости не устанавливались/не менялись ради подавления warning.

Браузер: изолированный headless Chrome 158, desktop1440×960 и mobile390×844. Проверены:
- Главная: 7 подходящих монет на момент smoke (лимит 30, не искусственное заполнение). Реальный переход по EDU с сохранением предпочтительной Futures площадки/ID.
- Изначально пустой бюджет, два Futures venue, Taker/Taker и 1x.
- BTC расчёт, точная строка copy `0.00700`, авторитетная server validation.
- Смена B1000→1200 немедленно блокирует copy; 2x пересчитывается.
- TTL через 11 секунд блокирует все восемь copy-кнопок.
- Явное сравнение четырёх маршрутов.
- Смена Futures на Bybit сохраняет бюджет/плечо, обновляет funding/fees/accounts, сбрасывает подтверждение ставки.
- Bybit после тестового подтверждения даёт готовый размер; Maker — preview, copy отсутствует.
- JS exceptions=0; ошибок app HTTP в smoke=0; прямых browser→exchange запросов=0.
- Финальная визуальная проверка после сокращения хвостовых нулей: ни document overflow, ни overflow таблицы инструкции на desktop/mobile.

Для проверки clipboard.writeText использован перехватчик в изолированной тестовой вкладке; реальный системный clipboard пользователя не изменялся. Реальные server guard, событие кнопки и точная передаваемая строка проверены. ОС-интеграция clipboard и offline-сценарий браузера отдельно не подтверждались. Сетевые/provider ошибки и восстановление проверены тестами, не выданы за live отказ API.

Финальные безопасные GET: /live, /ready, /settings, /symbols, /routes, /funding и /coins/BTC?futures_exchange=BYBIT — HTTP200.
Web PID6944, основная папка D:\FUNDING\app, URL http://127.0.0.1:8000/.
Collector запущен вручную, PID wrapper25256; финальный heartbeat16:30:29 UTC. History completed16:30:06 UTC, observer работал. /ready status=ok, simple_trading_mode=true, automatic ranking=DISABLED. Старый ranking PARTIAL/ошибка исторического запуска не является новым успешным ranking.
Изолированный тестовый Chrome закрыт; Web и Collector оставлены работать. Автозапуск при входе в Windows не добавлялся.

## 10. БД и отсутствие торговых действий

Миграций/DDL/новых таблиц/полей/индексов НЕТ; max migration version=15. Существующая metadata_updated_at только читается дополнительным полем Python-модели.

Контрольные SHA256 до/после live и после итоговых проверок совпали:
- schema: `55a2719a77d170da32a3423c06ad2fbad647dcb301d41dcc50c6ed5747c7308e`.
- trading_settings: `11dd6bbbba255afef748c505d2f559805491d22d18ab30664cc880e9581411e4`.
- exchange_fee_schedules: `2fddeb66b12e89f5350badeb7e71a96205e275d447060f1dc12d0e1aff28fe1f`.
- exchange_capital_allocations: `84577d5dd2e275c6ce97513f6d19975fdbc69f2e6d0eed5518f03d0bacd551cb`.

Метод schema fingerprint: отсортированные public columns(type/null/default), pg_indexes, constraints и schema_migrations(version/name), JSON sort_keys, SHA256. Это самостоятельный алгоритм smoke; его hash нельзя напрямую сравнивать с hash другого отчёта при ином наборе полей сериализации.
Finances: отсортированный jsonb_agg(to_jsonb(row)) по каждой таблице, JSON sort_keys, SHA256.

Не утверждается, что вся БД побайтно неизменна: штатный Collector обновлял публичные metadata/funding/checkpoints/heartbeat, общий API limiter — существующую public_api_budget. Финансовые настройки не изменены, записи не удалялись, расчёты не сохранялись как позиции.

Ни одного private/trading API, создания/отмены ордера или реальной сделки. Новых зависимостей нет.

## 11. Ограничения и спорные допущения

1. READY — исполнимый расчёт при ручных допущениях, не подтверждение реального account balance, комиссии Tiger, доступности short/маржи или прибыльности.
2. Резерв целиком на Futures и блокировка неподтверждённых units — принятый консервативный вариант до отдельного ответа пользователя. Резерв не гарантирует отсутствие ликвидации; cross/isolated margin, maintenance tiers, UTA portfolio margin и прочие позиции не моделируются.
3. Non-VIP Bybit hold rate должен быть сверён для реального аккаунта/терминала. Значение 0.055% в smoke условное. Фактическая комиссия закрытия и exit PnL здесь не вычисляются.
4. Maker — не модель исполнения. Limit prices, очередь, вероятность fill и одновременность ног отсутствуют по согласованию.
5. Неизвестные multiplier/alias instruments недоступны. Чистый тест коэффициента не равен live поддержке такого контракта. Идентичность токена на двух venues всё ещё подтверждает человек.
6. Используются имеющиеся в schema min qty/min notional/step/tick; отдельные MARKET_LOT_SIZE, max quantity/notional, percent-price/leverage tiers и точные broker restrictions не расширялись. Перед исполнением необходима проверка Tiger.
7. Данные книг — не атомарный межбиржевой snapshot и не гарантия будущего исполнения. Глубина ограничена полученными уровнями. Есть one-leg, partial-fill и ценовой риск.
8. Search bounded32 и прежний sizing могут недоиспользовать бюджет из-за steps/BASE fee/несовпадения quantity. Глобально оптимальный объём не доказан; результат проверен как допустимый, не гарантированный математический максимум.
9. Калькулятор не резервирует реальные/виртуальные счета между несколькими разными сделками. Одновременное ручное исполнение разных расчётов может превысить доступный аккаунт после первого ордера. Размер необходимо сверять заново.
10. Funding при расчёте размера может быть stale/отрицательным; это предупреждение, не источник выдуманного дохода. Историческая стабильность и прогноз будущего различаются. Стоимость заимствования не добавлена: текущий сценарий — покупка Spot собственными USDT, без Spot borrow.
11. Старые stage файлы остаются uncommitted. Финальная ветка не разделена на commits по 6.1/6.2/6.3; отчёты и manifests позволяют различить изменения.
12. Native clipboard ОС не проверен; есть текущий deprecation warning TestClient. Cold saved-scanner cache и фоновые API budgets могут увеличивать latency. Физические запросы фонового Collector не входят в request-local метрику calculator.
13. Персональные fees/balances, отличающиеся от сохранённых, пользователь пока не передал. Отчёт не заменяет их сверку.
14. Invalidation по финансовым настройкам предполагает штатную запись через существующий механизм с увеличением configuration_revision. Внешние ручные UPDATE напрямую в SQL без revision не покрываются этим контрактом; перед Stage 6.4 все пути записи настроек должны его сохранять.

## 12. Подготовка к Stage 6.4 и граница остановки

TradeCalculation объединяет asset/route/native FI и broker, параметры B/R/L/режимы, финальные gross/net/base/native quantities, VWAP/нотионалы, margin/capital/fees/holds/остатки, units, fee schedules для будущего exit scenario, источник current funding/interval/next time, realized daily history Stage6.2, basis/slippage, timestamps/expiry, configuration revision, warnings/status и request metrics.

Объект готов к передаче будущему блоку окупаемости, но находится только в памяти. Нет отдельного payback engine, обещанного income/дней до безубыточности, мониторинга позиции, trade history persistence, автоматических orders или perp/perp стратегии. Кнопка начала мониторинга неактивна. Stage 6.4 не начат.

## 13. Git состояние

Ни git add, ни commit/push не выполнялись. Ниже снимок всего уже грязного worktree до создания этого отчёта; это НЕ isolated diff только Stage 6.3. Сам отчёт после сохранения добавляется как ещё один untracked файл. git diff --stat не включает содержимое untracked файлов.

`git status --short`:
```text
 M .env.example
 M README.md
 M src/funding_terminal/config.py
 M src/funding_terminal/domain/hedge_sizing.py
 M src/funding_terminal/domain/routes.py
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
 M tests/test_web_routes.py
?? Status_Stage/STAGE_6_1_FINAL_REPORT.md
?? Status_Stage/STAGE_6_1_WORK_PLAN.txt
?? Status_Stage/STAGE_6_2_FINAL_REPORT.md
?? Status_Stage/STAGE_6_2_WORK_PLAN.txt
?? Status_Stage/STAGE_6_3_WORK_PLAN.txt
?? src/funding_terminal/domain/stable_funding.py
?? src/funding_terminal/domain/trade_calculator.py
?? src/funding_terminal/exchange/request_metrics.py
?? src/funding_terminal/repositories/stable_funding_repository.py
?? src/funding_terminal/services/stable_funding_refresh_service.py
?? src/funding_terminal/services/stable_funding_service.py
?? src/funding_terminal/services/trade_budget_service.py
?? src/funding_terminal/services/trade_calculator_service.py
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
?? src/funding_terminal/web/templates/partials/trade_result.html
?? src/funding_terminal/web/templates/partials/ui_icons.html
?? src/funding_terminal/web/templates/trade_history.html
?? src/funding_terminal/web/trade_calculator.py
?? tests/test_public_request_metrics.py
?? tests/test_simple_trading_web.py
?? tests/test_stable_funding.py
?? tests/test_stable_funding_refresh.py
?? tests/test_stable_scanner_postgres.py
?? tests/test_stable_scanner_service.py
?? tests/test_trade_budget.py
?? tests/test_trade_calculator_service.py
?? tests/test_trade_calculator_web.py
```

`git diff --stat` (тот же вывод с временным -c core.safecrlf=false, без изменения git config):
```text
 .env.example                                       |   2 +
 README.md                                          |  33 ++-
 src/funding_terminal/config.py                     |   1 +
 src/funding_terminal/domain/hedge_sizing.py        |   6 +
 src/funding_terminal/domain/routes.py              |   2 +
 src/funding_terminal/exchange/binance/client.py    |   3 +
 src/funding_terminal/exchange/bybit/client.py      |   3 +
 .../repositories/exchange_repository.py            |   3 +
 src/funding_terminal/services/collector_service.py |  14 +-
 .../services/hedge_sizing_service.py               |  26 +-
 src/funding_terminal/services/market_service.py    |  19 +-
 src/funding_terminal/services/readiness_service.py |  12 +-
 .../services/strategy_economics_service.py         |   6 +-
 src/funding_terminal/web/routes.py                 | 321 ++++++++++++++++++++-
 src/funding_terminal/web/static/app.js             | 177 +++++++++++-
 src/funding_terminal/web/static/styles.css         | 154 +++++++++-
 src/funding_terminal/web/templates/base.html       |  27 +-
 .../web/templates/partials/settings_form.html      |  38 +--
 tests/test_web_routes.py                           |   8 +-
 19 files changed, 802 insertions(+), 53 deletions(-)
```

## 14. Диагностические материалы

- `runtime/stage63-live-results.json`: 40 подробных outcomes, minimum-case, timings/HTTP attempts, before/after fingerprints.
- `runtime/stage63-stale-metadata-results.json`: первичная безопасная блокировка просроченных metadata.
- `runtime/stage63-ui/browser-report.json`: desktop/mobile checks.
- `runtime/stage63-ui/desktop-instruction-final.png`, `mobile-instruction-final.png` и промежуточные screenshots.
Эти файлы игнорируются Git. Основные проверяемые данные и выводы перенесены в данный отчёт, чтобы он был самодостаточным.
