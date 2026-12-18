const KEY_STORAGE = "leopar.pos.apiKey";

const startInput = document.getElementById("report-start");
const endInput = document.getElementById("report-end");
const notice = document.getElementById("notice");
const kpis = document.getElementById("kpis");
const productRows = document.getElementById("product-rows");
const eventRows = document.getElementById("event-rows");
const periodLabel = document.getElementById("report-period");
const btnLoad = document.getElementById("btn-load");

const CHANNEL_LABEL = {
  magaza: "Mağaza",
  ideasoft: "Web site",
  ticimax: "Web site",
  trendyol: "Trendyol",
};

function money(value) {
  return `${Number(value).toLocaleString("tr-TR", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })} ₺`;
}

function readKeyFromUrl() {
  const params = new URLSearchParams(window.location.search);
  const fromUrl = params.get("api-key") || params.get("key");
  if (fromUrl) {
    localStorage.setItem(KEY_STORAGE, fromUrl.trim());
    params.delete("api-key");
    params.delete("key");
    const clean = `${window.location.pathname}${params.toString() ? `?${params}` : ""}`;
    window.history.replaceState({}, "", clean);
  }
}

function apiKey() {
  readKeyFromUrl();
  const stored = localStorage.getItem(KEY_STORAGE);
  if (stored) return stored;
  const legacy = sessionStorage.getItem(KEY_STORAGE);
  if (legacy) {
    localStorage.setItem(KEY_STORAGE, legacy);
    sessionStorage.removeItem(KEY_STORAGE);
    return legacy;
  }
  return "";
}

function goToLogin() {
  window.location.replace("/");
}

function showNotice(message, kind) {
  if (!notice) return;
  notice.hidden = !message;
  notice.textContent = message || "";
  notice.className = `flash ${kind === "ok" ? "flash-ok" : "flash-error"}`;
}

function todayIstanbul() {
  return new Date().toLocaleDateString("en-CA", { timeZone: "Europe/Istanbul" });
}

function monthsAgoIstanbul(months) {
  const [year, month, day] = todayIstanbul().split("-").map(Number);
  const shifted = new Date(Date.UTC(year, month - 1, day));
  shifted.setUTCMonth(shifted.getUTCMonth() - months);
  return shifted.toISOString().slice(0, 10);
}

function defaultStart() {
  return monthsAgoIstanbul(1);
}

function formatDay(value) {
  return new Date(`${value}T12:00:00`).toLocaleDateString("tr-TR");
}

function setBusy(busy) {
  if (btnLoad) btnLoad.disabled = busy;
}

async function request(path, options = {}) {
  const headers = {
    Accept: "application/json",
    "X-API-Key": apiKey(),
    ...(options.body ? { "Content-Type": "application/json" } : {}),
    ...options.headers,
  };
  const response = await fetch(path, { ...options, headers });
  let payload = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (response.status === 401) {
    const error = new Error("Kasa anahtarı gerekli");
    error.status = 401;
    throw error;
  }
  if (!response.ok) {
    const detail = payload && payload.detail;
    const error = new Error(
      typeof detail === "string" ? detail : `Hata (${response.status})`,
    );
    error.status = response.status;
    throw error;
  }
  return payload;
}

function kpiCard(title, channel) {
  return `
    <article class="kpi">
      <span>${title}</span>
      <strong>${money(channel.revenue)}</strong>
      <em>${channel.quantity} adet</em>
    </article>
  `;
}

