const KEY_STORAGE = "leopar.pos.apiKey";
const MAX_LABELS = 200;

const form = document.getElementById("label-form");
const barcodeInput = document.getElementById("label-barcode");
const copiesInput = document.getElementById("label-copies");
const notice = document.getElementById("label-notice");
const sheet = document.getElementById("label-sheet");
const btnPrint = document.getElementById("btn-print");
const catalogQ = document.getElementById("catalog-q");
const catalogList = document.getElementById("catalog-list");
const catalogProduct = document.getElementById("catalog-product");
const previewPanel = document.getElementById("preview-panel");
const livePreview = document.getElementById("live-preview");
const printTotal = document.getElementById("print-total");

let searchTimer = 0;
let currentProduct = null;
/** @type {Record<string, number>} */
let copyState = {};
let etiketFiyati = 0;
let magazaFiyati = 0;
let indirimOrani = 0;
let priceEditSource = null;
let previewSource = "catalog";
let scanItem = null;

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

function showNotice(message, kind) {
  notice.hidden = !message;
  notice.textContent = message || "";
  notice.className = `flash ${kind === "ok" ? "flash-ok" : "flash-error"}`;
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      Accept: "application/json",
      "X-API-Key": apiKey(),
      ...(options.headers || {}),
    },
  });
  let payload = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (response.status === 401) {
    window.location.replace("/");
    throw new Error("Kasa anahtarı gerekli");
  }
  if (!response.ok) {
    const detail = payload && payload.detail;
    throw new Error(typeof detail === "string" ? detail : `Hata (${response.status})`);
  }
  return payload;
}

function attr(value) {
  return String(value || "")
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/</g, "&lt;");
}

