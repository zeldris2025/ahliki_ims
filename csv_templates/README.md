# CSV import templates

These are the same files the admin serves from **Download CSV template**, kept here for reference.

Where to import (superuser / staff login required):

| Data | Admin page | Import URL |
| --- | --- | --- |
| Categories | Inventory → Categories | `/admin/inventory/category/import-csv/` |
| Suppliers | Inventory → Suppliers | `/admin/inventory/supplier/import-csv/` |
| Products | Inventory → Products | `/admin/inventory/product/import-csv/` |
| Vessel voyages | Inventory → Vessel voyages | `/admin/inventory/vesselvoyage/import-csv/` |
| Drivers | Inventory → Drivers | `/admin/inventory/driver/import-csv/` |

On each of those list pages there are two buttons at the top right: **Import CSV** and
**Download CSV template**.

## Rules

* The file must be UTF-8 CSV. In Excel: *Save As → CSV UTF-8 (Comma delimited)*.
* The header row must keep the exact column names below. Extra columns are ignored.
* Rows are **upserted**: matched on the unique key, created if new, updated if it already exists.
  * Category / Supplier key = `name`
  * Product key = `sku`
  * Vessel voyage / Driver key = `name` (capitals don't matter)
* On an update, blank optional cells leave the existing value alone.
* Blank rows are skipped. A bad row is reported by line number and the rest still import.

## Columns

**categories_template.csv**

| Column | Required | Notes |
| --- | --- | --- |
| name | yes | Unique key |
| description | no | Free text |

**vesselvoyage_template.csv** and **driver_template.csv** (the names offered in the CMS dropdowns)

| Column | Required | Notes |
| --- | --- | --- |
| name | yes | Unique key. `Vessel Voyage` or `Driver` also work as the heading |
| is_active | no | `no` hides the name from the dropdown; new names default to yes |

**suppliers_template.csv**

| Column | Required | Notes |
| --- | --- | --- |
| name | yes | Unique key |
| contact_name | no | |
| phone | no | |
| email | no | Must be a valid email if given |
| address | no | |

**products_template.csv**

| Column | Required | Notes |
| --- | --- | --- |
| sku | yes | Unique key |
| name | yes | |
| category | no | Category name — created automatically if missing |
| supplier | no | Supplier name — created automatically if missing |
| unit_price | no | e.g. `12.50`; defaults to 0 |
| cost_price | no | e.g. `8.00`; defaults to 0 |
| reorder_level | no | Whole number; defaults to 10 |
| unit | no | e.g. `each`, `kg`, `carton`; defaults to `each` |
| barcode | no | |
| description | no | |
| is_active | no | `yes`/`no`, `true`/`false`, `1`/`0`; defaults to yes |

Import order does not matter — importing products alone will create any missing
categories and suppliers by name. Import categories and suppliers first if you want
their descriptions and contact details filled in.

## Containers (CMS)

**containers_template.csv** is the same file the CMS serves from **⬇️ Download template** on the
import page. Import it with **⬆️ Import containers** on the Containers page (`/cms/containers/import/`):
you see a preview first and nothing is saved until you confirm. Custom broker login.

| Column | Required | Notes |
| --- | --- | --- |
| Container Code | yes | A code already sitting in a yard is updated (moved if the Yard differs), not duplicated |
| Description | no | |
| Yard | yes | Yard code, e.g. `HQ-ALW-VAI`, `PALISI`, `MATAUTU` |
| Status | yes | `FULL`, `STORAGE` or `EMPTY` |
| Owned | yes | Shipping line, e.g. `SWIRE`, `PFL`, `ALW`, `BBE/MSA`, `TSL` |
| Vessel Voyage | no | |
| A/Date | no | Arrival date, `DD/MM/YYYY` (also `2026-10-03`, `3-Oct-26`) |
| Driver | no | |
| Note | no | |
| Returned | no | `Yes` or `No`; blank = No |
| Transfer To | no | Yard code to move the container to. Saved as a transfer in its history, like the 🔁 Transfer button. Blank = stays put |
| Transfer Date | no | `DD/MM/YYYY`; blank = the day you import. Only with Transfer To |

`Yard` is where the container is (or arrived). For a new container it is added there and then
moved to `Transfer To`. For a container already in the system, a different `Yard` or a `Transfer To`
also moves it, and the move is recorded as a transfer. A row can't be both transferred and returned.

### The weekly container list

The import also reads the weekly **Full Container List** sheet as it is kept in Excel (File → Save As →
CSV UTF-8). Each yard section's `Containers … *Location* *Status* *Status* YARD DATE` header is found
automatically, and:

* **Location** is the yard (`HQ ALW VAI`, `PALISI YARD`, `MATAUTU-UTA`, `NSW`… are matched to yard codes;
  `NOT YET RELEASED` is the wharf). **Owned** `OWN ALW` is ALW, `MSA/BBE` is BBE/MSA.
* **End status** is used; if blank, **Start status**.
* The cell after A/DATE (Need, MT, Transfer…) goes into the container's note.
* **TRANSFER YARD** moves the container and records a transfer; the **DATE** beside it is the transfer
  date. A DATE with no transfer yard marks the container returned on that date.
* In the HQ section's **EMPTIES RETURNED** block on the right, a row that ends EMPTY (and is not being
  transferred) is marked returned. Side notes beside the list are ignored.

## Pending containers (CMS)

**pending_containers_template.csv** is the file the CMS serves from **⬇️ Import template** on the Pending
page (`/cms/pending/`). Import it with **⬆️ Import CSV** there: preview first, nothing saved until you confirm.

| Column | Required | Notes |
| --- | --- | --- |
| Container Code | yes | A code already pending is updated. A code already in a yard is reported and skipped |
| Description | no | |
| Owned | no | Shipping line. Needed before the container can be devanned |
| Vessel Voyage | no | |
| ETA | no | `DD/MM/YYYY`; an `A/Date` column is read as the ETA |
| Note | no | |

The header may sit under a title (first 10 rows). On an update, blank cells keep what is recorded.

## Returned containers (CMS)

**returned_containers_template.csv** is the file the CMS serves from **⬇️ Download template** on the import page.
Import it with **⬆️ Import CSV** on the Returned page (`/cms/returned/import/`): preview first, nothing saved until
you confirm. Delete the two example rows first.

| Column | Required | Notes |
| --- | --- | --- |
| Container Code | yes | A code in a yard is marked returned |
| Description | no | |
| Yard | see notes | The yard it left from. Needed when the container is not in a yard now; if it is, it must be that yard or blank |
| Status | see notes | `FULL`, `STORAGE` or `EMPTY` when it left. Needed when it is not in a yard now |
| Owned | see notes | Shipping line. Needed when it is not in a yard now |
| Vessel Voyage | no | |
| A/Date | no | `DD/MM/YYYY`. Tells two visits of the same container apart |
| Delivery Driver | no | Brought it to the yard |
| Returned Date | yes | `DD/MM/YYYY`; not in the future and not before the A/Date |
| Return Driver | no | Took it back to the wharf. A plain `Driver` column is read as this |
| Staff Name | no | Blank = the person importing |
| Note | no | |

A return already recorded (same code and returned date) is left alone. One recorded without a date gets its date
filled in. The same code can be on several rows, one per visit. Blank cells keep what is recorded.
