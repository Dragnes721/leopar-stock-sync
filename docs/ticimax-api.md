# Ticimax SOAP (UrunServis / SiparisServis)

Official WSDL (domain from env, never hardcoded):

- `https://{TICIMAX_DOMAIN}/Servis/UrunServis.svc?wsdl`
- `https://{TICIMAX_DOMAIN}/Servis/SiparisServis.svc?wsdl`

Auth: `TICIMAX_UYE_KODU` on every call. Client: `zeep.AsyncClient` + `httpx.AsyncClient` `AsyncTransport` + `SqliteCache`. Never `zeep.Client`. Singleton in FastAPI lifespan; `aclose` on shutdown.

Stock **to** Ticimax is quantity only. Do not set `SatisFiyati` / `IndirimliFiyati` on push (`VaryasyonAyar` price flags stay false). Label/list price **from** Ticimax is stored locally during pull (`products.base_price` ← `SatisFiyati`).

## SOAP operations (PDF + live WSDL)

| Job | Call |
|---|---|
| Product cards / names | `SelectUrun(UyeKodu, UrunFiltre, UrunSayfalama)` → `List<UrunKarti>` (`ID`, `UrunAdi`) |
| Variations / stock | `SelectVaryasyon(UyeKodu, VaryasyonFiltre, UrunSayfalama)` |
| Stock push | `VaryasyonGuncelle` with `StokAdedi` and `VaryasyonAyar.StokAdediGuncelle=true` (no standalone `StokAdediGuncelle` method) |
| Pending orders | `SelectSiparis` with `EntegrasyonAktarildi=0`, `UrunGetir=true`, `OdemeGetir=true`, `SiparisDurumu=-1`, `OdemeDurumu=-1`, `OdemeTipi=-1`, `OdemeTamamlandi=-1`, and `SiparisTarihiBas` = last 14 days. Do **not** send `TedarikciID=-1` (live API treats it as a supplier filter). Empty result may arrive as the exact SOAP Fault `Tedarikçiye bağlı siparişler bulunamadı` → treat as `[]`. Any other Fault or transport error is raised. Ingest only `StokDustu=true` and non-cancelled orders. |
| Mark ingested | `SetSiparisAktarildi(UyeKodu, SiparisId)` |
| Cancel / return | After ingest, last 30 days of `sale_events` Ticimax sales without a matching `kind=return` are checked with `SelectSiparis`. If the order is cancelled, one `kind=return` row is written (`external_id` = sale id + `:return`). Stock is not changed here; `ticimax_pull` restores quantity. |

Match key is **normalized barcode** (`strip`). Skip and log rows without barcode. Pushed quantity is `max(0, stock)`.

`UrunAdi` lives on `UrunKarti`, not on the variation. Pull builds `UrunKartiID → UrunAdi` from `SelectUrun`, then joins `SelectVaryasyon` (`product_card_id` / nested `Varyasyonlar` / variation `ID`). Size/color from `Varyasyon.Ozellikler` (`Tanim`/`Deger`, e.g. Numara/Beden).

## Locked design (do not regress)

### 1. Double-drop protection (orders vs pull)

When `ecommerce_orders` deducts local `stock_amount` for a Ticimax order, the **same DB transaction** must also decrease `variants.ticimax_stock_amount` by the same qty. Otherwise the next `stock_pull` treats the remote drop as a new delta and deducts POS stock twice.

### 2. Alembic 009 — empty Ticimax baseline, not IdeaSoft copy

Do **not** copy `ideasoft_stock_amount` into `ticimax_stock_amount`. New columns start `NULL`:

- `variants.ticimax_stock_amount`
- `variants.ticimax_variation_id`
- `products.ticimax_product_card_id` (UrunKarti.ID; groups new variants)

### 3. First-seen baseline (ilk kurulum)

For a local variant with `ticimax_stock_amount IS NULL` (including a brand-new UPSERT row):

- Treat Ticimax `StokAdedi` as the opening quantity.
- Write **both** `variants.stock_amount` and `variants.ticimax_stock_amount` to that value.
- Do **not** apply a delta on that first sighting.

