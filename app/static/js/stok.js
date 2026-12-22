const KEY_STORAGE = "leopar.pos.apiKey";

const notice = document.getElementById("stok-notice");
const catalogQ = document.getElementById("catalog-q");
const stockFilter = document.getElementById("stock-filter");
const catalogList = document.getElementById("catalog-list");
const catalogProduct = document.getElementById("catalog-product");
const scanForm = document.getElementById("stok-scan-form");
const barcodeInput = document.getElementById("stok-barcode");
const syncBanner = document.getElementById("sync-banner");
const syncBannerText = document.getElementById("sync-banner-text");
const syncDetail = document.getElementById("sync-detail");
const btnSyncDetail = document.getElementById("btn-sync-detail");
const btnSyncRetry = document.getElementById("btn-sync-retry");
const btnCatalogSync = document.getElementById("btn-catalog-sync");
const catalogSyncSummary = document.getElementById("catalog-sync-summary");
const catalogActiveTotal = document.getElementById("catalog-active-total");

let searchTimer = 0;
let currentProduct = null;
/** @type {Record<number, { expected: number, value: number }>} */
let editState = {};
let outboxHealth = null;
let detailOpen = false;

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
      "Content-Type": "application/json",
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
    const err = new Error(
      typeof payload?.detail === "string"
        ? payload.detail
        : payload?.detail?.message || `Hata (${response.status})`,
    );
    err.status = response.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

function attr(value) {
  return String(value || "")
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/</g, "&lt;");
}

