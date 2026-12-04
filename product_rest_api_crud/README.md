# Product Catalog REST API Full CRUD Synchronizer

Two-way REST API synchronization for the Odoo 18 product catalog — **POST, GET, PUT, DELETE**
— with an audit log, a self-healing retry queue, and a secured inbound API of its own.

![banner](static/description/banner.gif)

## What it does

**Outbound (Odoo → your external REST API)**
- Automatic POST on product create, PUT on product edit, DELETE on product delete — each
  switch is independent and off by default.
- Manual **Create / Pull / Update / Delete on API** buttons on the product form, which hide
  themselves automatically once their matching automatic switch is turned on.
- A product-level **Enable REST API Sync** pause switch: while off, the product makes zero
  outbound calls and is excluded from the inbound endpoints below.
- **Self-healing PUT**: if the remote record was deleted or expired (HTTP 404), the module
  automatically re-registers the product with a fresh POST instead of leaving it broken.
- Bulk tools: *Sync All Unsynced Products* and *Pull Updates from External API* from
  Settings, and the same two actions as server actions on the product list.

**Inbound (your systems → Odoo)**
- `GET /api/v1/products` and `GET /api/v1/products/<id>` return the active, synced products
  as clean JSON with numeric Odoo IDs.
- `POST`, `PUT` and `DELETE` on the same endpoints create, update and remove products from
  outside Odoo, protected by a dedicated **Inbound API Token** that is never displayed in a
  plain field and never sent to the external API.
- A product can also be pulled on demand (`Pull from API (GET)`), updating Odoo from the
  external record without ever triggering an outbound loop.

**Operations**
- A full audit log (`product.rest.api.log`) of every call, inbound or outbound: method, URL,
  JSON payload, HTTP status, latency, and state (success / failed / retried).
- A scheduled retry queue that attempts a failed outbound call up to 3 times, then stops.
- Multi-company record rules on the audit log, and read-only access for regular users.

## Requirements

- Odoo 18.0, Community or Enterprise.
- The `product`, `stock` and `bus` modules (installed by default with most Odoo setups).
- The Python `requests` library (already a standard Odoo dependency).

## Installation

1. Copy this folder into your custom addons path.
2. Update the apps list and install **Product Catalog REST API Full CRUD Synchronizer**.
3. Go to **Settings → General Settings → Product REST API CRUD Integration**.

## Configuration

| Setting | Purpose |
|---|---|
| REST API Base URL | The external API's collection endpoint, e.g. `https://api.example.com/products`. |
| Outbound API Key / Bearer Token | Sent as `Authorization: Bearer <key>` to the *external* API. Optional. |
| Request Timeout | Seconds to wait for the external API (5–120). |
| Inbound API Token | Required by callers of Odoo's own `/api/v1/products` write endpoints. Use **Generate Token**, then **Show / Copy Token**. Independent of the outbound key above, and never sent anywhere. |
| Auto-Create / Auto-Update / Auto-Delete | Automatic outbound sync switches, each hiding its matching manual button. |
| Auto-Pull | A 15-minute scheduled job that pulls every synced product from the external API. |
| Keep API Logs (days) | Audit log retention; 0 keeps every row forever. |

## Data sent to the external API

For every synchronized product, this module sends: product name, internal reference (SKU),
sales price, **cost price**, product type, category, barcode, active flag, the Odoo
database ID, and the company name. Review this list against your external API's own
privacy and security posture before enabling automatic sync in a production database. The
module's default REST API Base URL points at a public demo service
(`api.restful-api.dev`) — replace it before using real company data.

## Security model

- **Outbound key** and **inbound token** are two separate secrets. The outbound key goes
  out to the external API; the inbound token is required of anyone calling Odoo's own
  endpoints. Neither is ever sent to the other side.
- The inbound token is compared in constant time and is never rendered in a plain input;
  it is shown only in a one-time dialog with a Copy button.
- Inbound write endpoints (`POST`, `PUT`, `DELETE`) refuse every request (`403`) while no
  inbound token is configured — the module fails closed, not open.
- `GET` endpoints also work for a user already logged into Odoo, so the "View All Synced
  Products" button works without a token.
- The audit log is read-only for ordinary users, read/delete for product managers, and
  scoped per company by a multi-company record rule.

## Testing

A full automated test suite ships under `tests/` (enabled only when Odoo is started with
`--test-enable`), covering outbound sync, inbound endpoints, the retry queue, multi-company
isolation and real user permissions (not just the superuser). It never calls the public
internet; the external API is mocked in every test.

## Support

- **Developed by:** Gardas Uday Kiran
- **LinkedIn:** <https://www.linkedin.com/in/udaykirangardas>
- **More modules by this developer:** <https://apps.odoo.com/apps/browse?repo_maintainer_id=1184648>

## License

LGPL-3. See [`LICENSE`](LICENSE) for the full text.
