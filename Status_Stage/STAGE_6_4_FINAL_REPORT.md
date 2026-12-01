# Stage 6.4 - Trade Economics & Break-Even

Репозиторий: D:\FUNDING\app. Проверки: 2026-11-30, UTC.
Отчёт восстановлен из сохранённых результатов завершённого Stage 6.4 перед Stage 6.5; проверки не запускались повторно.

## Реализация

Экономика встроена в Simple Trade Calculator Stage 6.3. Использованы существующие Strategy Economics, Hedge Sizing, realized daily history Stage 6.2. Добавлены четыре комиссии, немедленный выход по обратным сторонам стаканов, три сценария funding, точное количество выплат, окупаемость, required funding, прогнозы 1/3/7/14/30/custom, стресс базиса и сравнение маршрутов. Все денежные величины Decimal.

Подтверждения пользователя: процентный basis = Futures/Spot - 1; будущая Spot-цена по умолчанию равна входному VWAP, изменение только явное; used capital = стоимость Spot + Futures margin; остаток Spot после комиссии округляется вниз, dust остаётся активом, не полученными USDT.

## Формулы

N = Futures quantity * entry Futures VWAP, margin = N/leverage. Funding SHORT при положительной ставке: N*r за выплату; current daily rate = r*24/interval_hours. Forecast current = N*r*число будущих выплат в (now, now+H]. HISTORICAL = N*mean_daily_14d*H, где mean_daily - среднее сумм фактически выплаченных ставок по завершённым UTC дням. Conservative = positive mean * 0.5; отрицательная история НЕ уменьшается.

Entry fees берутся из Stage 6.3. Exit fees = sellable Spot quantity * exit Spot price * Spot exit rate + Futures quantity * exit Futures price * Futures exit rate. BASE Spot fee оценивается по входной цене и учитывается один раз: в PnL используется net Spot quantity; отдельного повторного USDT-расхода нет.

Spot PnL = q_net*(S_exit-S_entry); Futures PnL = q_f*(F_entry-F_exit); basis PnL = сумма этих ног. Net = funding + basis PnL - четыре комиссии. Входной basis не гарантированная прибыль. Slippage уже в VWAP, повторно не вычитается.

ROI used = net/(gross Spot cost+margin); ROI budget=net/весь введённый бюджет. Комиссии/Order Cost/reserve отдельно от капитала позиции. fee BE = fees/daily income, только при income>0. Payments = exact ceil(fees/payment income), без округления Decimal-деления перед ceil; дата next_at+(payments-1)*interval. Нулевой/отрицательный доход не даёт конечной даты окупаемости. Required daily=fees/N/H; schedule rate=fees/N/count, только если count>0.

S_exit = S_entry*(1+explicit Spot move); F_exit=S_exit*(1+exit basis). UNCHANGED оставляет процентный basis; CONVERGENCE basis=0; ADVERSE basis=entry+0.005. Для несовпадающих количеств изменение Spot-цены сохраняет остаточный directional PnL.

Немедленный выход использует Spot bids/Futures asks и реальную глубину: execution hurdle=exit result fees+max(0,-basis PnL). Он показан отдельно, НЕ вычитается повторно из сценарного net. Dust оценивается как inventory; комиссия только с продаваемого объёма.

Пример: N=600 USDT, r=0.000225, interval=8h => 0.135 USDT/payment, 0.405 USDT/day. Fees=1.35 USDT => 10 выплат. При next через 2h BE через 74h. При H=7d funding=2.835 USDT, unchanged net=1.485 USDT. Funding считается от N, а не от margin=300 при 2x.

## Файлы и контракт

Новые: domain/trade_economics.py, partials/trade_economics.html, partials/trade_economics_comparison.html, tests/test_trade_economics.py, tests/test_trade_economics_service.py, tests/test_trade_economics_web.py.
Изменены: domain/strategy_economics.py (общий PnL/exit-price/fee контракт, старые defaults сохранены), domain/trade_calculator.py, services/strategy_economics_service.py, services/stable_funding_service.py, services/trade_calculator_service.py, web/routes.py, web/trade_calculator.py, web/static/app.js, styles.css, templates/coin.html, partials/calculator_form.html, partials/trade_result.html; связанные fixtures tests/test_trade_calculator_service.py.

TradeEconomicsResult содержит полный opening, параметры сценариев, время, costs/immediate exit, projections/paybacks, forecasts/required funding, warnings/assessments, assumptions/limitations, snapshot freshness/threshold settings. Outer projection.kind/TradeForecast.kind - источник CURRENT/HISTORICAL/CONSERVATIVE. Вложенное legacy funding_scenario=BASE: rate уже подготовлен. В среднем историческом сценарии counts только эквивалент текущего расписания, не фактические события.

