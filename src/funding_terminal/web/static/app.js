function formatNumber(value, suffix = "") {
  if (!Number.isFinite(value)) {
    return `-${suffix}`;
  }
  const fixed = value.toFixed(8).replace(/\.?0+$/, "");
  return `${fixed}${suffix}`;
}

function initSettingsPreview() {
  const form = document.querySelector("[data-settings-form]");
  if (!form || form.dataset.previewBound === "true") {
    return;
  }
  form.dataset.previewBound = "true";

  const readNumber = (name) => Number(form.elements[name]?.value || 0);
  const write = (key, value, suffix = "") => {
    const target = form.querySelector(`[data-derived="${key}"]`);
    if (target) {
      target.textContent = formatNumber(value, suffix);
    }
  };

  const update = () => {
    const binanceSpot = readNumber("binance_spot_capital");
    const binanceFutures = readNumber("binance_futures_capital");
    const bybitSpot = readNumber("bybit_spot_capital");
    const bybitFutures = readNumber("bybit_futures_capital");
    const leverage = Number(form.elements.futures_leverage?.value || 1);

    const binanceTotal = binanceSpot + binanceFutures;
    const bybitTotal = bybitSpot + bybitFutures;
    write("binance_total", binanceTotal);
    write("bybit_total", bybitTotal);
    write("total_capital", binanceTotal + bybitTotal);
    write("total_futures_capacity", (binanceFutures + bybitFutures) * leverage);
  };

  form.addEventListener("input", update);
  form.addEventListener("change", update);
  form.addEventListener("invalid", (event) => {
    let section = event.target.closest("details");
    while (section) {
      section.open = true;
      section = section.parentElement?.closest("details");
    }
  }, true);
  update();
}

function initPageEnhancements() {
  initSettingsPreview();
  initTradeCalculator();
  initTradeResult();
  initTradeRegistration();
  const refreshButton = document.getElementById("funding-refresh-button");
  if (refreshButton) {
    refreshButton.disabled = Boolean(document.querySelector("[data-refresh-running]"));
  }
  document.querySelectorAll("[data-busy-form]").forEach((form) => {
    if (form.dataset.busyBound === "true") return;
    form.dataset.busyBound = "true";
    form.addEventListener("submit", () => {
      form.setAttribute("aria-busy", "true");
      const error = document.getElementById("ui-network-error");
      if (error) error.hidden = true;
    });
  });
}

const tradeFormFields = [
  "total_budget", "spot_exchange", "futures_instrument_id", "leverage", "reserve_percent",
  "spot_execution", "futures_execution", "cross_asset_confirmed",
  "bybit_order_cost_fee_percent", "bybit_order_cost_confirmed",
  "spot_exit_execution", "futures_exit_execution", "conservative_percent",
  "holding_days", "desired_break_even_days", "adverse_basis_percent", "exit_spot_move_percent",
].sort();

function initTradeRegistration() {
  document.querySelectorAll("time[data-local-time]").forEach((element) => {
    const at = new Date(element.dateTime);
    if (!Number.isNaN(at.getTime())) {
      element.textContent = new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium", timeStyle: "long",
      }).format(at);
      element.title = element.dateTime;
    }
  });
  const form = document.querySelector("[data-registration-form]");
  if (!form || form.dataset.registrationBound === "true") return;
  form.dataset.registrationBound = "true";
  const pad = (value) => String(value).padStart(2, "0");
  const localOffset = (date) => {
    const minutes = -date.getTimezoneOffset();
    return `${minutes < 0 ? "-" : "+"}${pad(Math.floor(Math.abs(minutes) / 60))}:${pad(Math.abs(minutes) % 60)}`;
  };
  form.querySelectorAll("[data-registration-time]").forEach((input) => {
    const offset = form.elements[`${input.name}_offset`];
    if (!offset) return;
    // Explicit ISO times come from saved UTC facts. New user input is local;
    // the offset is calculated for that date, including DST, not today's offset.
    if (input.dataset.utcValue) {
      const at = new Date(input.dataset.utcValue);
      if (!Number.isNaN(at.getTime())) {
        input.value = `${at.getFullYear()}-${pad(at.getMonth() + 1)}-${pad(at.getDate())}T${pad(at.getHours())}:${pad(at.getMinutes())}:${pad(at.getSeconds())}`;
        offset.value = localOffset(at);
      }
    } else if (!input.value) offset.value = localOffset(new Date());
    input.addEventListener("change", () => {
      const at = new Date(input.value);
      if (!Number.isNaN(at.getTime())) offset.value = localOffset(at);
    });
  });
  const invalidate = () => {
    const confirm = document.querySelector("[data-registration-confirm]");
    if (!confirm) return;
    confirm.querySelector('[type="submit"]').disabled = true;
    confirm.querySelector("[data-registration-changed]").hidden = false;
  };
  form.addEventListener("input", invalidate);
  form.addEventListener("change", invalidate);
}