Later pulls: `stock_amount += (remote - ticimax_stock_amount)` then `ticimax_stock_amount = remote`. POS sales remain the live local decrement; Ticimax push is outbox.

### 4. UPSERT — new products from Ticimax (duplicate guard)

`stock_pull` must not only update known barcodes. If a Ticimax barcode is missing locally:

1. Resolve/create `products` by `ticimax_product_card_id` (fallback stock_code `TX-{UrunKartiID}` or TedarikciKodu).
2. **Before creating a new product:** if any sibling barcode on that card (or matching SKU/`stock_code`) already exists locally, attach `ticimax_product_card_id` to that product — do not split one shoe across two product cards.
3. Set `products.name` from `UrunKarti.UrunAdi`, size/color from variation özellikler.
4. Insert `variants` (barcode unique) with first-seen baseline stock (rule 3).
5. Persist `ticimax_variation_id` and variant `list_price` / `sale_price` from Ticimax.

Otherwise new panel SKUs never appear on POS or etiket.

### 5. No N+1 SelectVaryasyon on push

`push_stock` uses `variants.ticimax_variation_id` when set. `SelectVaryasyon` by barcode only if NULL; then persist the ID.

### 6. Label price from DB

Every `stock_pull` writes Ticimax prices onto `variants.list_price` / `variants.sale_price` and `products.base_price`. Etiket UI reads the DB (no live SOAP per select). Optional **Fiyatı Ticimax'tan Yenile** may call `refresh_variation_price` (SOAP on demand only).

### 7. Outbox backoff / dead-letter

`ecommerce_push_outbox` claims due `status=pending` rows with `SKIP LOCKED`. Failures use exponential backoff (`attempts`). After max attempts the row is `status=dead` so one bad barcode cannot block the queue or forever skip pull deltas for healthy SKUs.

## Adım 3–4 kilitleri

- `variants.ticimax_variation_id`: pull yazar; `push_stock` doluysa `SelectVaryasyon` atlamaz.
- `ecommerce_orders`: `StokDustu=true` siparişte yerel `stock_amount` ve `ticimax_stock_amount` canlı Ticimax `StokAdedi` hedefine hizalanır; `ticimax_pull` aynı düşümü önceden uyguladıysa ikinci kez düşülmez. Ticimax outbox'a **geri push yok** (Trendyol outbox olabilir). `StokDustu!=true` ve iptal siparişler atlanır; `SetSiparisAktarildi` çağrılmaz. Aynı `SiparisID` için `sale_events` varsa stok tekrar düşmez. İptal edilen aktarılmış sipariş için tek `kind=return` yazılır; stok iadesi `ticimax_pull` işidir.
- Outbox barkod unique UPSERT; başarılı push → `ticimax_stock_amount = pushed_qty` ve `ticimax_pushed_at`. Pull, **pending** (not dead) outbox barkodlarına ve `TICIMAX_PULL_COOLDOWN_SECONDS` (varsayılan 60) içindeki son başarılı push'a delta uygulamaz; bu pencerede `ticimax_stock_amount` eski remote ile güncellenmez.
- İlk kurulum: `ticimax_stock_amount IS NULL` → hem `stock_amount` hem `ticimax_stock_amount` = remote (delta yok). UPSERT bilinmeyen barkodları oluşturur; sibling barkod/SKU ile mevcut ürüne bağlar.
- KDV: `KdvDahil=false` ise `list_price`/`sale_price` `KdvOrani` ile brütlenir (`ROUND_HALF_UP`, 2 ondalık); DTO `tax_included=true`.
- Etiket fiyatı yerel DB (`variants.list_price` / `sale_price` ← pull); canlı SOAP yok. İsteğe bağlı yenileme Adım 5.
- `VaryasyonGuncelle` yalnız `StokAdediGuncelle=true`.
- IdeaSoft REST / OAuth kaldırıldı. `oauth_tokens` tablosu ve geçmiş `sale_events.channel="ideasoft"` kayıtları durur; raporlar legacy channel'ı site satışına map eder.

### Identity and idempotency

- `sale_events (channel, external_id)` unique: channel `ticimax`, `external_id` = `SiparisID`
- POS local stock is ACID; Ticimax push is outbox/async
- Trendyol stays barcode + quantity only; never send prices