Сервис prepared calculation не обращается к API. Повторные изменения Economics используют свежие books/sizing, не продлевая TTL. При изменении fees/caps/revision/current rate/interval/next time/provider failure/history day/MAXid/count выдача/копирование блокируются. Display validation использует for_copy=false; копирование for_copy=true. Условный Maker не является готовой инструкцией.

## Live smoke и проверки

2026-11-30 17:16:57.062475+00:00 - 2026-11-30 17:17:16.312720+00:00; 19.250765900011174s. 5 фактических кандидатов, 72 исхода (budget 100/500/1000/5000, x1/x2, имеющиеся Spot routes). 72 технически готовы при явно заданных paper assumptions; historical unchanged net7: 56 положительных/16 отрицательных. 14 физических book GET; 0 дополнительных Economics API. Реальные интервалы 4h/8h, 1h/2h проверены тестами. Live отрицательный current не встретился; zero/negative покрыты тестами.

Paper assumptions: cross-asset identity confirmed и Bybit Non-VIP rate=0.00055. Это НЕ подтверждение реального счёта пользователя. Fees/caps в БД не изменялись.

### Пять примеров: B=1000, reserve=100, leverage=1, Taker

#### ALPINE: BINANCE Spot -> BYBIT Perp, FI 4955

Spot VWAP 0.2458654425437976; Futures VWAP см. снимок ниже.

```json
{
  "asset": "ALPINE",
  "spot": "BINANCE",
  "future": "BYBIT",
  "fi": 4955,
  "at": "2026-11-30 17:17:05.910064+00:00",
  "gross_spot": "1839.14",
  "net_spot": "1837.944559",
  "future_qty": "1837.9",
  "future_notional": "446.97677",
  "margin": "446.97677",
  "used_capital": "899.15774",
  "allocated": "999.98464702",
  "unused": "0.01535298",
  "spot_entry_fee": "0.29391763",
  "future_entry_fee": "0.33523258",
  "spot_exit_fee": "0.29372586",
  "future_exit_fee": "0.33523258",
  "total_fees": "1.25810864",
  "spot_vwap": "0.2458654425437976",
  "future_vwap": "0.2431997225093857",
  "spot_notional": "452.18097",
  "sell_qty": "1837.94",
  "dust": "0.004559",
  "immediate_pnl": "-6.13637817",
  "execution_drag": "4.87940997",
  "funding": [
    {
      "kind": "CURRENT",
      "daily_percent": "0.378978",
      "rate_percent": "0.063163",
      "payment_income": "0.28232394",
      "daily_income": "1.69394362",
      "payments": 5,
      "days": "0.74270987",
      "at": "2026-12-01 12:00:00+00:00",
      "execution_days": "3.62253978"
    },
    {
      "kind": "HISTORICAL",
      "daily_percent": "0.33044829",
      "rate_percent": "0.05507471",
      "payment_income": "0.24617118",
      "daily_income": "1.47702707",
      "payments": 6,
      "days": "0.85178441",
      "at": "2026-12-01 16:00:00+00:00",
      "execution_days": "4.15454684"
    },
    {
      "kind": "CONSERVATIVE",
      "daily_percent": "0.16522414",
      "rate_percent": "0.02753736",
      "payment_income": "0.12308559",
      "daily_income": "0.73851354",
      "payments": 11,
      "days": "1.70356883",
      "at": "2026-12-02 12:00:00+00:00",
      "execution_days": "8.30909368"
    }
  ],
  "forecasts": [
    {
      "kind": "CURRENT",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "1.69394362",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "0.43583498",
      "roi_budget_percent": "0.0435835",
      "roi_used_percent": "0.04847147"
    },
    {
      "kind": "CURRENT",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "5.08183087",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "3.82372223",
      "roi_budget_percent": "0.38237222",
      "roi_used_percent": "0.425256"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "11.85760536",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "10.59949672",
      "roi_budget_percent": "1.05994967",
      "roi_used_percent": "1.17882505"
    },
    {
      "kind": "CURRENT",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "23.71521073",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "22.45710209",
      "roi_budget_percent": "2.24571021",
      "roi_used_percent": "2.4975709"
    },
    {
      "kind": "CURRENT",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "50.8183087",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "49.56020006",
      "roi_budget_percent": "4.95602001",
      "roi_used_percent": "5.51184713"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-4.89932685",
      "fees": "1.26178314",
      "net": "5.69649538",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25938048",
      "fees": "1.25980318",
      "net": "8.3384217",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "1.47702707",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "0.21891843",
      "roi_budget_percent": "0.02189184",
      "roi_used_percent": "0.02434706"
    },
    {
      "kind": "HISTORICAL",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "4.43108122",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "3.17297258",
      "roi_budget_percent": "0.31729726",
      "roi_used_percent": "0.35288275"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "10.33918952",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "9.08108088",
      "roi_budget_percent": "0.90810809",
      "roi_used_percent": "1.00995415"
    },
    {
      "kind": "HISTORICAL",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "20.67837904",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "19.4202704",
      "roi_budget_percent": "1.94202704",
      "roi_used_percent": "2.15982909"
    },
    {
      "kind": "HISTORICAL",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "44.31081222",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "43.05270358",
      "roi_budget_percent": "4.30527036",
      "roi_used_percent": "4.78811466"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-4.89932685",
      "fees": "1.26178314",
      "net": "4.17807953",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25938048",
      "fees": "1.25980318",
      "net": "6.82000586",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.73851354",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "-0.5195951",
      "roi_budget_percent": "-0.05195951",
      "roi_used_percent": "-0.05778687"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "2.21554061",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "0.95743197",
      "roi_budget_percent": "0.0957432",
      "roi_used_percent": "0.10648098"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "5.16959476",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "3.91148612",
      "roi_budget_percent": "0.39114861",
      "roi_used_percent": "0.43501668"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "10.33918952",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "9.08108088",
      "roi_budget_percent": "0.90810809",
      "roi_used_percent": "1.00995415"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "22.15540611",
      "basis_pnl": "0",
      "fees": "1.25810864",
      "net": "20.89729747",
      "roi_budget_percent": "2.08972975",
      "roi_used_percent": "2.32409693"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-4.89932685",
      "fees": "1.26178314",
      "net": "-0.99151523",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25938048",
      "fees": "1.25980318",
      "net": "1.6504111",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    }
  ]
}
```

