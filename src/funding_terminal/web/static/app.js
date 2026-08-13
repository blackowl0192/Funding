function formatNumber(value, suffix = "") {
  if (!Number.isFinite(value)) {
    return `-${suffix}`;
  }
  const fixed = value.toFixed(8).replace(/\.?0+$/, "");
  return `${fixed}${suffix}`;
}

function initSettingsPreview() {
  const form = document.querySelector("[data-settings-form]");
  if (!form) {
    return;
  }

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
  update();
}

function initPageEnhancements() {
  initSettingsPreview();
}

document.addEventListener("DOMContentLoaded", initPageEnhancements);
document.body.addEventListener("htmx:afterSwap", initPageEnhancements);