function render(report) {
  const ch = report.channels || {};
  const sameDay = report.start === report.end;
  if (periodLabel) {
    periodLabel.textContent = sameDay
      ? `${formatDay(report.start)} satışları`
      : `${formatDay(report.start)} – ${formatDay(report.end)} arası satışlar`;
  }
  if (kpis) {
    kpis.innerHTML = [
      kpiCard("Mağaza", ch.magaza || { quantity: 0, revenue: 0 }),
      kpiCard("Web site", ch.ticimax || ch.ideasoft || { quantity: 0, revenue: 0 }),
      kpiCard("Trendyol", ch.trendyol || { quantity: 0, revenue: 0 }),
      kpiCard("Toplam", report.total || { quantity: 0, revenue: 0 }),
    ].join("");
  }

  if (productRows) {
    productRows.innerHTML =
      report.products && report.products.length
        ? report.products
            .map(
              (row) => `
          <tr>
            <td>${row.product_name}<br /><small>${row.barcode}</small></td>
            <td>${row.size || ""} ${row.color || ""}</td>
            <td class="num">${row.magaza_qty}</td>
            <td class="num">${row.ideasoft_qty}</td>
            <td class="num">${row.trendyol_qty}</td>
            <td class="num">${row.quantity}</td>
            <td class="num">${money(row.revenue)}</td>
          </tr>`,
            )
            .join("")
        : `<tr><td colspan="7">${sameDay ? "Bu günde" : "Bu tarihlerde"} satış yok.</td></tr>`;
  }

  if (eventRows) {
    eventRows.innerHTML =
      report.events && report.events.length
        ? report.events
            .map((row) => {
              const when = new Date(row.occurred_at).toLocaleString("tr-TR", {
                timeZone: "Europe/Istanbul",
              });
              return `
          <tr>
            <td>${when}</td>
            <td>${CHANNEL_LABEL[row.channel] || row.channel}${row.kind === "return" ? " (iade)" : ""}</td>
            <td>${row.product_name}<br /><small>${row.barcode} ${row.size || ""} ${row.color || ""}</small></td>
            <td class="num">${row.quantity}</td>
            <td class="num">${money(row.line_total)}</td>
          </tr>`;
            })
            .join("")
        : `<tr><td colspan="5">Hareket yok.</td></tr>`;
  }
}

function selectedRange() {
  const today = todayIstanbul();
  let start = (startInput && startInput.value) || defaultStart();
  let end = (endInput && endInput.value) || today;
  if (end < start) {
    const swap = start;
    start = end;
    end = swap;
  }
  if (startInput) startInput.value = start;
  if (endInput) endInput.value = end;
  return { start, end };
}

async function loadLocal() {
  const { start, end } = selectedRange();
  const report = await request(
    `/api/v1/reports/daily?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`,
  );
  render(report);
  return report;
}

async function showOrders() {
  if (!apiKey()) {
    goToLogin();
    return;
  }
  setBusy(true);
  showNotice("Siparişler yükleniyor…", "ok");
  try {
    const report = await loadLocal();
    const sold = report && report.total ? Number(report.total.quantity || 0) : 0;
    showNotice(
      sold
        ? `${formatDay(report.start)} – ${formatDay(report.end)} arasında ${sold} adet satış.`
        : "Bu tarihlerde kayıtlı satış yok.",
      sold ? "ok" : "error",
    );
    refreshRemote().catch(() => {});
    return report;
  } finally {
    setBusy(false);
  }
}

async function refreshRemote() {
  const { start, end } = selectedRange();
  const result = await request(
    `/api/v1/reports/refresh?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`,
    { method: "POST" },
  );
  const report = await loadLocal();
  const site = (result && (result.ticimax || result.ideasoft)) || {};
  const trendyol = (result && result.trendyol) || {};
  const added = Number(site.sales || 0) + Number(trendyol.sales || 0);
  const sold = report && report.total ? Number(report.total.quantity || 0) : 0;
  if (added) {
    showNotice(
      `Yeni sipariş alındı. Bu aralıkta ${sold} adet (site +${site.sales || 0}, Trendyol +${trendyol.sales || 0}).`,
      "ok",
    );
  }
}

document.body.classList.remove("is-locked");

if (btnLoad) {
  btnLoad.addEventListener("click", async () => {
    try {
      await showOrders();
    } catch (error) {
      setBusy(false);
      if (error.status === 401) {
        goToLogin();
        return;
      }
      showNotice(error.message, "error");
    }
  });
}

if (!apiKey()) {
  goToLogin();
} else {
  const today = todayIstanbul();
  if (startInput && !startInput.value) startInput.value = defaultStart();
  if (endInput && !endInput.value) endInput.value = today;
  showOrders().catch((error) => {
    if (error.status === 401) {
      goToLogin();
      return;
    }
    showNotice(error.message, "error");
  });
  if (window.startOrderAlerts) {
    window.startOrderAlerts(request);
  }
}
