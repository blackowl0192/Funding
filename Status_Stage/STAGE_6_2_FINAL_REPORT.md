# Stage 6.2 - Stable Funding Scanner

Проект: D:\FUNDING\app. Базовый HEAD: 3699663; Stage 6.1 уже находился в незакоммиченном worktree и сохранён.
Итоговый снимок: 30.11.2026 12:30:18 UTC (14:30:18 Europe/Chisinau).
Реализация Stage 6.2 завершена с перечисленными ниже ограничениями. Stage 6.3 не начат. Commit/push не выполнялись.

## 1. Результат

- Главная / и /coins выбирает до 30 уникальных канонических активов по фактическому funding, отдельно для каждого Futures instrument ID.
- Рассчитаны накопленные 24ч/7д/14д/30д, средние суточные 7д/14д/30д, медиана дневных сумм 14д, положительные/отрицательные/нулевые полные дни, положительные выплаты и их доли, серии по временным меткам.
- Текущие незавершённые UTC-сутки отделены от завершённых. Неполная история не заменяется нулями.
- Добавлены валидируемые URL-фильтры, числовая сортировка выбранного ТОП, причины отклонения и асинхронный статус обновления.
- Карточка /coins/{asset} показывает раздельные показатели бирж, включая текущую ставку/интервал/next funding. Funding доступен даже без сохранённого торгового маршрута.
- Ссылка ТОП передаёт futures_exchange и futures_instrument_id: несколько контрактов одной биржи не смешиваются; недоступный ID возвращает 404, а не случайную замену.
- Новый refresh использует существующие сервисы, сохранённую историю, блокировки и durable checkpoint. Простой режим отключает только автоматический ranking.
- Старые Funding Candidate Score, Opportunity Score и ручной запуск расширенного ranking сохранены.
- Новых CLI-команд, SQL-миграций, таблиц, колонок и индексов нет. Торговые формулы Stage 3.5/4 не изменены.

## 2. Файлы и архитектура

Новые файлы Stage 6.2:
- src/funding_terminal/domain/stable_funding.py: чистые Decimal-модели RealizedPayment, DailyFunding, FundingWindow, PositiveStreak, StableHistory, StableVenue, ScannerFilters, ScannerResult; расчёты, полнота, отбор.
- src/funding_terminal/repositories/stable_funding_repository.py: пакетные запросы metadata/history/version, очередь и checkpoint в существующей collector_jobs.
- src/funding_terminal/services/stable_funding_service.py: read-only scan, кэш по инструментам, повторная проверка текущей свежести.
- src/funding_terminal/services/stable_funding_refresh_service.py: выполнение запрошенного refresh порциями, изоляция бирж и восстановление.
- src/funding_terminal/web/stable_scanner.py: валидация URL, единицы порогов, сортировка отображения, русские причины.
- src/funding_terminal/web/templates/partials/funding_refresh_status.html.
- tests/test_stable_funding.py, tests/test_stable_scanner_service.py, tests/test_stable_funding_refresh.py, tests/test_stable_scanner_postgres.py.
- Status_Stage/STAGE_6_2_WORK_PLAN.txt и этот отчёт.

Изменены в Stage 6.2:
- .env.example, README.md, src/funding_terminal/config.py.
- src/funding_terminal/services/collector_service.py и readiness_service.py.
- src/funding_terminal/web/routes.py, static/app.js, static/styles.css.
- Уже созданные на Stage 6.1 templates/partials/coins_content.html, templates/coin.html и tests/test_simple_trading_web.py.

Другие изменения Stage 6.1 (base/settings templates, test_web_routes.py, новые страницы, Lucide и simple_trading.py) не отменялись. Старый DTO/helper simple_trading.py сохранён, но новый scanner/карточка используют StableVenue.
В runtime/stage62-ui сохранены локальные PNG и browser-report.json; runtime/stage62_ui_smoke.ps1 - локальный тестовый драйвер, не функциональность приложения и не tracked-файл.

Переиспользованы FundingCurrentService, FundingHistoryService, FundingAnalyticsService и соответствующие repositories, ExchangeAdapterRegistry, PublicApiBudget, Database.job_lock, current_funding_quality, DataQuality, существующие форматтеры и runtime-manager.
FundingAnalyticsService продолжает обслуживать старую расширенную статистику; новый отбор не использует её per-event estimated_daily_rate вместо фактических дневных сумм.

## 3. Формулы, полнота и серии

