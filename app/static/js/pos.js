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
const cartEl = document.getElementById("cart");
const cartLines = document.getElementById("cart-lines");
const cartSummary = document.getElementById("cart-summary");
const cartTotal = document.getElementById("cart-total");
const btnCheckout = document.getElementById("btn-checkout");
const btnCartClear = document.getElementById("btn-cart-clear");
const cartDiscountNote = document.getElementById("cart-discount-note");

let current = null;
let cart = [];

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

function errorMessage(error, payload) {
  const detail = payload && payload.detail;
  if (typeof detail === "string") return detail;
  if (detail && detail.message) {
    const items = Array.isArray(detail.items) ? detail.items : [];
    if (items.length) {
      const first = items[0];
      return `${detail.message}: ${first.product_name || first.barcode} (stok ${first.available})`;
    }
    return detail.message;
  }
  return error.message || "İşlem başarısız";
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
    const error = new Error(errorMessage({ message: `İşlem başarısız (${response.status})` }, payload));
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

function cartCount() {
  return cart.reduce((sum, line) => sum + line.quantity, 0);
}

function lineBase(line) {
  return line.discount_base === "list"
    ? Number(line.list_price)
    : Number(line.sale_price);
}

function lineUnit(line) {
  const base = lineBase(line);
  const value = Math.max(0, Number(line.discount_value) || 0);
  if (line.discount_type === "percent") {
    return Math.max(0, base * (1 - Math.min(value, 100) / 100));
  }
  return Math.max(0, base - value);
}

function lineTotal(line) {
  return lineUnit(line) * line.quantity;
}

function catalogSaleAmount() {
  return cart.reduce(
    (sum, line) => sum + Number(line.sale_price) * line.quantity,
    0,
  );
}

function cartAmount() {
  return cart.reduce((sum, line) => sum + lineTotal(line), 0);
}

function refreshCartTotals() {
  if (!cart.length) return;
  cartSummary.textContent = `${cartCount()} adet`;
  cartTotal.textContent = money(cartAmount());
  const extra = catalogSaleAmount() - cartAmount();
  if (cartDiscountNote) {
    if (extra > 0.004) {
      cartDiscountNote.hidden = false;
      cartDiscountNote.textContent = `Kasa indirimi ${money(extra)}`;
    } else if (extra < -0.004) {
      cartDiscountNote.hidden = false;
      cartDiscountNote.textContent = "Etiket fiyatı üzerinden";
    } else {
      cartDiscountNote.hidden = true;
      cartDiscountNote.textContent = "";
    }
  }
  cartLines.querySelectorAll("[data-line-total]").forEach((el) => {
    const line = cart[Number(el.dataset.lineTotal)];
    if (line) el.textContent = money(lineTotal(line));
  });
}

function renderCart() {
  if (!cartEl) return;
  if (!cart.length) {
    cartEl.hidden = true;
    cartLines.innerHTML = "";
    if (cartDiscountNote) {
      cartDiscountNote.hidden = true;
      cartDiscountNote.textContent = "";
    }
    return;
  }
  cartEl.hidden = false;
  cartLines.innerHTML = cart
    .map((line, index) => {
      const hasList = Number(line.list_price) !== Number(line.sale_price);
      return `
      <div class="cart-line">
        <div class="cart-line-main">
          <div>
            <strong>${line.product_name}</strong>
            <small>${line.size || ""} ${line.color || ""} · ${line.barcode}</small>
          </div>
          <div class="cart-qty">
            <button type="button" data-cart-delta="${index}:-1">−</button>
            <span>${line.quantity}</span>
            <button type="button" data-cart-delta="${index}:1">+</button>
          </div>
          <div class="num" data-line-total="${index}">${money(lineTotal(line))}</div>
          <button class="cart-remove" type="button" data-cart-remove="${index}">Sil</button>
        </div>
        <div class="cart-discount">
          <span class="lede">Etiket ${money(line.list_price)}${hasList ? ` · İndirimli ${money(line.sale_price)}` : ""}</span>
          <label class="field">
            <span>Kasa indirimi</span>
            <input type="number" min="0" step="0.01" inputmode="decimal" data-cart-discount-value="${index}" value="${line.discount_value || ""}" />
          </label>
          <label class="field">
            <span>Tür</span>
            <select data-cart-discount-type="${index}">
              <option value="amount"${line.discount_type === "amount" ? " selected" : ""}>₺</option>
              <option value="percent"${line.discount_type === "percent" ? " selected" : ""}>%</option>
            </select>
          </label>
          <label class="field">
            <span>Üzerine</span>
            <select data-cart-discount-base="${index}">
              <option value="sale"${line.discount_base === "sale" ? " selected" : ""}>İndirimli fiyat</option>
              <option value="list"${line.discount_base === "list" ? " selected" : ""}>Etiket fiyatı</option>
            </select>
          </label>
        </div>
      </div>`;
    })
    .join("");
  refreshCartTotals();
}

function addToCart(data, extra = 1) {
  if (!data) return;
  if (Number(data.stock_amount) <= 0) {
    showNotice("Bu bedende stok yok.", "error");
    return;
  }
  let line = cart.find((item) => item.barcode === data.barcode);
  if (!line) {
    line = {
      barcode: data.barcode,
      product_name: data.product_name,
      size: data.size,
      color: data.color,
      list_price: data.list_price,
      sale_price: data.sale_price,
      stock_amount: Number(data.stock_amount),
      quantity: 0,
      discount_base: "sale",
      discount_type: "amount",
      discount_value: 0,
    };
    cart.push(line);
  } else {
    line.stock_amount = Number(data.stock_amount);
    line.sale_price = data.sale_price;
    line.list_price = data.list_price;
    line.product_name = data.product_name;
  }
  const next = line.quantity + extra;
  if (next > line.stock_amount) {
    line.quantity = line.stock_amount;
    showNotice(`Stok kadar eklendi: ${line.product_name} (${line.stock_amount} adet).`, "error");
  } else {
    line.quantity = next;
    showNotice(`${data.product_name} sepete eklendi.`, "ok");
  }
  if (line.quantity <= 0) {
    cart = cart.filter((item) => item.barcode !== line.barcode);
  }
  renderCart();
}

function changeCartQty(index, delta) {
  const line = cart[index];
  if (!line) return;
  const next = line.quantity + delta;
  if (next <= 0) {
    cart.splice(index, 1);
  } else if (next > line.stock_amount) {
    showNotice(`En fazla ${line.stock_amount} adet eklenebilir.`, "error");
    return;
  } else {
    line.quantity = next;
  }
  renderCart();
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
          <span class="size-stock-ro">${item.stock_amount}</span>
        </label>
      `;
      grid.appendChild(cell);
    }
    block.append(title, grid);
    familyBody.appendChild(block);
  }
}

async function lookup(add = true) {
  const barcode = barcodeInput.value.trim();
  if (!barcode) {
    showNotice("Barkod yazın veya okutun.", "error");
    return;
  }
  const data = await request(
    `/api/v1/stock/lookup?barcode=${encodeURIComponent(barcode)}`,
  );
  renderProduct(data);
  if (add) addToCart(data);
  barcodeInput.value = "";
  barcodeInput.focus();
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

async function checkout() {
  if (!cart.length) {
    showNotice("Sepet boş.", "error");
    return;
  }
  btnCheckout.disabled = true;
  try {
    const result = await request("/api/v1/stock/checkout", {
      method: "POST",
      body: JSON.stringify({
        items: cart.map((line) => ({
          barcode: line.barcode,
          quantity: line.quantity,
          discount_base: line.discount_base || "sale",
          discount_type: line.discount_type || "amount",
          discount_value: Number(line.discount_value) || 0,
        })),
      }),
    });
    cart = [];
    renderCart();
    showNotice(
      Number(result.discount_total) > 0
        ? `Satış tamamlandı. ${result.total_quantity} adet · ${money(result.total_amount)} (kasa indirimi ${money(result.discount_total)})`
        : `Satış tamamlandı. ${result.total_quantity} adet · ${money(result.total_amount)}`,
      "ok",
    );
    if (current) {
      const data = await request(
        `/api/v1/stock/lookup?barcode=${encodeURIComponent(current.barcode)}`,
      );
      renderProduct(data);
    }
    barcodeInput.focus();
  } finally {
    btnCheckout.disabled = false;
  }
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
    await lookup(true);
  } catch (error) {
    current = null;
    productEl.hidden = true;
    empty.hidden = !cart.length;
    showNotice(error.message, "error");
  }
});

cartLines.addEventListener("input", (event) => {
  const input = event.target.closest("[data-cart-discount-value]");
  if (!input) return;
  const line = cart[Number(input.dataset.cartDiscountValue)];
  if (!line) return;
  line.discount_value = Math.max(0, Number(input.value) || 0);
  refreshCartTotals();
});

cartLines.addEventListener("change", (event) => {
  const typeSel = event.target.closest("[data-cart-discount-type]");
  if (typeSel) {
    const line = cart[Number(typeSel.dataset.cartDiscountType)];
    if (line) line.discount_type = typeSel.value;
    refreshCartTotals();
    return;
  }
  const baseSel = event.target.closest("[data-cart-discount-base]");
  if (baseSel) {
    const line = cart[Number(baseSel.dataset.cartDiscountBase)];
    if (line) line.discount_base = baseSel.value;
    refreshCartTotals();
  }
});

cartLines.addEventListener("click", (event) => {
  const remove = event.target.closest("[data-cart-remove]");
  if (remove) {
    cart.splice(Number(remove.dataset.cartRemove), 1);
    renderCart();
    return;
  }
  const deltaBtn = event.target.closest("[data-cart-delta]");
  if (!deltaBtn) return;
  const [index, delta] = deltaBtn.dataset.cartDelta.split(":");
  changeCartQty(Number(index), Number(delta));
});

document.getElementById("btn-sale").addEventListener("click", () => {
  addToCart(current);
  barcodeInput.focus();
});
document.getElementById("btn-return").addEventListener("click", async () => {
  try {
    await changeStock("return");
  } catch (error) {
    showNotice(error.message, "error");
  }
});
btnCheckout.addEventListener("click", async () => {
  try {
    await checkout();
  } catch (error) {
    showNotice(error.message, "error");
  }
});
btnCartClear.addEventListener("click", () => {
  cart = [];
  renderCart();
  showNotice("Sepet temizlendi.", "ok");
  barcodeInput.focus();
});

if (apiKey()) {
  showApp();
} else {
  showGate();
}