function hasBarcode(row) {
  return Boolean(String(row.barcode || "").trim());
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

function sizeSortKey(size) {
  const text = String(size || "").trim();
  if (/^\d+(\.\d+)?$/.test(text)) {
    return [0, Number(text)];
  }
  return [1, text.toLocaleLowerCase("tr")];
}

function sortVariants(variants) {
  return [...(variants || [])].sort((a, b) => {
    const colorCmp = displayColor(a.color).localeCompare(displayColor(b.color), "tr", {
      sensitivity: "base",
    });
    if (colorCmp) return colorCmp;
    const ka = sizeSortKey(a.size);
    const kb = sizeSortKey(b.size);
    if (ka[0] !== kb[0]) return ka[0] - kb[0];
    if (ka[1] !== kb[1]) return ka[1] < kb[1] ? -1 : 1;
    return 0;
  });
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

function dirtyCount() {
  return Object.values(editState).filter((row) => row.value !== row.expected).length;
}

function updateSaveBar() {
  const bar = document.getElementById("stok-save-bar");
  if (!bar) return;
  const n = dirtyCount();
  bar.hidden = n === 0;
  const label = document.getElementById("stok-dirty-count");
  if (label) label.textContent = `${n} değişiklik`;
}

function renderCatalogList(rows) {
  const activeStock = rows.reduce((sum, row) => sum + (Number(row.total_stock) || 0), 0);
  if (catalogActiveTotal) {
    catalogActiveTotal.textContent = `Aktif stok: ${activeStock}`;
  }
  if (!rows.length) {
    catalogList.innerHTML = `<p class="lede">Ürün bulunamadı.</p>`;
    return;
  }
  catalogList.innerHTML = rows
    .map(
      (row) => `
      <button class="catalog-item ${currentProduct && currentProduct.id === row.id ? "is-active" : ""}" type="button" data-product-id="${row.id}">
        ${catalogThumb(row.image_url)}
        <span>
          <strong>${attr(row.name)}</strong>
          <small>${attr(row.brand)} · ${attr(row.stock_code)} · ${row.variant_count} beden · stok ${row.total_stock ?? 0}</small>
        </span>
      </button>`,
    )
    .join("");
}

function renderCatalogProduct(product) {
  currentProduct = product;
  editState = {};
  const variants = sortVariants(product.variants || []);
  for (const row of variants) {
    editState[row.variant_id] = {
      expected: Number(row.stock_amount) || 0,
      value: Number(row.stock_amount) || 0,
    };
  }

  catalogProduct.hidden = false;
  catalogProduct.innerHTML = `
    <div class="family-head etiket-product-head">
      ${catalogThumb(product.image_url, "catalog-thumb-lg")}
      <div class="etiket-product-meta">
        <h3>${attr(product.name)}</h3>
        <p class="lede">${attr(product.brand)} · ${attr(product.stock_code)} · toplam stok ${product.total_stock ?? 0}</p>
      </div>
    </div>

    <div class="etiket-toolbar stok-toolbar">
      <button id="btn-save-stock" class="btn btn-primary" type="button">Stokları kaydet</button>
      <button id="btn-etiket" class="btn btn-secondary" type="button">Etiket Bas</button>
      <strong id="stok-dirty-count" class="etiket-total">0 değişiklik</strong>
    </div>
    <div id="stok-save-bar" class="stok-save-hint" hidden>
      Kaydedilmemiş değişiklik var. Kaydet yalnızca değişen satırları gönderir.
    </div>

    <div class="etiket-size-table-wrap">
      <table class="etiket-size-table">
        <thead>
          <tr>
            <th>Renk</th>
            <th>Numara</th>
            <th>Barkod</th>
            <th>Stok</th>
          </tr>
        </thead>
        <tbody>
          ${variants
            .map((row) => {
              const ok = hasBarcode(row);
              const color = displayColor(row.color);
              const state = editState[row.variant_id];
              return `
              <tr class="${ok ? "" : "is-disabled"}" data-variant-id="${row.variant_id}">
                <td>${color ? attr(color) : `<span class="etiket-muted">—</span>`}</td>
                <td><strong class="etiket-size-cell">${attr(row.size)}</strong></td>
                <td class="etiket-barcode-cell">
                  ${
                    ok
                      ? attr(row.barcode)
                      : `<span class="etiket-warn">Barkodsuz — siteye senkron olmaz</span>`
                  }
                </td>
                <td>
                  <input
                    class="stok-qty-input"
                    type="number"
                    min="0"
                    step="1"
                    value="${state.value}"
                    data-variant-id="${row.variant_id}"
                  />
                </td>
              </tr>`;
            })
            .join("")}
        </tbody>
      </table>
    </div>
  `;
  updateSaveBar();
}

async function searchCatalog() {
  const q = catalogQ.value.trim();
  const stock = stockFilter.value || "all";
  const rows = await request(
    `/api/v1/stock/catalog?q=${encodeURIComponent(q)}&stock=${encodeURIComponent(stock)}`,
  );
  renderCatalogList(rows);
}

async function openProduct(productId) {
  const product = await request(`/api/v1/stock/catalog/${productId}`);
  renderCatalogProduct(product);
  await searchCatalog();
  catalogProduct.scrollIntoView({ behavior: "smooth", block: "start" });
}

async function openByBarcode(barcode) {
  const data = await request(
    `/api/v1/stock/lookup?barcode=${encodeURIComponent(barcode)}`,
  );
  const productId = data.product_id;
  if (!productId) {
    throw new Error("Ürün kimliği bulunamadı");
  }
  await openProduct(productId);
}

async function saveStock() {
  if (!currentProduct) return;
  const items = Object.entries(editState)
    .filter(([, row]) => row.value !== row.expected)
    .map(([variantId, row]) => ({
      variant_id: Number(variantId),
      expected_stock: row.expected,
      new_stock: Math.max(0, Math.round(row.value)),
    }));
  if (!items.length) {
    showNotice("Değişiklik yok.", "ok");
    return;
  }
  try {
    const result = await request("/api/v1/stock/manual", {
      method: "PUT",
      body: JSON.stringify({
        product_id: currentProduct.id,
        items,
      }),
    });
    currentProduct = {
      ...currentProduct,
      variants: result.variants,
      total_stock: result.variants.reduce((sum, row) => sum + (row.stock_amount || 0), 0),
    };
    renderCatalogProduct(currentProduct);
    await searchCatalog();
    await loadOutboxHealth();
    showNotice(`${result.updated} stok güncellendi.`, "ok");
  } catch (error) {
    if (error.status === 409 && error.payload?.detail?.conflicts) {
      const n = error.payload.detail.conflicts.length;
      await openProduct(currentProduct.id);
      showNotice(
        `Çakışma: ${n} satır güncellenmişti; hiçbir değişiklik kaydedilmedi. Güncel stoklar yüklendi.`,
        "error",
      );
      return;
    }
    throw error;
  }
}

function renderSyncDetail() {
  if (!outboxHealth || !outboxHealth.items?.length) {
    syncDetail.innerHTML = `<p class="lede">Hatalı kayıt yok.</p>`;
    return;
  }
  syncDetail.innerHTML = `
    <ul class="sync-detail-list">
      ${outboxHealth.items
        .map((item) => {
          const title = [item.product_name, item.size, item.color]
            .filter(Boolean)
            .join(" · ");
          return `
          <li>
            <strong>${attr(item.barcode)}</strong>
            <span>${attr(title || item.variant_code || "—")} · ${attr(item.status)} · deneme ${item.attempts}${item.stock_amount != null ? ` · stok ${item.stock_amount}` : ""}</span>
            <small>${attr(item.last_error || "")}</small>
          </li>`;
        })
        .join("")}
    </ul>
  `;
}

async function loadOutboxHealth() {
  outboxHealth = await request("/api/v1/stock/outbox-health");
  const bad = (outboxHealth.dead || 0) + (outboxHealth.pending_due || 0);
  if (!bad && !(outboxHealth.items || []).length) {
    syncBanner.hidden = true;
    syncDetail.hidden = true;
    detailOpen = false;
    return;
  }
  syncBanner.hidden = false;
  syncBannerText.textContent =
    `Senkronizasyon uyarısı: ${outboxHealth.dead} dead, ${outboxHealth.pending_due} bekleyen` +
    (outboxHealth.items?.length ? ` · ${outboxHealth.items.length} detay` : "");
  if (detailOpen) {
    syncDetail.hidden = false;
    renderSyncDetail();
  }
}

async function retryOutbox() {
  const result = await request("/api/v1/stock/outbox-retry", {
    method: "POST",
    body: JSON.stringify({ all_dead: true }),
  });
  showNotice(`${result.reset} kayıt yeniden kuyruğa alındı.`, "ok");
  await loadOutboxHealth();
}

catalogQ.addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    searchCatalog().catch((error) => showNotice(error.message, "error"));
  }, 250);
});