Все ставки внутри - Decimal-доли: 0.0003 = 0.03%. Умножение на 100 выполняется только при форматировании процентов.
D0 - начало сегодняшних суток в UTC; N = 7, 14 или 30:
- C_N = сумма funding_rate фактических событий с D0-N дней <= funding_time < D0.
- Средний суточный_N = C_N / N, только для полного GOOD окна.
- Медиана_14 = медиана 14 фактических дневных сумм; для 14 значений это среднее 7-го и 8-го отсортированных значений.
- FR24ч = сумма фактических событий с now-24ч < funding_time <= now.
- Сегодня = сумма с D0 <= funding_time <= now, отдельно от дневной статистики.
- Доля положительных дней = число полных дней с дневной суммой > 0 / N.
- Доля положительных выплат = количество отдельных выплат > 0 / число наблюдаемых выплат.
- Нейтральный день имеет полную историю и сумму ровно 0. Отсутствующий/неполный день не нейтральный.

Историческое среднее НЕ равно mean_per_event * 24 / current_interval. Смена интервала не меняет точную наблюдаемую сумму C_N.
Дневные средние/медиана/доля дней недоступны для PARTIAL окна; наблюдаемая сумма и число событий сохраняются для диагностики.

В funding_events нет исторического интервала каждой выплаты. Полнота проверяется по фактической последовательности времён и ожидаемым слотам суток:
- Допускается до 5 секунд отклонения времени от минутного settlement slot.
- Пропуск, повтор одного слота, несогласованные интервалы или неполные границы дают PARTIAL; частичные дни не превращаются в нули.
- Неоднозначность «смена интервала или пропуск» исключает окно из актуального ТОП. Такой консервативный подход подтверждён пользователем.
- Для отбора историческая cadence 7д должна совпадать с текущим интервалом.
- Последние 24ч также проверяются на пропуски; есть 30-секундный grace на публикацию новой выплаты.
- Отставание последней выплаты больше текущего интервала + 300 секунд считается HISTORY_STALE.
- Текущая ставка проверяется existing current_funding_quality: TTL 180 секунд, валидный положительный интервал, допустимые UTC timestamps/next funding; время next funding не должно быть просрочено.

Текущая положительная серия идёт назад от последней состоявшейся выплаты; отрицательная/нулевая выплата или недоказуемый разрыв прерывают её.
Длительность = (timestamp последней - timestamp первой выплаты серии) / 3600, в днях ещё /24. Не count * current_interval; прогноз в серию не включается.
Для текущей cadence используется недавняя фактическая история, чтобы более старый быстрый режим не обнулял доказанную последнюю серию.
Историческая максимальная серия вычисляется по всей сохранённой истории. При сменах cadence это консервативная нижняя оценка (разрывы/сомнительные смены прерывают цепочку); UI это явно обозначает.

## 4. Отбор и сортировка

По умолчанию: основной период 14д, минимум 14 полных дней; положительных дней >=80%; mean7 >0, mean14 >0, median14 >0; текущий FR >0; фактическая положительная серия >=72ч; свежие GOOD данные; активный linear USDT perpetual и доступный USDT Spot хотя бы на Binance или Bybit.
Эти пороги - гипотезы, а не подтверждённая оптимизация доходности.

Период в фильтрах 7/14/30 выбирает окно пользовательских порогов среднего, медианы и доли положительных дней. Базовые положительные mean7/mean14/median14 и минимум 14 полных дней сохраняются; выбор 30 требует GOOD 30д.
Пороги среднего/медианы включительны, но нулевой порог всё равно требует положительный результат.
Требование положительного текущего FR можно отключить; отсутствующий/stale forecast всё равно не допускается.
Переключатели Binance/Bybit ограничивают Futures venue; Spot может находиться на другой поддерживаемой бирже.
URL-фильтры не сохраняются в trading_settings. NaN/Infinity, плохие диапазоны/лимиты, огромные экспоненты отклоняются HTTP 400; техническая граница числового ввода: 0 либо модуль от 1e-16 до 1e6, плюс смысловые ограничения конкретного поля.

Детерминированный порядок: mean14 DESC, median14 DESC, доля положительных дней14 DESC, длительность серии DESC, mean30 DESC (None в конце), asset ASC, exchange/symbol/instrument ID.
Сначала выбирается лучший прошедший venue каждого актива, затем общий ТОП и limit <=30. Список не дополняется неподходящими монетами.
Числовая UI-сортировка и поиск переставляют/фильтруют уже выбранный ТОП, не запускают новый score. Asset search не является поиском по всей metadata DB.
Ни Candidate Score, ни route profitability, комиссии или балансы не являются скрытыми критериями scanner.