#### PIEVERSE: BYBIT Spot -> BINANCE Perp, FI 4276

Spot VWAP 3.7176166666666667; Futures VWAP см. снимок ниже.

```json
{
  "asset": "PIEVERSE",
  "spot": "BYBIT",
  "future": "BINANCE",
  "fi": 4276,
  "at": "2026-11-30 17:17:08.171542+00:00",
  "gross_spot": "120",
  "net_spot": "119.958",
  "future_qty": "120",
  "future_notional": "446.5163",
  "margin": "446.5163",
  "used_capital": "892.6303",
  "allocated": "992.7865807",
  "unused": "7.2134193",
  "spot_entry_fee": "0.1561399",
  "future_entry_fee": "0.1562807",
  "spot_exit_fee": "0.15600978",
  "future_exit_fee": "0.1562807",
  "total_fees": "0.62471109",
  "spot_vwap": "3.7176166666666667",
  "future_vwap": "3.7209691666666667",
  "spot_notional": "446.114",
  "sell_qty": "119.9",
  "dust": "0.058",
  "immediate_pnl": "-1.66706259",
  "execution_drag": "1.0425099",
  "funding": [
    {
      "kind": "CURRENT",
      "daily_percent": "0.159624",
      "rate_percent": "0.026604",
      "payment_income": "0.1187912",
      "daily_income": "0.71274718",
      "payments": 6,
      "days": "0.87648343",
      "at": "2026-12-01 16:00:00+00:00",
      "execution_days": "2.33892556"
    },
    {
      "kind": "HISTORICAL",
      "daily_percent": "0.09870086",
      "rate_percent": "0.01645014",
      "payment_income": "0.07345257",
      "daily_income": "0.44071542",
      "payments": 9,
      "days": "1.41749317",
      "at": "2026-12-02 04:00:00+00:00",
      "execution_days": "3.78262827"
    },
    {
      "kind": "CONSERVATIVE",
      "daily_percent": "0.04935043",
      "rate_percent": "0.00822507",
      "payment_income": "0.03672628",
      "daily_income": "0.22035771",
      "payments": 18,
      "days": "2.83498635",
      "at": "2026-12-03 16:00:00+00:00",
      "execution_days": "7.56525655"
    }
  ],
  "forecasts": [
    {
      "kind": "CURRENT",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.71274718",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "0.08803609",
      "roi_budget_percent": "0.00880361",
      "roi_used_percent": "0.00986255"
    },
    {
      "kind": "CURRENT",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "2.13824154",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "1.51353044",
      "roi_budget_percent": "0.15135304",
      "roi_used_percent": "0.16955849"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "4.98923025",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "4.36451916",
      "roi_budget_percent": "0.43645192",
      "roi_used_percent": "0.48895037"
    },
    {
      "kind": "CURRENT",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "9.9784605",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "9.35374941",
      "roi_budget_percent": "0.93537494",
      "roi_used_percent": "1.04788616"
    },
    {
      "kind": "CURRENT",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "21.38241536",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "20.75770427",
      "roi_budget_percent": "2.07577043",
      "roi_used_percent": "2.32545369"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "0.4023",
      "fees": "0.62457029",
      "net": "4.76695996",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.23057",
      "fees": "0.62549179",
      "net": "2.13316846",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.44071542",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "-0.18399568",
      "roi_budget_percent": "-0.01839957",
      "roi_used_percent": "-0.02061275"
    },
    {
      "kind": "HISTORICAL",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "1.32214625",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "0.69743515",
      "roi_budget_percent": "0.06974352",
      "roi_used_percent": "0.07813259"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "3.08500791",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "2.46029681",
      "roi_budget_percent": "0.24602968",
      "roi_used_percent": "0.27562327"
    },
    {
      "kind": "HISTORICAL",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "6.17001582",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "5.54530472",
      "roi_budget_percent": "0.55453047",
      "roi_used_percent": "0.62123196"
    },
    {
      "kind": "HISTORICAL",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "13.22146246",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "12.59675137",
      "roi_budget_percent": "1.25967514",
      "roi_used_percent": "1.41119469"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "0.4023",
      "fees": "0.62457029",
      "net": "2.86273762",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.23057",
      "fees": "0.62549179",
      "net": "0.22894611",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.22035771",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "-0.40435339",
      "roi_budget_percent": "-0.04043534",
      "roi_used_percent": "-0.04529909"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "0.66107312",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "0.03636203",
      "roi_budget_percent": "0.0036362",
      "roi_used_percent": "0.00407358"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "1.54250395",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "0.91779286",
      "roi_budget_percent": "0.09177929",
      "roi_used_percent": "0.10281892"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "3.08500791",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "2.46029681",
      "roi_budget_percent": "0.24602968",
      "roi_used_percent": "0.27562327"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "6.61073123",
      "basis_pnl": "0",
      "fees": "0.62471109",
      "net": "5.98602014",
      "roi_budget_percent": "0.59860201",
      "roi_used_percent": "0.67060463"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "0.4023",
      "fees": "0.62457029",
      "net": "1.32023367",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.23057",
      "fees": "0.62549179",
      "net": "-1.31355784",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    }
  ]
}
```