function safeNumber(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

/** Etiket fiyatı: 5999 → "5.999 TL" (kuruş yok). */
function formatTl(value) {
  const amount = Math.round(safeNumber(value));
  if (!Number.isFinite(amount) || amount < 0) return "0 TL";
  return `${amount.toLocaleString("tr-TR", {
    maximumFractionDigits: 0,
    minimumFractionDigits: 0,
  })} TL`;
}

function sizeSortKey(size) {
  const text = String(size || "").trim();
  if (/^\d+(\.\d+)?$/.test(text)) {
    return [0, Number(text)];
  }
  return [1, text.toLocaleLowerCase("tr")];
}

function displayColor(value) {
  const text = String(value || "")
    .replace(/\s+/g, " ")
    .trim();
  if (!text || ["-", "null", "none", "n/a", "yok"].includes(text.toLowerCase())) {
    return "";
  }
  return text;
}

function sortVariants(variants) {
  return [...(variants || [])].sort((a, b) => {
    const colorCmp = displayColor(a.color).localeCompare(displayColor(b.color), "tr", {
      sensitivity: "base",
    });
    if (colorCmp !== 0) return colorCmp;
    const ka = sizeSortKey(a.size);
    const kb = sizeSortKey(b.size);
    if (ka[0] !== kb[0]) return ka[0] - kb[0];
    if (ka[1] !== kb[1]) return ka[1] < kb[1] ? -1 : 1;
    return 0;
  });
}

function hasBarcode(row) {
  return Boolean(String(row.barcode || "").trim());
}

function shortLabelName(name) {
  let text = String(name || "").trim();
  const tails = [
    /(?:^|\s)(?:erkek|kad[iı]n|çocuk|cocuk|unisex)\s+ayakkab[iı]s[iı]$/i,
    /(?:^|\s)(?:erkek|kad[iı]n|çocuk|cocuk|unisex)\s+ayakkab[iı]$/i,
    /(?:^|\s)ayakkab[iı]s[iı]$/i,
    /(?:^|\s)ayakkab[iı]$/i,
  ];
  let changed = true;
  while (changed) {
    changed = false;
    const current = text;
    for (const pattern of tails) {
      const next = text.replace(pattern, "").trim();
      if (next && next !== text) {
        text = next;
        changed = true;
      }
    }
    if (text === current) break;
  }
  return text || String(name || "").trim();
}

function dominantEtiketPrice(product) {
  let best = 0;
  for (const row of product.variants || []) {
    const price = safeNumber(row.list_price);
    if (price > best) best = price;
  }
  const productPrice = safeNumber(product.list_price);
  if (productPrice > best) best = productPrice;
  return Math.round(best);
}

function drawBarcodeSvg(svg, code) {
  const value = String(code || "").trim();
  if (!value || !window.JsBarcode) return;
  try {
    window.JsBarcode(svg, value, {
      format: "CODE128",
      displayValue: false,
      background: "#ffffff",
      lineColor: "#000000",
      width: 1.35,
      height: 42,
      margin: 8,
      marginTop: 2,
      marginBottom: 2,
    });
  } catch {
    try {
      window.JsBarcode(svg, value, {
        format: "CODE128",
        displayValue: false,
        background: "#ffffff",
        lineColor: "#000000",
        width: 1.2,
        height: 42,
        margin: 8,
      });
    } catch {
      /* ignore invalid barcode */
    }
  }
}

function priceBlockHtml(etiket, magaza) {
  const list = Math.round(safeNumber(etiket));
  const store = Math.round(safeNumber(magaza));
  if (store < list && list > 0) {
    return `
      <div class="shoe-label-prices">
        <span class="shoe-label-list">${formatTl(list)}</span>
        <span class="shoe-label-store">${formatTl(store)}</span>
      </div>`;
  }
  const shown = store > 0 ? store : list;
  return `
    <div class="shoe-label-prices shoe-label-prices-single">
      <span class="shoe-label-store">${formatTl(shown)}</span>
    </div>`;
}

function labelCard(item, index) {
  const name = shortLabelName(item.product_name);
  const size = String(item.size || "").trim() || "-";
  const code = String(item.stock_code || item.variant_code || "").trim();
  const color = displayColor(item.color);
  const title = [name, code, color].filter(Boolean).join(" · ");
  const colorHtml = color
    ? `<p class="shoe-label-color">${attr(color.toLocaleUpperCase("tr-TR"))}</p>`
    : "";
  return `
    <article class="shoe-label">
      <div class="shoe-label-top">
        <div class="shoe-label-identity">
          <p class="shoe-label-name" title="${attr(title)}">${attr(name)}</p>
          ${colorHtml}
        </div>
        <span class="shoe-label-size">${attr(size)}</span>
      </div>
      ${priceBlockHtml(item.etiket_fiyati, item.magaza_fiyati)}
      <div class="shoe-label-barcode-wrap">
        <svg class="shoe-label-barcode" data-barcode="${attr(item.barcode)}" data-copy="${index}"></svg>
        <p class="shoe-label-code">${attr(item.barcode)}</p>
      </div>
    </article>`;
}

function fillBarcodes(root) {
  (root || document).querySelectorAll(".shoe-label-barcode").forEach((svg) => {
    drawBarcodeSvg(svg, svg.dataset.barcode);
  });
}

function buildPrintItems() {
  if (previewSource === "scan" && scanItem) {
    const copies = clamp(Math.round(safeNumber(copiesInput.value) || 1), 1, 48);
    return [{ ...scanItem, copies }];
  }
  if (!currentProduct) return [];
  const items = [];
  for (const row of sortVariants(currentProduct.variants)) {
    if (!hasBarcode(row)) continue;
    const copies = Math.max(0, Math.round(safeNumber(copyState[row.barcode])));
    if (copies <= 0) continue;
    items.push({
      product_name: currentProduct.name,
      stock_code: currentProduct.stock_code,
      variant_code: row.variant_code,
      barcode: row.barcode,
      size: row.size,
      color: row.color,
      etiket_fiyati: etiketFiyati,
      magaza_fiyati: magazaFiyati,
      copies,
    });
  }
  return items;
}

function totalCopies(items) {
  return items.reduce((sum, item) => sum + Math.max(0, Number(item.copies) || 0), 0);
}

function renderSheet(items) {
  const cards = [];
  items.forEach((item) => {
    const copies = Math.max(0, Math.round(safeNumber(item.copies)));
    for (let i = 0; i < copies; i += 1) {
      cards.push(labelCard(item, cards.length));
    }
  });
  if (cards.length > MAX_LABELS) {
    showNotice(`Bir seferde en fazla ${MAX_LABELS} etiket. Adetleri azaltın.`, "error");
    return false;
  }
  sheet.innerHTML = cards.join("");
  fillBarcodes(sheet);
  const total = cards.length;
  if (printTotal) {
    printTotal.textContent = `Toplam ${total} etiket basılacak`;
  }
  if (previewPanel) {
    previewPanel.hidden = total === 0;
  }
  if (livePreview) {
    if (!total) {
      livePreview.innerHTML = `<p class="lede">Basılacak etiket yok.</p>`;
    } else {
      const sample = labelCard(items[0], 0);
      livePreview.innerHTML = `
        <div class="etiket-live-scale">
          ${sample}
          <p class="lede etiket-live-note">Ölçekli önizleme · yazdırınca ${total} sayfa</p>
        </div>`;
      fillBarcodes(livePreview);
    }
  }
  return true;
}

function refreshPreview() {
  const items = buildPrintItems();
  renderSheet(items);
}

function syncFromPercent() {
  if (!(etiketFiyati > 0)) {
    indirimOrani = 0;
    return;
  }
  indirimOrani = clamp(safeNumber(indirimOrani), 0, 99);
  magazaFiyati = Math.round(etiketFiyati * (1 - indirimOrani / 100));
  if (magazaFiyati < 0) magazaFiyati = 0;
}

function syncFromStorePrice() {
  magazaFiyati = Math.max(0, Math.round(safeNumber(magazaFiyati)));
  if (!(etiketFiyati > 0)) {
    indirimOrani = 0;
    return;
  }
  if (magazaFiyati >= etiketFiyati) {
    indirimOrani = 0;
    return;
  }
  indirimOrani = clamp(
    Math.round(((etiketFiyati - magazaFiyati) / etiketFiyati) * 1000) / 10,
    0,
    99,
  );
}

function updatePriceInputs() {
  const pctEl = document.getElementById("price-percent");
  const storeEl = document.getElementById("price-store");
  const listEl = document.getElementById("price-list-display");
  if (listEl) {
    listEl.textContent =
      etiketFiyati > 0 ? formatTl(etiketFiyati) : "0 — elle girin";
  }
  if (pctEl && priceEditSource !== "percent") {
    pctEl.value = String(indirimOrani);
  }
  if (storeEl && priceEditSource !== "store") {
    storeEl.value = String(magazaFiyati || "");
  }
  const listInput = document.getElementById("price-list-input");
  if (listInput && priceEditSource !== "list") {
    listInput.value = etiketFiyati > 0 ? String(etiketFiyati) : "";
  }
}

function fillCopiesFromStock() {
  if (!currentProduct) return;
  for (const row of currentProduct.variants || []) {
    if (!hasBarcode(row)) {
      copyState[row.barcode] = 0;
      continue;
    }
    copyState[row.barcode] = Math.max(0, Math.round(safeNumber(row.stock_amount)));
  }
  syncCopyInputs();
  refreshPreview();
}

function zeroAllCopies() {
  if (!currentProduct) return;
  for (const row of currentProduct.variants || []) {
    copyState[row.barcode] = 0;
  }
  syncCopyInputs();
  refreshPreview();
}

function syncCopyInputs() {
  catalogProduct.querySelectorAll("[data-copy-barcode]").forEach((input) => {
    const code = input.dataset.copyBarcode;
    input.value = String(Math.max(0, Math.round(safeNumber(copyState[code]))));
  });
  const total = Object.values(copyState).reduce(
    (sum, n) => sum + Math.max(0, Math.round(safeNumber(n))),
    0,
  );
  const counter = document.getElementById("copy-total");
  if (counter) counter.textContent = `Toplam ${total} etiket basılacak`;
}

function catalogThumb(url, extraClass) {
  const large = Boolean(extraClass);
  const cls = extraClass ? `catalog-thumb ${extraClass}` : "catalog-thumb";
  if (!url) {
    return `<span class="${cls} catalog-thumb-empty" aria-hidden="true"></span>`;
  }
  const src = large
    ? String(url).replace(/_min(\.[a-z0-9]+)(\?|$)/i, "$1$2")
    : url;
  const size = large ? 120 : 64;
  return `<img class="${cls}" src="${attr(src)}" alt="" width="${size}" height="${size}" loading="lazy" decoding="async" onerror="this.classList.add('is-broken')" />`;
}

function renderCatalogList(rows) {
  if (!rows.length) {
    catalogList.innerHTML = `<p class="lede">Ürün bulunamadı.</p>`;
    return;
  }
  catalogList.innerHTML = rows
    .map(
      (row) => `
      <button class="catalog-item" type="button" data-product-id="${row.id}">
        ${catalogThumb(row.image_url)}
        <span>
          <strong>${attr(row.name)}</strong>
          <small>${attr(row.brand)} · ${attr(row.stock_code)} · ${row.variant_count} beden</small>
        </span>
      </button>`,
    )
    .join("");
}

function renderCatalogProduct(product) {
  currentProduct = product;
  previewSource = "catalog";
  scanItem = null;
  etiketFiyati = dominantEtiketPrice(product);
  magazaFiyati = etiketFiyati;
  indirimOrani = 0;
  copyState = {};
  const variants = sortVariants(product.variants || []);
  for (const row of variants) {
    copyState[row.barcode] = hasBarcode(row)
      ? Math.max(0, Math.round(safeNumber(row.stock_amount)))
      : 0;
  }

  const showListInput = !(etiketFiyati > 0);
  catalogProduct.hidden = false;
  catalogProduct.innerHTML = `
    <div class="family-head etiket-product-head">
      ${catalogThumb(product.image_url, "catalog-thumb-lg")}
      <div class="etiket-product-meta">
        <h3>${attr(product.name)}</h3>
        <p class="lede">${attr(product.brand)} · ${attr(product.stock_code)}</p>
        <p class="etiket-list-line">
          Ticimax etiket fiyatı:
          <strong id="price-list-display">${etiketFiyati > 0 ? formatTl(etiketFiyati) : "0 — elle girin"}</strong>
        </p>
      </div>
    </div>

    <div class="etiket-price-box">
      <label class="field">
        <span>İndirim oranı (%)</span>
        <input id="price-percent" type="number" min="0" max="99" step="0.1" value="${indirimOrani}" />
      </label>
      <label class="field">
        <span>Mağaza fiyatı (TL)</span>
        <input id="price-store" type="number" min="0" step="1" value="${magazaFiyati || ""}" />
      </label>
      <label class="field ${showListInput ? "" : "is-hidden"}" id="price-list-field">
        <span>Etiket fiyatı (TL)</span>
        <input id="price-list-input" type="number" min="0" step="1" value="${etiketFiyati || ""}" />
      </label>
      <p class="lede etiket-price-note">Mağaza fiyatı yalnızca baskı içindir; Ticimax’a gönderilmez.</p>
    </div>

    <div class="etiket-toolbar">
      <button id="btn-fill-stock" class="btn btn-secondary" type="button">Stok Adetlerini Doldur</button>
      <button id="btn-zero-copies" class="btn btn-secondary" type="button">Tümünü Sıfırla</button>
      <button id="btn-refresh-prices" class="btn btn-secondary" type="button">Fiyatı Ticimax'tan Yenile</button>
      <button id="btn-print-product" class="btn btn-primary" type="button">Yazdır</button>
      <strong id="copy-total" class="etiket-total">Toplam 0 etiket basılacak</strong>
    </div>

    <div class="etiket-size-table-wrap">
      <table class="etiket-size-table">
        <thead>
          <tr>
            <th>Renk</th>
            <th>Numara</th>
            <th>Stok</th>
            <th>Barkod</th>
            <th>Baskı adedi</th>
          </tr>
        </thead>
        <tbody>
          ${variants
            .map((row) => {
              const ok = hasBarcode(row);
              const copies = copyState[row.barcode] || 0;
              const color = displayColor(row.color);
              return `
              <tr class="${ok ? "" : "is-disabled"}" data-row-barcode="${attr(row.barcode)}">
                <td>${color ? attr(color) : `<span class="etiket-muted">—</span>`}</td>
                <td><strong class="etiket-size-cell">${attr(row.size)}</strong></td>
                <td class="num">${row.stock_amount}</td>
                <td class="etiket-barcode-cell">
                  ${
                    ok
                      ? attr(row.barcode)
                      : `<span class="etiket-warn">Barkod yok</span>`
                  }
                </td>
                <td>
                  <div class="etiket-qty">
                    <button type="button" class="etiket-qty-btn" data-qty-delta="-1" data-barcode="${attr(row.barcode)}" ${ok ? "" : "disabled"} aria-label="Azalt">−</button>
                    <input
                      type="number"
                      min="0"
                      max="${MAX_LABELS}"
                      value="${copies}"
                      data-copy-barcode="${attr(row.barcode)}"
                      ${ok ? "" : "disabled"}
                    />
                    <button type="button" class="etiket-qty-btn" data-qty-delta="1" data-barcode="${attr(row.barcode)}" ${ok ? "" : "disabled"} aria-label="Arttır">+</button>
                  </div>
                </td>
              </tr>`;
            })
            .join("")}
        </tbody>
      </table>
    </div>
  `;
  syncCopyInputs();
  updatePriceInputs();
  refreshPreview();
}

async function searchCatalog() {
  const q = catalogQ.value.trim();
  const rows = await request(
    `/api/v1/stock/catalog?q=${encodeURIComponent(q)}`,
  );
  renderCatalogList(rows);
}

function toScanLabelItem(data, copies) {
  const list = Math.round(safeNumber(data.list_price));
  return {
    product_name: data.product_name,
    stock_code: data.variant_code,
    variant_code: data.variant_code,
    barcode: data.barcode,
    size: data.size,
    color: data.color,
    etiket_fiyati: list,
    magaza_fiyati: list,
    copies,
  };
}

async function previewScan() {
  const barcode = barcodeInput.value.trim();
  if (!barcode) {
    showNotice("Barkod yazın veya okutun.", "error");
    return;
  }
  const data = await request(
    `/api/v1/stock/lookup?barcode=${encodeURIComponent(barcode)}`,
  );
  previewSource = "scan";
  currentProduct = null;
  catalogProduct.hidden = true;
  scanItem = toScanLabelItem(data, Number(copiesInput.value) || 1);
  etiketFiyati = scanItem.etiket_fiyati;
  magazaFiyati = scanItem.magaza_fiyati;
  refreshPreview();
  showNotice(`${data.product_name} · ${data.size} ${data.color}`, "ok");
  barcodeInput.select();
}

function uniqueCloneHtml(element, prefix) {
  const clone = element.cloneNode(true);
  let html = clone.outerHTML;
  const ids = [...clone.querySelectorAll("[id]")].map((node) => node.id).filter(Boolean);
  ids.forEach((id) => {
    const next = `${prefix}-${id}`;
    html = html.split(id).join(next);
  });
  return html;
}

function printStickers() {
  const labels = [...sheet.querySelectorAll(".shoe-label")];
  if (!labels.length) return;
  const css = `
    @page { size: 40mm 28mm; margin: 0; }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      width: 40mm;
      background: #fff;
      font-family: "Segoe UI", Arial, sans-serif;
      color: #000;
    }
    article.shoe-label {
      width: 40mm;
      height: 28mm;
      max-height: 28mm;
      padding: 1.5mm;
      margin: 0;
      border: 0;
      background: #fff;
      display: grid;
      grid-template-rows: auto auto minmax(0, 1fr);
      row-gap: 0.15mm;
      overflow: hidden;
      box-sizing: border-box;
      page-break-after: always;
      break-after: page;
      page-break-inside: avoid;
    }
    article.shoe-label:last-child {
      page-break-after: auto;
      break-after: auto;
    }
    .shoe-label-top {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 1mm;
      min-width: 0;
    }
    .shoe-label-identity {
      min-width: 0;
      flex: 1 1 auto;
      overflow: visible;
    }
    .shoe-label-name {
      margin: 0;
      min-width: 0;
      font-size: 6.5px;
      font-weight: 700;
      line-height: 1.15;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      color: #000000;
    }
    .shoe-label-color {
      margin: 0.1mm 0 0;
      padding: 0.15mm 0;
      font-size: 8px;
      font-weight: 800;
      letter-spacing: 0.03em;
      line-height: 1.25;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      color: #000000;
    }
    .shoe-label-size {
      flex: 0 0 auto;
      min-width: 6mm;
      padding: 0.35mm 0.7mm;
      border: 0.3mm solid #000000;
      font-size: 10px;
      font-weight: 800;
      line-height: 1.15;
      text-align: center;
      color: #000000;
      background: #ffffff;
    }
    .shoe-label-prices {
      display: flex;
      flex-wrap: nowrap;
      align-items: baseline;
      gap: 0.7mm;
      margin: 0;
      min-width: 0;
      max-width: 100%;
      overflow: hidden;
      white-space: nowrap;
    }
    .shoe-label-list {
      flex: 0 1 auto;
      min-width: 0;
      position: relative;
      display: inline-block;
      font-size: 15px;
      font-weight: 700;
      text-decoration: none;
      color: #000000;
      line-height: 1.15;
    }
    .shoe-label-list::after {
      content: "";
      position: absolute;
      left: 0;
      right: 0;
      top: 50%;
      height: 0;
      border-top: 0.18mm solid #000000;
      transform: translateY(-50%);
      pointer-events: none;
    }
    .shoe-label-store {
      flex: 0 0 auto;
      font-size: 17px;
      font-weight: 800;
      color: #000000;
      line-height: 1.15;
    }
    .shoe-label-prices-single .shoe-label-store {
      font-size: 18px;
    }
    .shoe-label-barcode-wrap {
      display: flex;
      flex-direction: column;
      justify-content: flex-end;
      min-height: 0;
      overflow: hidden;
      padding: 0;
    }
    .shoe-label-barcode {
      display: block;
      width: 100%;
      height: 8.4mm !important;
      max-height: 8.4mm !important;
      overflow: visible;
    }
    .shoe-label-code {
      margin: 0.2mm 0 0;
      font-size: 6.5px;
      font-weight: 700;
      letter-spacing: 0.04em;
      text-align: center;
      color: #000000;
      line-height: 1;
    }
  `;
  let frame = document.getElementById("label-print-frame");
  if (frame) frame.remove();
  frame = document.createElement("iframe");
  frame.id = "label-print-frame";
  frame.setAttribute("aria-hidden", "true");
  frame.style.cssText = "position:fixed;right:0;bottom:0;width:0;height:0;border:0;";
  document.body.appendChild(frame);
  const doc = frame.contentDocument;
  doc.open();
  doc.write(
    `<!DOCTYPE html><html><head><meta charset="utf-8"><title></title><style>${css}</style></head><body>${labels
      .map((el, index) => uniqueCloneHtml(el, `p${index}`))
      .join("")}</body></html>`,
  );
  doc.close();
  window.setTimeout(() => {
    frame.contentWindow.focus();
    frame.contentWindow.print();
  }, 250);
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await previewScan();
  } catch (error) {
    sheet.innerHTML = "";
    showNotice(error.message, "error");
  }
});