stockFilter.addEventListener("change", () => {
  searchCatalog().catch((error) => showNotice(error.message, "error"));
});

catalogList.addEventListener("click", (event) => {
  const btn = event.target.closest("[data-product-id]");
  if (!btn) return;
  openProduct(Number(btn.dataset.productId)).catch((error) =>
    showNotice(error.message, "error"),
  );
});

catalogProduct.addEventListener("input", (event) => {
  const input = event.target.closest("[data-variant-id]");
  if (!input) return;
  const id = Number(input.dataset.variantId);
  if (!editState[id]) return;
  const raw = Number(input.value);
  editState[id].value = Number.isFinite(raw) && raw >= 0 ? Math.round(raw) : 0;
  if (editState[id].value !== Math.round(raw)) input.value = String(editState[id].value);
  const tr = input.closest("tr");
  if (tr) tr.classList.toggle("is-dirty", editState[id].value !== editState[id].expected);
  updateSaveBar();
});

catalogProduct.addEventListener("click", (event) => {
  if (event.target.closest("#btn-save-stock")) {
    saveStock().catch((error) => showNotice(error.message, "error"));
    return;
  }
  if (event.target.closest("#btn-etiket") && currentProduct) {
    location.href = `/etiket?product_id=${currentProduct.id}`;
  }
});

scanForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const barcode = barcodeInput.value.trim();
  if (!barcode) {
    showNotice("Barkod yazın veya okutun.", "error");
    return;
  }
  try {
    await openByBarcode(barcode);
    barcodeInput.value = "";
    showNotice("");
  } catch (error) {
    showNotice(error.message, "error");
  }
});

btnSyncDetail.addEventListener("click", () => {
  detailOpen = !detailOpen;
  syncDetail.hidden = !detailOpen;
  btnSyncDetail.textContent = detailOpen ? "Gizle" : "Detay";
  if (detailOpen) renderSyncDetail();
});

btnSyncRetry.addEventListener("click", () => {
  retryOutbox().catch((error) => showNotice(error.message, "error"));
});

function renderCatalogSyncSummary(report) {
  if (!catalogSyncSummary) return;
  const counts = report.counts || {};
  const lines = [
    `Yeni kart: ${counts.new_cards || 0}`,
    `Yeni varyant: ${counts.new_variants || 0}`,
    `Güncelleme: ${counts.updates || 0}`,
    `Arşiv: ${counts.archives || 0}`,
    `Pasif atlanan: ${counts.skipped_inactive || 0}`,
    `OLD- atlanan: ${counts.skipped_old_prefix || 0}`,
    `Barkod çakışması: ${counts.duplicate_ticimax_barcode || 0}`,
  ];
  const samples = []
    .concat(report.new_cards || [])
    .concat(report.archives || [])
    .concat(report.duplicate_ticimax_barcode || [])
    .slice(0, 12)
    .map((row) => {
      const label = row.stock_code || row.barcode || row.name || "kayıt";
      return `<li><strong>${attr(label)}</strong> <span>${attr(row.action)} · ${attr(row.reason || "")}</span></li>`;
    })
    .join("");
  catalogSyncSummary.hidden = false;
  catalogSyncSummary.innerHTML = `
    <p class="lede">${report.dry_run ? "Önizleme (veritabanına yazılmadı)" : "Katalog senkronu uygulandı"} · ${lines.join(" · ")}</p>
    ${samples ? `<ul class="sync-detail-list">${samples}</ul>` : ""}
  `;
}

async function runCatalogSync() {
  if (!btnCatalogSync) return;
  btnCatalogSync.disabled = true;
  try {
    const preview = await request("/api/v1/sync/ticimax-catalog", {
      method: "POST",
      body: JSON.stringify({ dry_run: true, confirm: false }),
    });
    renderCatalogSyncSummary(preview);
    const counts = preview.counts || {};
    const pending =
      (counts.new_cards || 0) +
      (counts.new_variants || 0) +
      (counts.updates || 0) +
      (counts.archives || 0);
    if (!pending) {
      showNotice("Sitede POS'a eklenecek yeni aktif ürün yok. Çakışmalar özette.", "ok");
      return;
    }
    const ok = window.confirm(
      `Önizleme: ${counts.new_cards || 0} yeni kart, ${counts.new_variants || 0} yeni varyant, ` +
        `${counts.updates || 0} güncelleme, ${counts.archives || 0} arşiv. POS veritabanına yazılsın mı?`,
    );
    if (!ok) {
      showNotice("Katalog senkronu yazılmadı; yalnızca önizleme gösterildi.", "ok");
      return;
    }
    const applied = await request("/api/v1/sync/ticimax-catalog", {
      method: "POST",
      body: JSON.stringify({ dry_run: false, confirm: true }),
    });
    renderCatalogSyncSummary(applied);
    await searchCatalog();
    showNotice("Siteden yeni ürünler POS'a işlendi.", "ok");
  } finally {
    btnCatalogSync.disabled = false;
  }
}

if (btnCatalogSync) {
  btnCatalogSync.addEventListener("click", () => {
    runCatalogSync().catch((error) => showNotice(error.message, "error"));
  });
}

if (window.startOrderAlerts) {
  window.startOrderAlerts(request);
}

searchCatalog().catch((error) => showNotice(error.message, "error"));
loadOutboxHealth().catch(() => {});
barcodeInput.focus();