#### FIGHT: BYBIT Spot -> BYBIT Perp, FI 5153

Spot VWAP 0.022402; Futures VWAP см. снимок ниже.

```json
{
  "asset": "FIGHT",
  "spot": "BYBIT",
  "future": "BYBIT",
  "fi": 5153,
  "at": "2026-11-30 17:17:10.382577+00:00",
  "gross_spot": "20002.5",
  "net_spot": "19995.499125",
  "future_qty": "20000",
  "future_notional": "451.06849",
  "margin": "451.06849",
  "used_capital": "899.164495",
  "allocated": "999.99897171",
  "unused": "0.00102829",
  "spot_entry_fee": "0.1568336",
  "future_entry_fee": "0.33830137",
  "spot_exit_fee": "0.15677793",
  "future_exit_fee": "0.33830137",
  "total_fees": "0.99021427",
  "spot_vwap": "0.022402",
  "future_vwap": "0.0225534245",
  "spot_notional": "448.096005",
  "sell_qty": "19995.4",
  "dust": "0.099125",
  "immediate_pnl": "-2.53811068",
  "execution_drag": "1.54783906",
  "funding": [
    {
      "kind": "CURRENT",
      "daily_percent": "0.782304",
      "rate_percent": "0.130384",
      "payment_income": "0.58812114",
      "daily_income": "3.52872684",
      "payments": 2,
      "days": "0.28061517",
      "at": "2026-12-01 00:00:00+00:00",
      "execution_days": "0.71927094"
    },
    {
      "kind": "HISTORICAL",
      "daily_percent": "0.03217029",
      "rate_percent": "0.00536171",
      "payment_income": "0.024185",
      "daily_income": "0.14511002",
      "payments": 41,
      "days": "6.82388615",
      "at": "2026-12-07 12:00:00+00:00",
      "execution_days": "17.49093997"
    },
    {
      "kind": "CONSERVATIVE",
      "daily_percent": "0.01608514",
      "rate_percent": "0.00268086",
      "payment_income": "0.0120925",
      "daily_income": "0.07255501",
      "payments": 82,
      "days": "13.6477723",
      "at": "2026-12-14 08:00:00+00:00",
      "execution_days": "34.98187994"
    }
  ],
  "forecasts": [
    {
      "kind": "CURRENT",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "3.52872684",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "2.53851257",
      "roi_budget_percent": "0.25385126",
      "roi_used_percent": "0.28231904"
    },
    {
      "kind": "CURRENT",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "10.58618052",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "9.59596625",
      "roi_budget_percent": "0.95959663",
      "roi_used_percent": "1.0672092"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "24.70108788",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "23.71087361",
      "roi_budget_percent": "2.37108736",
      "roi_used_percent": "2.63698953"
    },
    {
      "kind": "CURRENT",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "49.40217576",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "48.41196149",
      "roi_budget_percent": "4.84119615",
      "roi_used_percent": "5.38410511"
    },
    {
      "kind": "CURRENT",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "105.8618052",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "104.87159093",
      "roi_budget_percent": "10.48715909",
      "roi_used_percent": "11.66322642"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "3.02849",
      "fees": "0.9879429",
      "net": "26.74163498",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.2402",
      "fees": "0.99189442",
      "net": "21.46899346",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.14511002",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "-0.84510425",
      "roi_budget_percent": "-0.08451042",
      "roi_used_percent": "-0.09398772"
    },
    {
      "kind": "HISTORICAL",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "0.43533007",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "-0.5548842",
      "roi_budget_percent": "-0.05548842",
      "roi_used_percent": "-0.06171109"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "1.01577015",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "0.02555588",
      "roi_budget_percent": "0.00255559",
      "roi_used_percent": "0.00284218"
    },
    {
      "kind": "HISTORICAL",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "2.03154031",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "1.04132604",
      "roi_budget_percent": "0.1041326",
      "roi_used_percent": "0.1158104"
    },
    {
      "kind": "HISTORICAL",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "4.35330066",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "3.36308639",
      "roi_budget_percent": "0.33630864",
      "roi_used_percent": "0.37402349"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "3.02849",
      "fees": "0.9879429",
      "net": "3.05631725",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.2402",
      "fees": "0.99189442",
      "net": "-2.21632427",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.07255501",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "-0.91765926",
      "roi_budget_percent": "-0.09176593",
      "roi_used_percent": "-0.10205688"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "0.21766503",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "-0.77254924",
      "roi_budget_percent": "-0.07725492",
      "roi_used_percent": "-0.08591857"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "0.50788508",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "-0.48232919",
      "roi_budget_percent": "-0.04823292",
      "roi_used_percent": "-0.05364193"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "1.01577015",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "0.02555588",
      "roi_budget_percent": "0.00255559",
      "roi_used_percent": "0.00284218"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "2.17665033",
      "basis_pnl": "0",
      "fees": "0.99021427",
      "net": "1.18643606",
      "roi_budget_percent": "0.11864361",
      "roi_used_percent": "0.13194872"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "3.02849",
      "fees": "0.9879429",
      "net": "2.54843217",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.2402",
      "fees": "0.99189442",
      "net": "-2.72420934",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    }
  ]
}
```