function tradeInputSignature(form) {
  const values = Object.fromEntries(new FormData(form));
  return JSON.stringify(tradeFormFields.map((name) => [name, String(values[name] ?? "")]));
}

function staleTradeResult(reason = "Параметры изменились. Рассчитайте заново.") {
  const output = document.querySelector("[data-calculation-output]");
  if (!output) return;
  output.dataset.invalid = "true";
  clearTimeout(output.expiryTimer);
  clearTimeout(output.validationTimer);
  const note = output.querySelector("[data-calculation-stale]");
  if (note) { note.hidden = false; note.textContent = reason; }
  const refresh = output.querySelector("[data-update-calculation]");
  if (refresh) refresh.hidden = false;
  output.querySelectorAll("[data-copy-value]").forEach((button) => { button.disabled = true; });
  const status = output.querySelector("[data-calculation-status]");
  if (status) { status.textContent = "Расчёт устарел"; status.className = "badge error"; }
  const instruction = output.querySelector(".instruction-state");
  if (instruction) { instruction.textContent = "Не использовать для открытия: нужен новый расчёт"; instruction.className = "instruction-state negative"; }
}

function updateTradeSelection(form) {
  const future = form.elements.futures_instrument_id?.selectedOptions[0]?.dataset.exchange;
  const bybit = form.querySelector("[data-bybit-details]");
  if (bybit) {
    if (future === "BYBIT") bybit.open = true;
  }
  const maker = form.querySelector("[data-maker-note]");
  if (maker) maker.hidden = !["spot_execution", "futures_execution", "spot_exit_execution", "futures_exit_execution"].some((name) => form.elements[name]?.value === "MAKER");
}

function initTradeCalculator() {
  const form = document.querySelector("[data-trade-calculator]");
  if (!form) return;
  updateTradeSelection(form);
  if (form.dataset.calculatorBound === "true") return;
  form.dataset.calculatorBound = "true";
  const changed = (event) => {
    staleTradeResult();
    if (["spot_exchange", "futures_instrument_id"].includes(event.target.name)) {
      form.querySelector('[type="checkbox"][name="cross_asset_confirmed"]').checked = false;
      form.querySelector('[type="checkbox"][name="bybit_order_cost_confirmed"]').checked = false;
    }
    if (event.target.name === "bybit_order_cost_fee_percent") {
      form.querySelector('[type="checkbox"][name="bybit_order_cost_confirmed"]').checked = false;
    }
    updateTradeSelection(form);
  };
  form.addEventListener("input", changed);
  form.addEventListener("change", changed);
  form.addEventListener("invalid", (event) => {
    const details = event.target.closest("details");
    if (details) details.open = true;
  }, true);
  form.addEventListener("submit", () => staleTradeResult("Выполняется новый расчёт."));
}

async function checkTradeResult(output, result, form, forCopy = false) {
  if (!output.isConnected || output.dataset.invalid === "true") return false;
  const signature = tradeInputSignature(form);
  if (signature !== output.dataset.inputSignature) { staleTradeResult(); return false; }
  try {
    const tokens = forCopy ? [result.dataset.token] : [...output.querySelectorAll("[data-validation-token]")].map((item) => item.dataset.validationToken);
    if (!tokens.length) tokens.push(result.dataset.token);
    for (const token of tokens) {
      const response = await fetch(`/trade-calculations/${encodeURIComponent(token)}/validate`, {
        method: "POST", headers: {"Content-Type": "application/json"}, cache: "no-store",
        body: JSON.stringify({input_signature: signature, for_copy: forCopy}), signal: AbortSignal.timeout(2500),
      });
      const answer = await response.json();
      if (!output.isConnected || output.dataset.invalid === "true") return false;
      if (!response.ok || answer.valid !== true || tradeInputSignature(form) !== signature) {
        staleTradeResult(answer.reason || "Не удалось подтвердить актуальность расчёта.");
        return false;
      }
    }
    return true;
  } catch {
    if (output.isConnected) staleTradeResult("Нет подтверждения сервера. Рассчитайте заново.");
    return false;
  }
}