copiesInput.addEventListener("change", () => {
  if (previewSource !== "scan" || !scanItem) return;
  scanItem.copies = clamp(Math.round(safeNumber(copiesInput.value) || 1), 1, 48);
  refreshPreview();
});

btnPrint.addEventListener("click", () => {
  refreshPreview();
  if (!sheet.querySelector(".shoe-label")) {
    showNotice("Önce etiket seçin veya önizleyin.", "error");
    return;
  }
  printStickers();
});

catalogQ.addEventListener("input", () => {
  window.clearTimeout(searchTimer);
  searchTimer = window.setTimeout(() => {
    searchCatalog().catch((error) => showNotice(error.message, "error"));
  }, 250);
});

catalogList.addEventListener("click", async (event) => {
  const btn = event.target.closest("[data-product-id]");
  if (!btn) return;
  try {
    const product = await request(`/api/v1/stock/catalog/${btn.dataset.productId}`);
    renderCatalogProduct(product);
    catalogList.querySelectorAll(".catalog-item").forEach((el) => {
      el.classList.toggle("is-active", el === btn);
    });
  } catch (error) {
    showNotice(error.message, "error");
  }
});

catalogProduct.addEventListener("click", async (event) => {
  const qtyBtn = event.target.closest("[data-qty-delta]");
  if (qtyBtn) {
    const code = qtyBtn.dataset.barcode;
    const delta = Number(qtyBtn.dataset.qtyDelta) || 0;
    copyState[code] = clamp(
      Math.round(safeNumber(copyState[code])) + delta,
      0,
      MAX_LABELS,
    );
    syncCopyInputs();
    refreshPreview();
    return;
  }

  if (event.target.id === "btn-fill-stock") {
    fillCopiesFromStock();
    return;
  }
  if (event.target.id === "btn-zero-copies") {
    zeroAllCopies();
    return;
  }
  if (event.target.id === "btn-print-product") {
    refreshPreview();
    if (!sheet.querySelector(".shoe-label")) {
      showNotice("Basılacak etiket yok — adetleri doldurun.", "error");
      return;
    }
    printStickers();
    return;
  }
  if (event.target.id === "btn-refresh-prices") {
    if (!currentProduct) return;
    const btn = event.target;
    btn.disabled = true;
    try {
      const product = await request(
        `/api/v1/stock/catalog/${currentProduct.id}/refresh-prices`,
        { method: "POST" },
      );
      const keepCopies = { ...copyState };
      renderCatalogProduct(product);
      copyState = { ...copyState, ...keepCopies };
      for (const row of product.variants || []) {
        if (!(row.barcode in keepCopies)) continue;
        copyState[row.barcode] = keepCopies[row.barcode];
      }
      syncCopyInputs();
      updatePriceInputs();
      refreshPreview();
      showNotice("Fiyatlar Ticimax’tan güncellendi (yalnızca etiket DB).", "ok");
    } catch (error) {
      showNotice(error.message, "error");
    } finally {
      btn.disabled = false;
    }
  }
});

