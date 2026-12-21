# Trendyol Partner API

Official documentation:

- [Authorization](https://developers.trendyol.com/docs/2-authorization)
- [Servis limitleri](https://developers.trendyol.com/docs/1-servis-limitleri)
- [Stok ve fiyat güncelleme](https://developers.trendyol.com/docs/stok-ve-fiyat-güncelleme-updatepriceandinventory)
- Seller panel fields: Hesap Bilgilerim → Entegrasyon Bilgileri
  ([Akademi](https://akademi.trendyol.com/satici-bilgi-merkezi/detay/satici-paneli-entegrasyon-bilgileri))

## Panel fields → this project

| Panel | `.env` / usage |
|-------|----------------|
| Satıcı ID (Cari ID) | `TRENDYOL_SELLER_ID` in URL path |
| API Key | Basic Auth username |
| API Secret | Basic Auth password |
| Token | `base64(apiKey:apiSecret)` — computed, not stored |
| Entegrasyon Referans Kodu | Support tickets only, **not** sent to the API |
| Integration name (`leopar_sync`) | Own software → User-Agent `{sellerId} - SelfIntegration` |

Do not commit `.env`. Do not share keys on GitHub.

## Authentication

```
Authorization: Basic base64(API_KEY:API_SECRET)
User-Agent: {sellerId} - SelfIntegration
```

Production base URL: `https://apigw.trendyol.com/integration`

## Stock only (this project)

Leopar syncs **quantity**, never `salePrice` / `listPrice`.

| Direction | Endpoint | Notes |
|-----------|----------|--------|
| Push | `POST /inventory/sellers/{sellerId}/products/price-and-inventory` | `{"items":[{"barcode","quantity"}]}`. Max 1000 items, max 20_000 qty. Identical body cannot be repeated within 15 minutes — only send changed stock. Then poll `GET .../batch-requests/{batchRequestId}`. |
| Pull | `GET /product/sellers/{sellerId}/products/approved/inventory-and-price` | Match local variants by **barcode**. Page size max 100. `page * size` max 10_000. |

Default `TRENDYOL_PULL_OVERWRITE_STOCK=false`: inbound pull may baseline `trendyol_stock_amount` and never overwrites POS `stock_amount` or enqueues Ticimax. Trendyol sale/cancel quantity is applied by `trendyol_orders` (idempotent `sale_events`). Legacy overwrite (`true`) still applies marketplace deltas, but pending/in-flight outbox rows and `TRENDYOL_PULL_COOLDOWN_SECONDS` (default 300) block POS mutation after a push.

## Rate limits ([official table](https://developers.trendyol.com/docs/1-servis-limitleri))

Until 14 September 2026:

- Stock/price update: no documented per-minute cap (authorization still mentions **50 req / 10s / endpoint**)
- Approved inventory-and-price filter: **2000 req/min**

From 14 September 2026 (lowest listing tier, 50_000 products):

- Product Integration Read (includes inventory-and-price + batch result): **1000 req/min**
- Inventory & Price Write: **350 req/min**
- Per-barcode **price** updates: 30 req/min — does not apply; we never send prices

The client serializes calls and stays under 45 requests / 10 seconds. 429 is retried.