#### TST: BINANCE Spot -> BINANCE Perp, FI 4071

Spot VWAP 0.0107339326835379; Futures VWAP см. снимок ниже.

```json
{
  "asset": "TST",
  "spot": "BINANCE",
  "future": "BINANCE",
  "fi": 4071,
  "at": "2026-11-30 17:17:13.107048+00:00",
  "gross_spot": "41992.7",
  "net_spot": "41965.404745",
  "future_qty": "41965",
  "future_notional": "449.08675",
  "margin": "449.08675",
  "used_capital": "899.833565",
  "allocated": "999.99074536",
  "unused": "0.00925464",
  "spot_entry_fee": "0.29298543",
  "future_entry_fee": "0.15718036",
  "spot_exit_fee": "0.29279496",
  "future_exit_fee": "0.15718036",
  "total_fees": "0.90014111",
  "spot_vwap": "0.0107339326835379",
  "future_vwap": "0.0107014595496247",
  "spot_notional": "450.746815",
  "sell_qty": "41965.4",
  "dust": "0.004745",
  "immediate_pnl": "-2.85593832",
  "execution_drag": "1.95629075",
  "funding": [
    {
      "kind": "CURRENT",
      "daily_percent": "0.03",
      "rate_percent": "0.005",
      "payment_income": "0.02245434",
      "daily_income": "0.13472602",
      "payments": 41,
      "days": "6.6812712",
      "at": "2026-12-07 12:00:00+00:00",
      "execution_days": "21.1981191"
    },
    {
      "kind": "HISTORICAL",
      "daily_percent": "0.07694857",
      "rate_percent": "0.01282476",
      "payment_income": "0.05759431",
      "daily_income": "0.34556584",
      "payments": 16,
      "days": "2.60483245",
      "at": "2026-12-03 08:00:00+00:00",
      "execution_days": "8.26452735"
    },
    {
      "kind": "CONSERVATIVE",
      "daily_percent": "0.03847429",
      "rate_percent": "0.00641238",
      "payment_income": "0.02879715",
      "daily_income": "0.17278292",
      "payments": 32,
      "days": "5.20966491",
      "at": "2026-12-06 00:00:00+00:00",
      "execution_days": "16.52905469"
    }
  ],
  "forecasts": [
    {
      "kind": "CURRENT",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.13472602",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "-0.76541509",
      "roi_budget_percent": "-0.07654151",
      "roi_used_percent": "-0.08506185"
    },
    {
      "kind": "CURRENT",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "0.40417808",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "-0.49596304",
      "roi_budget_percent": "-0.0495963",
      "roi_used_percent": "-0.0551172"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "0.94308218",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "0.04294106",
      "roi_budget_percent": "0.00429411",
      "roi_used_percent": "0.00477211"
    },
    {
      "kind": "CURRENT",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "1.88616435",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "0.98602324",
      "roi_budget_percent": "0.09860232",
      "roi_used_percent": "0.1095784"
    },
    {
      "kind": "CURRENT",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "4.04178075",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "3.14163964",
      "roi_budget_percent": "0.31416396",
      "roi_used_percent": "0.34913564"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-1.36273506",
      "fees": "0.90061807",
      "net": "-1.32027096",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25224743",
      "fees": "0.9009294",
      "net": "-2.21009465",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.34556584",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "-0.55457527",
      "roi_budget_percent": "-0.05545753",
      "roi_used_percent": "-0.06163087"
    },
    {
      "kind": "HISTORICAL",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "1.03669752",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "0.1365564",
      "roi_budget_percent": "0.01365564",
      "roi_used_percent": "0.01517574"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "2.41896087",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "1.51881976",
      "roi_budget_percent": "0.15188198",
      "roi_used_percent": "0.16878896"
    },
    {
      "kind": "HISTORICAL",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "4.83792174",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "3.93778063",
      "roi_budget_percent": "0.39377806",
      "roi_used_percent": "0.43761211"
    },
    {
      "kind": "HISTORICAL",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "10.36697516",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "9.46683405",
      "roi_budget_percent": "0.9466834",
      "roi_used_percent": "1.05206501"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-1.36273506",
      "fees": "0.90061807",
      "net": "0.15560774",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25224743",
      "fees": "0.9009294",
      "net": "-0.73421595",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.17278292",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "-0.72735819",
      "roi_budget_percent": "-0.07273582",
      "roi_used_percent": "-0.08083253"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "0.51834876",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "-0.38179235",
      "roi_budget_percent": "-0.03817924",
      "roi_used_percent": "-0.04242922"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "1.20948044",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "0.30933932",
      "roi_budget_percent": "0.03093393",
      "roi_used_percent": "0.03437739"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "2.41896087",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "1.51881976",
      "roi_budget_percent": "0.15188198",
      "roi_used_percent": "0.16878896"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "5.18348758",
      "basis_pnl": "0",
      "fees": "0.90014111",
      "net": "4.28334647",
      "roi_budget_percent": "0.42833465",
      "roi_used_percent": "0.47601541"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-1.36273506",
      "fees": "0.90061807",
      "net": "-1.0538727",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25224743",
      "fees": "0.9009294",
      "net": "-1.94369639",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    }
  ]
}
```