catalogProduct.addEventListener("input", (event) => {
  const target = event.target;
  if (!(target instanceof HTMLInputElement)) return;

  if (target.dataset.copyBarcode) {
    copyState[target.dataset.copyBarcode] = clamp(
      Math.round(safeNumber(target.value)),
      0,
      MAX_LABELS,
    );
    const counter = document.getElementById("copy-total");
    if (counter) {
      const total = Object.values(copyState).reduce(
        (sum, n) => sum + Math.max(0, Math.round(safeNumber(n))),
        0,
      );
      counter.textContent = `Toplam ${total} etiket basılacak`;
    }
    refreshPreview();
    return;
  }

  if (target.id === "price-percent") {
    priceEditSource = "percent";
    indirimOrani = clamp(safeNumber(target.value), 0, 99);
    syncFromPercent();
    updatePriceInputs();
    refreshPreview();
    priceEditSource = null;
    return;
  }

  if (target.id === "price-store") {
    priceEditSource = "store";
    const raw = safeNumber(target.value);
    magazaFiyati = raw < 0 ? 0 : Math.round(raw);
    if (raw < 0) target.value = "0";
    syncFromStorePrice();
    updatePriceInputs();
    refreshPreview();
    priceEditSource = null;
    return;
  }

  if (target.id === "price-list-input") {
    priceEditSource = "list";
    etiketFiyati = Math.max(0, Math.round(safeNumber(target.value)));
    syncFromPercent();
    updatePriceInputs();
    refreshPreview();
    priceEditSource = null;
  }
});

document.body.classList.remove("is-locked");
if (window.startOrderAlerts) {
  window.startOrderAlerts(request);
}

const bootParams = new URLSearchParams(location.search);
const fromBarcode = bootParams.get("barcode");
const fromProductId = Number(bootParams.get("product_id") || 0);

async function openProductFromQuery(productId) {
  const product = await request(`/api/v1/stock/catalog/${productId}`);
  renderCatalogProduct(product);
  catalogProduct.scrollIntoView({ behavior: "smooth", block: "start" });
}

if (fromProductId > 0) {
  openProductFromQuery(fromProductId).catch((error) => showNotice(error.message, "error"));
} else if (fromBarcode) {
  barcodeInput.value = fromBarcode;
  previewScan().catch((error) => showNotice(error.message, "error"));
} else {
  barcodeInput.focus();
}

searchCatalog().catch((error) => showNotice(error.message, "error"));
