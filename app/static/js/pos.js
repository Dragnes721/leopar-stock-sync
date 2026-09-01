const KEY_STORAGE = "leopar.pos.apiKey";

const gate = document.getElementById("gate");
const pos = document.getElementById("pos");
const gateForm = document.getElementById("gate-form");
const gateError = document.getElementById("gate-error");
const apiKeyInput = document.getElementById("api-key");
const scanForm = document.getElementById("scan-form");
const barcodeInput = document.getElementById("barcode");
const notice = document.getElementById("notice");
const empty = document.getElementById("empty");
const productEl = document.getElementById("product");
const familyBody = document.getElementById("family-body");

let current = null;

function money(value) {
  return `${Number(value).toLocaleString("tr-TR", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })} ₺`;
}

function showNotice(message, kind) {
  notice.hidden = !message;
  notice.textContent = message || "";
  notice.className = `flash ${kind === "ok" ? "flash-ok" : "flash-error"}`;
}

function apiKey() {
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
  if (!response.ok) {
    const detail = payload && payload.detail;
    const message =
      typeof detail === "string"
        ? detail
        : detail && detail.message
          ? detail.message
          : `İşlem başarısız (${response.status})`;
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return payload;
}

function showApp() {
  document.body.classList.remove("is-locked");
  gate.hidden = true;
  pos.hidden = false;
  barcodeInput.focus();
  if (!window.__orderAlertsStarted && window.startOrderAlerts) {
    window.__orderAlertsStarted = true;
    window.startOrderAlerts(request);
  }
}

function showGate(message) {
  localStorage.removeItem(KEY_STORAGE);
  sessionStorage.removeItem(KEY_STORAGE);
  document.body.classList.add("is-locked");
  pos.hidden = true;
  gate.hidden = false;
  gateError.hidden = !message;
  gateError.textContent = message || "";
  apiKeyInput.focus();
}

function renderProduct(data) {
  current = data;
  empty.hidden = true;
  productEl.hidden = false;
  document.getElementById("product-brand").textContent = data.brand;
  document.getElementById("product-name").textContent = data.product_name;
  document.getElementById("product-color").textContent = data.color;
  document.getElementById("product-size").textContent = data.size;
  document.getElementById("product-stock").textContent = data.stock_amount;
  document.getElementById("product-sale").textContent = money(data.sale_price);
  const list = document.getElementById("product-list");
  const onSale = Number(data.discount_percent) > 0 && data.list_price !== data.sale_price;
  list.hidden = !onSale;
  list.textContent = onSale ? money(data.list_price) : "";
  document.getElementById("product-barcode").textContent = data.barcode;
  document.getElementById("product-code").textContent = data.variant_code;

  familyBody.innerHTML = "";
  for (const group of data.family.by_color) {
    const block = document.createElement("div");
    block.className = "color-block";
    const title = document.createElement("h4");
    title.textContent = group.color;
    const grid = document.createElement("div");
    grid.className = "size-grid";
    for (const item of group.sizes) {
      const cell = document.createElement("div");
      cell.className = "size-cell";
      if (item.barcode === data.barcode) cell.classList.add("current");
      cell.innerHTML = `
        <label>
          ${item.size}
          <input type="number" min="0" value="${item.stock_amount}" data-barcode="${item.barcode}" />
        </label>
      `;
      grid.appendChild(cell);
    }
    block.append(title, grid);
    familyBody.appendChild(block);
  }
}

async function lookup() {
  const barcode = barcodeInput.value.trim();
  if (!barcode) {
    showNotice("Barkod yazın veya okutun.", "error");
    return;
  }
  showNotice("");
  const data = await request(
    `/api/v1/stock/lookup?barcode=${encodeURIComponent(barcode)}`,
  );
  renderProduct(data);
  barcodeInput.select();
}

async function changeStock(kind) {
  if (!current) {
    showNotice("Önce ürünü getirin.", "error");
    return;
  }
  const path = kind === "sale" ? "/api/v1/stock/scan" : "/api/v1/stock/return";
  const data = await request(path, {
    method: "POST",
    body: JSON.stringify({
      barcode: current.barcode,
      quantity: 1,
    }),
  });
  renderProduct(data);
  const verb = kind === "sale" ? "Satış" : "İade";
  showNotice(`${verb} kaydedildi. Kalan stok: ${data.remaining_stock}`, "ok");
  barcodeInput.value = "";
  barcodeInput.focus();
}

async function saveFamily() {
  if (!current) return;
  const items = [...familyBody.querySelectorAll("input[data-barcode]")].map((input) => ({
    barcode: input.dataset.barcode,
    stock_amount: Math.max(0, Number(input.value) || 0),
  }));
  const data = await request("/api/v1/stock/family", {
    method: "PUT",
    body: JSON.stringify({ barcode: current.barcode, items }),
  });
  renderProduct(data);
  showNotice(`${data.updated} stok güncellendi.`, "ok");
}

gateForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const key = apiKeyInput.value.trim();
  localStorage.setItem(KEY_STORAGE, key);
  try {
    await request("/api/v1/stock/lookup?barcode=__ping__");
  } catch (error) {
    if (error.status === 401) {
      showGate("Kasa anahtarı hatalı.");
      return;
    }
    if (error.status === 404) {
      showApp();
      showNotice("");
      return;
    }
    showGate(error.message);
    return;
  }
  showApp();
});

scanForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await lookup();
  } catch (error) {
    current = null;
    productEl.hidden = true;
    empty.hidden = false;
    showNotice(error.message, "error");
  }
});

document.getElementById("btn-sale").addEventListener("click", async () => {
  try {
    await changeStock("sale");
  } catch (error) {
    showNotice(error.message, "error");
  }
});
document.getElementById("btn-return").addEventListener("click", async () => {
  try {
    await changeStock("return");
  } catch (error) {
    showNotice(error.message, "error");
  }
});
document.getElementById("btn-save-family").addEventListener("click", async () => {
  try {
    await saveFamily();
  } catch (error) {
    showNotice(error.message, "error");
  }
});

if (apiKey()) {
  showApp();
} else {
  showGate();
}