#### MAV: BINANCE Spot -> BYBIT Perp, FI 5282

Spot VWAP 0.0065425790856695; Futures VWAP см. снимок ниже.

```json
{
  "asset": "MAV",
  "spot": "BINANCE",
  "future": "BYBIT",
  "fi": 5282,
  "at": "2026-11-30 17:17:15.815524+00:00",
  "gross_spot": "68881",
  "net_spot": "68836.22735",
  "future_qty": "68836",
  "future_notional": "448.501152",
  "margin": "448.501152",
  "used_capital": "899.160542",
  "allocated": "999.99026913",
  "unused": "0.00973087",
  "spot_entry_fee": "0.2929286",
  "future_entry_fee": "0.33637586",
  "spot_exit_fee": "0.29273723",
  "future_exit_fee": "0.33637586",
  "total_fees": "1.25841756",
  "spot_vwap": "0.0065425790856695",
  "future_vwap": "0.0065155028182928",
  "spot_notional": "450.65939",
  "sell_qty": "68836",
  "dust": "0.22735",
  "immediate_pnl": "-4.12702115",
  "execution_drag": "2.86862807",
  "funding": [
    {
      "kind": "CURRENT",
      "daily_percent": "0.03",
      "rate_percent": "0.01",
      "payment_income": "0.04485012",
      "daily_income": "0.13455035",
      "payments": 29,
      "days": "9.35276352",
      "at": "2026-12-10 08:00:00+00:00",
      "execution_days": "30.67269082"
    },
    {
      "kind": "HISTORICAL",
      "daily_percent": "0.03618729",
      "rate_percent": "0.01206243",
      "payment_income": "0.05410013",
      "daily_income": "0.16230039",
      "payments": 24,
      "days": "7.75363226",
      "at": "2026-12-08 16:00:00+00:00",
      "execution_days": "25.42828804"
    },
    {
      "kind": "CONSERVATIVE",
      "daily_percent": "0.01809364",
      "rate_percent": "0.00603121",
      "payment_income": "0.02705007",
      "daily_income": "0.0811502",
      "payments": 47,
      "days": "15.50726451",
      "at": "2026-12-16 08:00:00+00:00",
      "execution_days": "50.85657609"
    }
  ],
  "forecasts": [
    {
      "kind": "CURRENT",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.13455035",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-1.12386722",
      "roi_budget_percent": "-0.11238672",
      "roi_used_percent": "-0.12499072"
    },
    {
      "kind": "CURRENT",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "0.40365104",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-0.85476653",
      "roi_budget_percent": "-0.08547665",
      "roi_used_percent": "-0.09506273"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "0.94185242",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-0.31656515",
      "roi_budget_percent": "-0.03165651",
      "roi_used_percent": "-0.03520674"
    },
    {
      "kind": "CURRENT",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "1.88370484",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "0.62528727",
      "roi_budget_percent": "0.06252873",
      "roi_used_percent": "0.06954123"
    },
    {
      "kind": "CURRENT",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "4.03651037",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "2.7780928",
      "roi_budget_percent": "0.27780928",
      "roi_used_percent": "0.30896516"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-1.86382194",
      "fees": "1.25981543",
      "net": "-2.18178495",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CURRENT",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25182487",
      "fees": "1.26010643",
      "net": "-2.57007888",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.16230039",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-1.09611717",
      "roi_budget_percent": "-0.10961172",
      "roi_used_percent": "-0.1219045"
    },
    {
      "kind": "HISTORICAL",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "0.48690118",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-0.77151638",
      "roi_budget_percent": "-0.07715164",
      "roi_used_percent": "-0.08580407"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "1.13610275",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-0.12231481",
      "roi_budget_percent": "-0.01223148",
      "roi_used_percent": "-0.01360322"
    },
    {
      "kind": "HISTORICAL",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "2.27220551",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "1.01378794",
      "roi_budget_percent": "0.10137879",
      "roi_used_percent": "0.11274827"
    },
    {
      "kind": "HISTORICAL",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "4.8690118",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "3.61059423",
      "roi_budget_percent": "0.36105942",
      "roi_used_percent": "0.40155168"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-1.86382194",
      "fees": "1.25981543",
      "net": "-1.98753462",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "HISTORICAL",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25182487",
      "fees": "1.26010643",
      "net": "-2.37582855",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 1,
      "basis": "UNCHANGED",
      "funding": "0.0811502",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-1.17726737",
      "roi_budget_percent": "-0.11772674",
      "roi_used_percent": "-0.13092961"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 3,
      "basis": "UNCHANGED",
      "funding": "0.24345059",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-1.01496697",
      "roi_budget_percent": "-0.1014967",
      "roi_used_percent": "-0.11287939"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "UNCHANGED",
      "funding": "0.56805138",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-0.69036619",
      "roi_budget_percent": "-0.06903662",
      "roi_used_percent": "-0.07677897"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 14,
      "basis": "UNCHANGED",
      "funding": "1.13610275",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "-0.12231481",
      "roi_budget_percent": "-0.01223148",
      "roi_used_percent": "-0.01360322"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 30,
      "basis": "UNCHANGED",
      "funding": "2.4345059",
      "basis_pnl": "0",
      "fees": "1.25841756",
      "net": "1.17608834",
      "roi_budget_percent": "0.11760883",
      "roi_used_percent": "0.13079848"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "CONVERGENCE",
      "funding": "-",
      "basis_pnl": "-1.86382194",
      "fees": "1.25981543",
      "net": "-2.555586",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    },
    {
      "kind": "CONSERVATIVE",
      "days": 7,
      "basis": "ADVERSE",
      "funding": "-",
      "basis_pnl": "-2.25182487",
      "fees": "1.26010643",
      "net": "-2.94387993",
      "roi_budget_percent": "-",
      "roi_used_percent": "-"
    }
  ]
}
```