## 5. Данные, API и source of truth

Source of truth исторических расчётов - funding_events (реализованные выплаты) с привязкой к futures_instrument_id. Истории Binance/Bybit никогда не складываются.
Текущий индикативный FR, интервал и next funding - funding_current того же Futures ID; это не гарантированная будущая выплата.

Публичные endpoints через существующие adapters:
- Binance: GET /fapi/v1/fundingRate - fundingRate, fundingTime, symbol, optional markPrice.
- Binance: GET /fapi/v1/premiumIndex - lastFundingRate, nextFundingTime, mark/index; GET /fapi/v1/fundingInfo - текущий fundingIntervalHours.
- Bybit: GET /v5/market/funding/history?category=linear - fundingRate и fundingRateTimestamp.
- Bybit: GET /v5/market/tickers?category=linear - текущий fundingRate/nextFundingTime; GET /v5/market/instruments-info?category=linear - fundingInterval в минутах, с существующей пагинацией.
- Metadata Collector сохраняет прежние exchangeInfo/instruments-info задачи. Нажатие refresh не запускает новый полный discovery.

Биржевые строковые ставки преобразуются в Decimal без изменения масштаба; миллисекунды - в aware UTC datetime; Bybit fundingInterval /60 даёт часы. События сохраняются через прежний upsert с unique (futures_instrument_id, funding_time), DO NOTHING для существующего ключа.
Примеры реально сохранённых нормализованных API-данных (не новый HTTP-запрос): BTCUSDT Binance, 30.11.2026 08:00:00.001 UTC, rate=0.00004908; ADAUSDT Bybit, 08:00:00 UTC, rate=0.00006224.
Forecast хранится отдельно; promised observations не подмешиваются в realized events.