function initTradeResult() {
  const form = document.querySelector("[data-trade-calculator]");
  const output = document.querySelector("[data-calculation-output]");
  if (!form || !output) return;
  if (output.dataset.controlsBound !== "true") {
    output.dataset.controlsBound = "true";
    output.querySelector("[data-update-calculation]")?.addEventListener("click", () => {
      form.requestSubmit(form.querySelector('button[value="calculate"]'));
    });
    const tabs = [...output.querySelectorAll("[data-economics-tab]")];
    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => {
        tabs.forEach((other) => {
          other.setAttribute("aria-selected", String(other === tab));
          other.tabIndex = other === tab ? 0 : -1;
        });
        output.querySelectorAll("[data-economics-panel]").forEach((panel) => {
          panel.hidden = panel.dataset.economicsPanel !== tab.dataset.economicsTab;
        });
      });
      tab.addEventListener("keydown", (event) => {
        const next = event.key === "ArrowRight" ? (index + 1) % tabs.length
          : event.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length
          : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : null;
        if (next !== null) { event.preventDefault(); tabs[next].click(); tabs[next].focus(); }
      });
    });
  }
  if (tradeInputSignature(form) !== output.dataset.inputSignature) { staleTradeResult(); return; }
  if (output.dataset.resultBound === "true" || output.dataset.invalid === "true") return;
  output.dataset.resultBound = "true";
  const result = output.querySelector("[data-trade-result]");
  if (!result) return;
  const expires = output.dataset.expiresAt || result.dataset.expiresAt;
  if (!expires) return;
  const lifetime = Date.parse(expires) - Date.parse(output.dataset.serverTime);
  if (!Number.isFinite(lifetime) || lifetime <= 0) { staleTradeResult("Рыночные данные устарели. Рассчитайте заново."); return; }
  output.expiryTimer = setTimeout(() => {
    if (output.isConnected) staleTradeResult("Рыночные данные устарели. Рассчитайте заново.");
  }, lifetime);
  const poll = async () => {
    if (await checkTradeResult(output, result, form)) output.validationTimer = setTimeout(poll, 2000);
  };
  output.validationTimer = setTimeout(poll, 2000);
  output.querySelectorAll("[data-copy-value]").forEach((button) => {
    button.addEventListener("click", async () => {
      button.disabled = true;
      const valid = await checkTradeResult(output, result, form, true);
      if (!valid) return;
      const status = output.querySelector("[data-copy-status]");
      try {
        await navigator.clipboard.writeText(button.dataset.copyValue);
        if (status) status.textContent = "Скопировано без изменения количества или точности.";
      } catch {
        if (status) status.textContent = "Буфер обмена недоступен. Копирование не выполнено.";
      } finally {
        if (output.dataset.invalid !== "true") button.disabled = false;
      }
    });
  });
}

document.body.addEventListener("htmx:beforeRequest", (event) => {
  const form = event.detail.elt?.closest("[data-trade-calculator]");
  if (!form) return;
  staleTradeResult("Параметры или рыночные данные обновляются.");
  form.querySelectorAll('[type="submit"]').forEach((button) => { button.disabled = true; });
});
document.body.addEventListener("htmx:afterRequest", (event) => {
  const form = event.detail.elt?.closest("[data-trade-calculator]");
  if (!form) return;
  const available = Boolean(form.elements.spot_exchange?.value && form.elements.futures_instrument_id?.value);
  form.querySelectorAll('[type="submit"]').forEach((button) => { button.disabled = !available; });
});
document.body.addEventListener("htmx:beforeSwap", (event) => {
  if (event.detail.target?.id === "trade-calculation-result" && [400, 409, 503].includes(event.detail.xhr.status)) {
    event.detail.shouldSwap = true;
    event.detail.isError = false;
  }
});

document.addEventListener("DOMContentLoaded", initPageEnhancements);
document.body.addEventListener("htmx:afterSwap", initPageEnhancements);
document.body.addEventListener("htmx:afterRequest", () => {
  document.querySelectorAll('[aria-busy="true"]').forEach((form) => {
    form.removeAttribute("aria-busy");
  });
  const button = document.getElementById("funding-refresh-button");
  if (button) button.disabled = Boolean(document.querySelector("[data-refresh-running]"));
});
["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach((name) => {
  document.body.addEventListener(name, () => {
    const error = document.getElementById("ui-network-error");
    if (error) error.hidden = false;
  });
});