## Результаты верификации

- Полный pytest: 572 passed, 1 Starlette/httpx deprecation warning, 10.84s, отдельная verification DB, rollback.
- ruff check .: All checks passed.
- mypy src: Success, 78 source files.
- git diff --check: exit 0.
- После полного pass добавлены только явные metadata assumptions/limitations в DTO и assert: 27 targeted tests passed (0.81s), targeted ruff/mypy clean. Полный набор после этих metadata не повторялся.
- Exact ceil дополнительно сверён с 432 сохранёнными paybacks, без API.
- Browser desktop 1440x960/mobile 390x844: calculator/economics/compare/tabs, input invalidation, TTL, Maker no-copy, copy server guard; JS/app HTTP errors 0, overflow false. Sizing reused; expiry не продлён. Clipboard проверен interceptor, системный clipboard не изменялся. Browser offline/native clipboard не проверялись.
- HTTP 200: /live,/ready,/,/coins/ALPINE,/settings,/symbols,/funding,/routes,/routes/173 и обычный non-HTMX calculate POST. Web PID 19136 на :8000; Collector heartbeat RUNNING в последнем снимке.

## Данные, API и настройки

Schema version15, migrations/schema не изменены. Public Binance/Bybit order books, сохранённые funding_current и realized funding_events. Funding source всегда FI/venue Futures, не Spot. Настройки: market stale10s; current funding stale180s; hedge tolerance0.001; adverse basis0.005; marginal return0.001; metadata21600s. В unit fixtures допустимо stale300s, не путать с runtime180.