Описание форматов: [Binance market data](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data), [Bybit realized funding history](https://bybit-exchange.github.io/docs/v5/market/history-fund-rate).
Сами live-числа в этом отчёте получены из локальной БД, а не из документации.

## 6. Обновление, Collector и производительность

POST /coins/refresh атомарно ставит одну задачу stable-funding-refresh в существующую collector_jobs; GET /coins/refresh-status возвращает небольшой HTML-статус. HTMX опрашивает статус раз в 2 секунды и перечитывает таблицу после завершения.
Повторный POST не сбрасывает RUNNING/PENDING checkpoint. Проверено live: HTTP 200 за 0.356 с включая создание клиента, started_at сохранился.
Без JavaScript POST даёт 303 на монеты; для нового состояния требуется обычная перезагрузка страницы.
Если Collector остановлен, запрос остаётся в очереди. Web не создаёт ненадёжную fire-and-forget задачу.

Collector получает текущие snapshots отдельно по биржам, затем обрабатывает только due history инструментов с физически доступным Spot. Существующий incremental sync начинает с latest_event-12ч, ограниченного 30-дневным горизонтом; полная начальная история нужна только при её отсутствии.
Перед каждой порцией необходимость загрузки проверяется повторно, поскольку обычный Collector мог уже обновить инструмент.
Каждый завершённый инструмент сохраняет cursor. Оборванный in-flight sync повторяется идемпотентно. Используются прежние funding-current/funding-history advisory locks, API budget, retry/cooldown.
Сбой провайдера не прерывает другую биржу. Более старые snapshots ошибочного провайдера исключаются; новая успешная сохранённая ставка может восстановить свежесть. PARTIAL/error остаётся видимым, а не маскируется.

SIMPLE_TRADING_MODE=true по умолчанию: automatic Stage 5.2 ranking выключен. Observer/current/history/backfill/metadata/candidates продолжают работать. Ручной ranking не изменён.
В /ready ranking получает enabled=false и DISABLED; прежние status/error доступны как previous_status/previous_error, DB-строка не очищается. Другие ошибки не игнорируются.

Обычный GET / не делает внешних API-запросов, не загружает стаканы, не выполняет Hedge Sizing/Strategy Economics и backfill.
Metadata/current/history читаются пакетно, без запроса на каждый актив. История кэшируется по инструменту, UTC-дню и паре MAX(id)/COUNT(*); COUNT обнаруживает поздний commit меньшего ID. Неизменившаяся история не пересчитывается на каждом HTML-запросе. Свежесть forecast проверяется каждый раз.
Использованы существующие индексы funding_events по instrument/time, уникальному instrument/time и primary id. Новых индексов нет; PostgreSQL вправе выбрать последовательный проход для полного batch.

В итоговом read-only снимке: первый scan 6.327 с, повторный 0.126 с, один history load. Кэш локален процессу и восстанавливается после рестарта.
Диагностический refresh checkpoint сейчас читается сервисом и отдельно для UI; это постоянное число служебных запросов, не N+1, но их можно объединить позже.

## 7. Live smoke и состояние БД

Последний запрос обновления:
- started_at: 30.11.2026 12:09:26.377976 UTC.
- completed_at / last_success_at: 12:20:58.233045 UTC.
- status COMPLETED; duration 691.855615 с (включает ожидание locks и контролируемый перезапуск).
- current_updated=812: Binance 413, Bybit 399.
- Исходно due=475; cursor=475; реально синхронизировано 396 историй; 79 повторных загрузок не понадобились.
- Добавлена 391 выплата; errors отсутствуют; provider_failures={}.
- Точного счётчика физических HTTP-попыток нет. Подтверждены 2 вызова batch current sync и 396 вызовов history adapter. Минимум 400 успешных HTTP-запросов для этих операций; реальное число выше при пагинации/retry/оборванной операции. Поле history_pages=396 у существующего FundingHistoryService считает adapter call как 1, НЕ все внутренние HTTP-страницы.
- Observer и обычный history worker используют API параллельно в рамках прежнего общего budget; их запросы в приведённое число не включены. Для обычных GET scanner/карточки подтверждено 0 внешних вызовов.

Реальное восстановление: перед остановкой cursor=79, после штатной остановки cursor=82; started_at не изменился; /coins оставался HTTP 200, /ready вернул 503 stopped_or_stale. Новый Collector продолжил ту же задачу: наблюдались cursor=122, затем 475/COMPLETED, без сброса API budget и истории.

Итоговое состояние: /, точная карточка ALPINE/Bybit/4955, /symbols, /funding, /routes, /live, /ready - HTTP 200.
/ready: status=ok, collector=running, heartbeat age около 3.07 с; активных jobs с error нет; ranking=DISABLED с сохранённой диагностикой старого ranking errors=1.
При развёртывании до перезапуска Python новый шаблон карточки кратковременно дал UndefinedError; после загрузки согласованной версии и финального smoke HTTP 500 не обнаружены. Runtime Python reload не включён.

Browser smoke: desktop 1440x960 и mobile 390x844; 13 колонок, до 30 уникальных строк; фильтры Bybit-only/limit=12 дали 12 Bybit строк; переход сохранил Futures venue и instrument ID.
Финальная проверка: JS errors=0, переполнение документа отсутствует; сама широкая таблица имеет горизонтальную прокрутку. Кнопка disabled на время задачи и снова доступна после COMPLETED.
Изолированный тестовый Chrome закрыт; пользовательские профили не затронуты. Web/Collector оставлены запущенными вручную.

| Таблица | Записей |
|---|---:|
| symbols | 1190 |
| exchange_instruments | 5844 |
| strategy_routes | 1259 |
| funding_events | 366538 |
| funding_current | 834 |
| funding_statistics | 2502 |
| funding_sync_state | 834 |
| collector_jobs | 8 |

funding_events: период 2026-07-08 16:00:00+00:00 - 2026-11-30 12:00:00+00:00; записей без futures instrument ID: 0.
Это общий период всей БД, не доказательство такого покрытия каждого инструмента.
Миграции остаются на версии 15. В collector_jobs добавлена только одна строка задачи; структура не менялась.
Побайтовые SHA-256 fingerprint до/после совпали:
- schema (колонки/индексы/constraints/migrations): 2750e2da7d72fa1178a561b4719fd0b19f716deb7fbd313de6d046eb41667b68
- trading_settings: 11dd6bbbba255afef748c505d2f559805491d22d18ab30664cc880e9581411e4
- exchange_fee_schedules: 2fddeb66b12e89f5350badeb7e71a96205e275d447060f1dc12d0e1aff28fe1f
- exchange_capital_allocations: 84577d5dd2e275c6ce97513f6d19975fdbc69f2e6d0eed5518f03d0bacd551cb

## 8. Фактический ТОП-30

Снимок 2026-11-30T12:30:18.212870+00:00; проверено 1190 канонических активов; активных Futures venues 1361 (Binance 522, Bybit 839); прошли 148 уникальных активов, показано 30.
Значения ниже в процентах, средние/медиана - процентов за сутки, не ставок одной выплаты. 14/14 дней =100%; 13/14 =92.857143%. Серии округлены только для отчёта; фильтрация использует точные Decimal-длительности.

| № | Актив | Futures | Текущий FR, % | ч | FR 24ч, % | Средний 7д, %/д | Средний 14д, %/д | Медиана 14д, %/д | Средний 30д, %/д | Дни +/14 | Серия, д |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | ALPINE | BYBIT | 0.019063 | 4 | 0.453034 | 0.286071 | 0.330448 | 0.351689 | 0.186866 | 14/14 | 25.000 |
| 2 | PIEVERSE | BINANCE | 0.009006 | 4 | 0.166936 | 0.086220 | 0.098701 | 0.089287 | 0.089041 | 14/14 | 32.000 |
| 3 | FIGHT | BINANCE | 0.064500 | 4 | 0.955319 | 0.088308 | 0.081320 | 0.060884 | 0.084923 | 14/14 | 9.167 |
| 4 | TST | BINANCE | 0.005000 | 4 | 0.031184 | 0.065346 | 0.076949 | 0.076906 | 0.030162 | 14/14 | 19.833 |
| 5 | MAVIA | BINANCE | 0.011163 | 4 | 0.164575 | 0.080816 | 0.076795 | 0.076732 | 0.070250 | 14/14 | 8.167 |
| 6 | BAN | BINANCE | 0.005000 | 4 | 0.030000 | 0.079946 | 0.070397 | 0.062582 | 0.090291 | 14/14 | 18.167 |
| 7 | TA | BINANCE | 0.013834 | 4 | 0.110680 | 0.074473 | 0.068533 | 0.075476 | 0.109394 | 14/14 | 32.000 |
| 8 | ELSA | BINANCE | 0.005000 | 4 | 0.047091 | 0.051563 | 0.064990 | 0.039990 | 0.077030 | 14/14 | 32.000 |
| 9 | CAP | BINANCE | 0.005000 | 4 | 0.044100 | 0.047687 | 0.052782 | 0.054927 | 0.106064 | 14/14 | 32.000 |
| 10 | TURTLE | BYBIT | 0.005000 | 4 | 0.030000 | 0.063984 | 0.051639 | 0.030000 | 0.056708 | 14/14 | 31.000 |
| 11 | ETHW | BINANCE | 0.005000 | 4 | 0.062074 | 0.049822 | 0.049774 | 0.044408 | 0.042618 | 14/14 | 32.000 |
| 12 | SQD | BINANCE | 0.022790 | 4 | 0.057993 | 0.032478 | 0.049087 | 0.033826 | 0.089542 | 14/14 | 32.000 |
| 13 | FHE | BINANCE | 0.005000 | 4 | 0.063514 | 0.041525 | 0.047714 | 0.044823 | 0.063218 | 14/14 | 32.000 |
| 14 | TRIA | BINANCE | 0.005000 | 4 | 0.030000 | 0.059172 | 0.047142 | 0.034885 | 0.052018 | 14/14 | 32.000 |
| 15 | ARX | BINANCE | 0.005000 | 4 | 0.030000 | 0.036709 | 0.043010 | 0.035652 | 0.058888 | 14/14 | 32.000 |
| 16 | BSB | BYBIT | 0.005000 | 4 | 0.030000 | 0.043449 | 0.041088 | 0.033704 | 0.042086 | 14/14 | 15.000 |
| 17 | BILL | BINANCE | 0.005000 | 4 | 0.055360 | 0.051760 | 0.040771 | 0.031793 | 0.053939 | 14/14 | 8.167 |
| 18 | GOAT | BINANCE | 0.005000 | 4 | 0.030785 | 0.046497 | 0.040347 | 0.032708 | 0.050226 | 14/14 | 15.500 |
| 19 | XAN | BINANCE | 0.005000 | 4 | 0.031533 | 0.042206 | 0.039133 | 0.033158 | 0.047940 | 14/14 | 27.167 |
| 20 | STO | BYBIT | 0.005000 | 4 | 0.053487 | 0.048069 | 0.039035 | 0.030000 | 0.044924 | 14/14 | 4.500 |
| 21 | STABLE | BINANCE | 0.005000 | 4 | 0.030000 | 0.042746 | 0.038071 | 0.030000 | 0.041696 | 14/14 | 32.000 |
| 22 | ALCH | BINANCE | 0.022339 | 4 | 0.067619 | 0.034407 | 0.038064 | 0.034831 | 0.055654 | 14/14 | 32.000 |
| 23 | MAV | BYBIT | 0.010000 | 8 | 0.030000 | 0.035681 | 0.036187 | 0.030000 | 0.032887 | 14/14 | 31.667 |
| 24 | CHILLGUY | BINANCE | 0.005000 | 4 | 0.053567 | 0.046780 | 0.035769 | 0.030000 | 0.034970 | 13/14 | 8.167 |
| 25 | BR | BINANCE | 0.005000 | 4 | 0.030000 | 0.030000 | 0.032664 | 0.030000 | 0.033446 | 14/14 | 32.000 |
| 26 | HEMI | BYBIT | 0.005000 | 4 | 0.030000 | 0.030000 | 0.032549 | 0.030000 | 0.042286 | 14/14 | 32.000 |
| 27 | FLOW | BYBIT | 0.010000 | 8 | 0.030000 | 0.030062 | 0.032481 | 0.030000 | 0.030306 | 14/14 | 27.333 |
| 28 | DRIFT | BINANCE | 0.005000 | 4 | 0.030000 | 0.032143 | 0.032383 | 0.030000 | 0.031112 | 14/14 | 32.000 |
| 29 | ZEREBRO | BINANCE | 0.006564 | 4 | 0.074889 | 0.032531 | 0.032356 | 0.030000 | 0.050246 | 14/14 | 32.000 |
| 30 | IOTX | BYBIT | 0.010000 | 8 | 0.030000 | 0.030000 | 0.031664 | 0.030000 | 0.038875 | 14/14 | 31.000 |

Причины относятся к отклонённым активам, а не к отдельным venue; один актив может иметь несколько причин. Нет подтверждённого положительного значения (None/неполнота) означает провал фильтра, не сохранение нулевой ставки.

| Причина (код) | Отклонённых активов |
|---|---:|
| CURRENT_INSUFFICIENT | 467 |
| CURRENT_NOT_POSITIVE | 594 |
| CURRENT_STALE | 1 |
| HISTORY_INCOMPLETE_OR_AMBIGUOUS | 483 |
| HISTORY_STALE | 1 |
| INTERVAL_UNCERTAIN | 10 |
| MEAN_BELOW_THRESHOLD | 636 |
| MEDIAN_BELOW_THRESHOLD | 603 |
| NON_POSITIVE_MEAN_14D | 636 |
| NON_POSITIVE_MEAN_7D | 637 |
| NO_ACTIVE_FUTURES | 286 |
| NO_SPOT | 468 |
| POSITIVE_DAYS_BELOW_THRESHOLD | 720 |
| POSITIVE_STREAK_TOO_SHORT | 753 |
| RECENT_HISTORY_PARTIAL | 477 |

## 9. Независимая сверка пяти монет

Read-only REPEATABLE READ снимок 30.11.2026 12:17:41 UTC; окно [16.11.2026 00:00, 30.11.2026 00:00) UTC.
Для каждого ID отдельно SQL SUM по UTC-дням сравнивался с моделью; медиана считалась из отсортированных Decimal-сумм дней, без float percentile. Все сравнения суммы, среднего, медианы, положительных дней и количества/знака выплат прошли. У всех пяти quality14=GOOD.

| Актив / Futures / ID | Выплат +/всего | Дней +/14 | Сумма 14д, % | Среднее, %/д | Медиана, %/д | Текущая серия |
|---|---:|---:|---:|---:|---:|---|
| BTC Binance 5 | 36/42 | 13/14 | 0.159574 | 0.01139814 | 0.013094 | 23 выплаты, 176.00000028 ч |
| ADA Bybit 4937 | 25/42 | 7/14 | 0.018472 | 0.00131943 | 0.005757 | 1 выплата, 0 ч |
| SOL Bybit 5448 | 19/42 | 6/14 | -0.060178 | -0.00429843 | -0.003274 | 4 выплаты, 24 ч |
| ALPINE Bybit 4955 | 84/84 | 14/14 | 4.626276 | 0.33044829 | 0.351689 | 151 выплата, 600 ч |
| BAN Binance 4014 | 84/84 | 14/14 | 0.985556 | 0.07039686 | 0.062582 | 110 выплат, 435.99999972 ч |

ADA отклонена по доле положительных дней и длине серии; SOL - также по отрицательным mean14/median14. Положительный текущий forecast не спасает их историю.

Конкретный пример ALPINE:
- Вход: 84 realized выплаты за 14 полных UTC-дней, сумма ставок r=0.04626276.
- C14=0.04626276 доли =4.626276%.
- Avg14=0.04626276/14=0.003304482857142857... доли/сутки =0.330448285714...%/сутки.
- Median14=0.00351689 доли/сутки =0.351689%/сутки; 14 положительных дней из 14.
- Текущая серия: 151 положительная выплата, last-first=600 часов=25 дней, а не 151*4/24.
- Для контраста в итоговом снимке current FR=0.00019063 и interval=4ч: отдельная прогнозная оценка 0.00019063*24/4=0.00114378 доли/сутки =0.114378%/сутки. Это НЕ фактическое историческое среднее и не гарантированный будущий доход.
- Денежный PnL не рассчитывался: сумма ставок соответствует нормированному funding при фиксированном notional/полном участии в выплатах, не чистому результату реальной сделки.

Пример независимого SQL (параметры instrument ID/start/end, без смешивания бирж):
```sql
SELECT date_trunc('day', funding_time AT TIME ZONE 'UTC') AS day,
       SUM(funding_rate) AS rate, COUNT(*) AS events
FROM funding_events
WHERE futures_instrument_id = $1
  AND funding_time >= $2 AND funding_time < $3
GROUP BY day ORDER BY day;
```

## 10. Проверки

Окончательный код:
- pytest -q с уникальным --basetemp внутри runtime: 460 passed, 1 warning, 8.09 с.
- FUNDING_TEST_DATABASE_URL указывал только на существующую funding_terminal_verify_20261129_204226_b91530; SQL-тесты откатывали транзакции. Рабочая БД не очищалась/пересоздавалась, зависимости не устанавливались.
- ruff check . --no-cache: All checks passed!
- mypy src: Success: no issues found in 72 source files.
- git diff --check: без ошибок whitespace; предупреждения LF/CRLF от Git, не ошибки.
- Первый полный прогон встретил WinError 5 у 10 tmp_path fixtures системного temp. Они отдельно прошли 10/10 с temp в runtime; окончательный полный прогон выше уже не имеет setup errors.
- Единственное оставшееся предупреждение: StarletteDeprecationWarning о будущем переходе TestClient с httpx на httpx2; зависимости в этом Stage не менялись.

Покрыты все десять обязательных сценариев: 1ч против 8ч по фактической суточной сумме; стабильная история против forecast spike; смена интервала с сохранением суммы и PARTIAL; дневная сумма +0.03%+0.02%-0.01%=+0.04%; серия только последних двух выплат; SOL dedup/best venue; пропуск не нейтральный и разрывает серию; незавершённый день отдельно; 12 кандидатов остаются 12; stale forecast исключён.
Дополнительно: отсутствие истории/Spot, zero/negative days, дубли/conflicting timestamps, NaN/Infinity/экспоненты, детерминированные tie-breaks, кэш/поздний commit, provider error/recovery, checkpoints/locks/cancellation, simple mode/readiness, SQL schema compatibility, точный Futures ID и карточка без маршрута.
Живые отказы Binance/Bybit и массовый сетевой сбой намеренно не провоцировались; эти сценарии проверены mock-тестами, а не отключением реальных провайдеров.

## 11. Ограничения, assumptions и следующий этап

- Историческая cadence восстанавливается из выплат, не из authoritative interval-per-event. Неоднозначные окна исключаются; это может отсеять корректный актив после смены интервала. Исторический максимум серии при смешанных режимах - нижняя оценка, не доказанный точный максимум.
- Проверка полноты предполагает, что сохранённая регулярная последовательность, совпадающая с текущим interval, отражает действительный график. Систематический одинаковый пропуск без внешнего interval history может быть неотличим от реального графика.
- Native timestamp jitter влияет на точную длительность на миллисекунды; фактическая серия чуть короче 72ч не округляется вверх для фильтра.
- Freshness forecast основана на времени сохранения/next funding и existing TTL, не доказывает отсутствие задержки внутри самой биржи.
- Кэш предполагает неизменяемость прошлых rates: существующий upsert DO NOTHING. Ручной UPDATE старой записи не меняет count/max ID и без другого события/новых UTC-суток/рестарта не инвалидирует кэш. Пересмотр уже выплаченных ставок биржей этим прежним механизмом не исправляется автоматически.
- Холодный scan читает сохранённую историю целиком для longest streak и занимает около 6.3 с на текущих 366538 событиях. Кэш не межпроцессный; при росте БД этот путь требует измерений. Автоочистка/новые индексы не добавлялись.
- Неполный физический HTTP request counter - ограничение диагностики; history_pages нельзя трактовать как точный HTTP счётчик.
- Metadata availability - не гарантия исполнения: между refresh metadata возможны делистинг/изменение фильтров. Маршрут может отсутствовать в старом route registry; карточка честно показывает funding, но не выдумывает executable route.
- Поиск/числовая UI-сортировка ограничены выбранным ТОП; расширенный поиск всей metadata доступен через /symbols.
- Scanner - рейтинг funding-устойчивости, не итоговой доходности сделки. Не учитывает в отборе спред/VWAP/slippage, basis, entry/exit fees, точные балансы, hedge mismatch, margin/liquidation risk или переводы между площадками.
- Существующие комиссии/балансы в этом Stage не переподтверждались, только проверена их неизменность. Перед денежным расчётом нужны проверенные конечные Tiger fees и доступные суммы.
- Нет нового total-budget калькулятора, открытых позиций, мониторинга сделки, private API, ордеров, новых бирж и гарантированного дохода. Stage 6.1 заглушки оставлены честно неактивными.

Рекомендации Stage 6.3 (не реализованы): калькулятор только выбранного точного маршрута; свежие Spot/Futures стаканы и VWAP итоговых lot-aligned quantities; существующий Hedge Sizing/Strategy Economics с broker+exchange+market fees; явное разделение budget/margin/reserve и предположений funding/basis; fail-closed stale/invalid inputs. Прежде чем ослаблять PARTIAL-фильтр, определить способ хранения/подтверждения исторической cadence. Счётчик HTTP-попыток добавить отдельно при согласовании наблюдаемости.

## 12. Git

git status --short:
```text
 M .env.example
 M README.md
 M src/funding_terminal/config.py
 M src/funding_terminal/services/collector_service.py
 M src/funding_terminal/services/readiness_service.py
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
?? src/funding_terminal/domain/stable_funding.py
?? src/funding_terminal/repositories/stable_funding_repository.py
?? src/funding_terminal/services/stable_funding_refresh_service.py
?? src/funding_terminal/services/stable_funding_service.py
?? src/funding_terminal/web/simple_trading.py
?? src/funding_terminal/web/stable_scanner.py
?? src/funding_terminal/web/static/LICENSE-LUCIDE.txt
?? src/funding_terminal/web/static/lucide.svg
?? src/funding_terminal/web/templates/active_trade.html
?? src/funding_terminal/web/templates/coin.html
?? src/funding_terminal/web/templates/coins.html
?? src/funding_terminal/web/templates/partials/coins_content.html
?? src/funding_terminal/web/templates/partials/funding_refresh_status.html
?? src/funding_terminal/web/templates/partials/ui_icons.html
?? src/funding_terminal/web/templates/trade_history.html
?? tests/test_simple_trading_web.py
?? tests/test_stable_funding.py
?? tests/test_stable_funding_refresh.py
?? tests/test_stable_scanner_postgres.py
?? tests/test_stable_scanner_service.py
```

git diff --stat:
```text
 .env.example                                       |   2 +
 README.md                                          |  33 +++-
 src/funding_terminal/config.py                     |   1 +
 src/funding_terminal/services/collector_service.py |  14 +-
 src/funding_terminal/services/readiness_service.py |  12 +-
 src/funding_terminal/web/routes.py                 | 177 ++++++++++++++++++++-
 src/funding_terminal/web/static/app.js             |  36 ++++-
 src/funding_terminal/web/static/styles.css         | 128 ++++++++++++++-
 src/funding_terminal/web/templates/base.html       |  27 +++-
 .../web/templates/partials/settings_form.html      |  38 ++---
 tests/test_web_routes.py                           |   8 +-
 11 files changed, 437 insertions(+), 39 deletions(-)
```


Статус включает сохранённую незакоммиченную работу Stage 6.1 вместе со Stage 6.2. git diff --stat не учитывает untracked-файлы. Ничего не staged/committed/pushed в этой задаче.
