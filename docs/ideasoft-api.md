# IdeaSoft API Documentation

Official documentation: https://apidoc.ideasoft.dev/

## API Sections

| Section | URL | Purpose |
|---------|-----|---------|
| Admin API | https://apidoc.ideasoft.dev/docs/admin-api | Store management: products, orders, customers, stock |
| Store API | https://apidoc.ideasoft.dev/docs/store-api | Storefront-facing endpoints |
| Webhooks | https://apidoc.ideasoft.dev/docs/webhooks | Real-time event notifications |

## Authentication

IdeaSoft uses **OAuth 2.0**. Credentials are created in the store admin panel.

1. Log in to your store admin (e.g. `https://magaza.com/admin`)
2. Go to **Entegrasyonlar** → **API**
3. Click **Ekle** (Add) and create an application
4. Set **Yönlendirme Adresi** (redirect URI) to your app's callback URL
5. Save to get **Client ID** and **Client Secret**
6. Open **İzin Yönetimi** and grant **Okuma/Yazma** (read/write) for Catalog, Orders, and Shipping as needed

### API Base URL

```
https://{store-domain}/api
```

### OAuth Token Endpoint

```
POST https://{store-name}.myideasoft.com/oauth/v2/token
Content-Type: application/x-www-form-urlencoded

grant_type=refresh_token
&refresh_token={refresh_token}
&client_id={client_id}
&client_secret={client_secret}
```

### OAuth Authorization URL

```
GET https://{store-name}.myideasoft.com/panel/auth
    ?client_id={client_id}
    &response_type=code
    &redirect_uri={redirect_uri}
    &state={state}
```

### Example Configuration

```json
{
  "storeUrl": "https://magaza.com",
  "clientId": "your-client-id",
  "clientSecret": "your-client-secret",
  "redirectUri": "https://your-app.com/callback",
  "apiBase": "https://magaza.com/api",
  "scope": "orders products customers"
}
```

## Relevant for Stock Sync

For the leopar-stock-sync project, prioritize:

- **Admin API** — product and inventory read/write endpoints
- **Webhooks** — stock change notifications (if available)
- OAuth token refresh flow for long-running sync jobs

## Requirements

- IdeaSoft Starter plan or higher (REST API access included)
- Primary administrator account to create API applications
- Read/write permissions for catalog/inventory updates

## Notes

- Documentation is hosted on Stoplight and may require JavaScript to render
- Store API v8.0 authentication (V1) has been removed; use current Admin API auth
- Always verify endpoint details against the live docs before implementation