Funding=position value*rate подтверждён официальными [Binance](https://www.binance.com/en/support/faq/detail/360033525031) и [Bybit](https://www.bybit.com/en/help-center/article/Funding-fee-calculation). Entry notional - лишь planning approximation, реальная mark value может меняться.

Before/after schema и финансовые hashes совпали:
```json
{
  "schema": "55a2719a77d170da32a3423c06ad2fbad647dcb301d41dcc50c6ed5747c7308e",
  "trading_settings": "11dd6bbbba255afef748c505d2f559805491d22d18ab30664cc880e9581411e4",
  "exchange_fee_schedules": "2fddeb66b12e89f5350badeb7e71a96205e275d447060f1dc12d0e1aff28fe1f",
  "exchange_capital_allocations": "84577d5dd2e275c6ce97513f6d19975fdbc69f2e6d0eed5518f03d0bacd551cb",
  "migration_version": 15
}
```

Collector продолжает обычные публичные записи, весь DB не замораживался. Нет orders/private API, positions, portfolio/monitoring, новых зависимостей или удаления данных. Commit/push не выполнялись.

## Ограничения

- Неизвестны реальные fills, account balances и действующие пользовательские fees; это прогноз, не account verification.
- Fee-only unchanged forecast не равен сегодняшнему executable exit. ALPINE: funding7=10.339189518; fee-only net=9.081080877; execution hurdle=6.1363781655 => альтернативный funding-hurdle=4.20281135254 USDT. Различаются условия, не две суммы одного net.
- Future funding/schedule/mark/basis/liquidity неизвестны. Нет liquidation/collateral/other positions модели, borrow не применяется к покупке собственного Spot.
- Maker условный. Exit dust остаётся активом. Неполная immediate liquidity запрещает copy; будущие price scenarios могут остаться условными, не fake executable.
- Existing filters не покрывают все MARKET_LOT_SIZE/max tiers/reduce-only/Tiger особенности. Aliases/unknown multipliers блокируются, cross identity ручная.
- MAXid/count/day invalidation не обнаружит ручной UPDATE старого realized event: ingestion предполагает immutable, коррекции требуют invalidate/restart.
- Tiny Decimal roundtrip residual порядка 2.4e-25 USDT возможен в basis; не экономически значимый доход.
- Legacy advanced engine сохраняет прежние defaults per-event/old conservative/entry-notional exit fees/totalavailable ROI. Сравнение требует одинаковых входных предположений.
- Для отсутствующего расписания нельзя трактовать legacy auxiliary zero counts как реальные выплаты: nullable projection/payback и daily rate определяют доступность.
- Никакого резервирования между несколькими ручными сделками. Near-settlement 5min warning - эвристика, не гарантия начисления.

## Материалы

runtime/stage64-live-results.json; runtime/stage64-ui/browser-report.json и desktop/mobile screenshots (ignored Git). Этот отчёт сохраняет основную фактическую информацию. Stage 6.4 завершён; Stage 6.5 в рамках этой работы не реализовывался.
