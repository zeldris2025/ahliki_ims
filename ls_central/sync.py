"""Imports LS Central sales invoices into Warehouse Dispatch.

Each new invoice becomes an Invoice with dispatch status "pending", so it shows up for the WMS
dispatchers exactly like an uploaded one, and they clear it the same way. Item lines are matched
to catalogue products by SKU (LS Central item no.), then barcode. Lines with no match are kept on
the LS Central record and listed in a dispatch comment so nothing goes missing silently.
"""
import logging
import re
import tempfile
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

try:
    import fcntl     # Linux: the lock shared by the worker processes
except ImportError:  # Windows (runserver, tests)
    fcntl = None

from django.conf import settings
from django.db import IntegrityError, OperationalError, close_old_connections, transaction
from django.utils import timezone

from .client import LsCentralClient, LsCentralError
from .models import LsCentralInvoice, LsCentralSync

logger = logging.getLogger(__name__)

# Payment never matters: paid, unpaid and any other posted invoice is imported. These are left out
# because there is nothing to ship yet or any more.
NOT_FOR_DISPATCH = {'in review', 'canceled', 'corrective'}

# Drafts are imported too, labelled Draft, so the warehouse can start on them. Until they are posted
# they are refreshed on every sync (customer, total, lines) and removed if deleted in LS Central.
DRAFT = 'draft'


def _decimal(value, default='0'):
    try:
        return Decimal(str(value if value is not None else default))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def sale_time(value):
    """'2026-12-15T15:30:14.337' (a till's local time of sale) as an aware datetime, or None."""
    value = str(value or '').strip()
    if 'T' not in value:
        return None     # a date alone: no time to show
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timezone.make_aware(moment) if timezone.is_naive(moment) else moment


def _site(doc):
    return str(doc.get('shortcutDimension1Code') or '').strip().upper()[:20]


def _norm(text):
    return re.sub(r'\s+', ' ', str(text or '')).strip().lower()


class ProductMatcher:
    """Finds the catalogue product for an LS Central line.

    LS Central item numbers (e.g. AL10000097) are usually not the catalogue SKUs, so after SKU and
    barcode the line description is matched against product names. Products often exist once per
    unit of measure under the same name (6-pack and case of 24), so ties go to the product whose
    unit matches the line's unit, then to the closest price.

    Lines that still have no match are looked up in LS Central (with `client`): inventory items
    are added to the catalogue, services and non-inventory items (freight, sundries) are not.
    """

    def __init__(self, client=None):
        self._by_name = self._by_sku = self._by_barcode = None
        self.client = client
        self._cards = {}
        self.created = []

    def _load(self):
        """Read the catalogue once per sync, so matching a line costs no database query."""
        if self._by_sku is not None:
            return
        from inventory.models import Product
        self._by_sku, self._by_barcode, self._by_name = {}, {}, defaultdict(list)
        for product in Product.objects.order_by('pk'):
            self._remember(product)

    def reload(self):
        """Read the catalogue again (after a rolled-back transaction) and drop lost new products."""
        from inventory.models import Product
        self._by_sku = None
        kept = set(Product.objects.filter(pk__in=[p.pk for p in self.created]).values_list('pk', flat=True))
        self.created = [p for p in self.created if p.pk in kept]

    def _remember(self, product):
        self._by_sku.setdefault(product.sku.lower(), product)
        if product.barcode:
            self._by_barcode.setdefault(product.barcode, product)
        if product.is_active:
            self._by_name[_norm(product.name)].append(product)

    def item_card(self, item_id):
        """The LS Central item card, or None when it can't be read (tried again next sync)."""
        lookup = getattr(self.client, 'item', None)
        if not item_id or not lookup:
            return None
        if item_id not in self._cards:
            try:
                self._cards[item_id] = lookup(item_id) or None
            except LsCentralError as exc:
                logger.warning('LS Central item %s could not be read: %s', item_id, exc)
                self._cards[item_id] = None
        return self._cards[item_id]

    def create(self, row, invoice_number):
        """Add the line's item to the catalogue. Returns the product, or None for non-stock lines.

        Uses the LS Central item card when the app may read it (and skips services / non-inventory
        items such as freight); otherwise the product is made from the invoice line itself.
        """
        from inventory.models import Product
        card = self.item_card(row.get('item_id')) or {}
        if card and str(card.get('type') or 'Inventory') != 'Inventory':
            row['non_stock'] = True
            return None
        sku = str(card.get('number') or row['item_no'] or '').strip()[:100]
        if not sku:
            return None
        self._load()
        existing = self._by_sku.get(sku.lower())
        if existing:
            return existing
        line_price = Decimal(row['unit_price']) if row['unit_price'] else None
        product = Product.objects.create(
            sku=sku,
            name=(row['description'] or card.get('displayName') or sku).strip()[:200],
            unit=(row['unit'] or card.get('baseUnitOfMeasureCode') or 'each').lower()[:50],
            unit_price=line_price if line_price is not None else _decimal(card.get('unitPrice')),
            cost_price=_decimal(card.get('unitCost')),
            barcode=str(card.get('gtin') or '')[:200],
            description=f'Added automatically from LS Central invoice {invoice_number}.',
        )
        self._remember(product)
        self.created.append(product)
        return product

    def match(self, item_no, description='', unit='', unit_price=None):
        self._load()
        item_no = (item_no or '').strip()
        if item_no:
            product = self._by_sku.get(item_no.lower()) or self._by_barcode.get(item_no)
            if product:
                return product
        candidates = self._by_name.get(_norm(description), [])
        if len(candidates) <= 1:
            return candidates[0] if candidates else None
        same_unit = [p for p in candidates if _norm(p.unit) == _norm(unit)] if unit else []
        candidates = same_unit or candidates
        if unit_price is not None:
            candidates = sorted(candidates, key=lambda p: abs(p.unit_price - unit_price))
        return candidates[0]


def _line_rows(doc):
    """The invoice's lines as plain dicts, in LS Central order, for storing and display."""
    rows = []
    for line in doc.get('salesInvoiceLines') or []:
        qty = _decimal(line.get('quantity'))
        price = _decimal(line.get('unitPrice'))
        discount = _decimal(line.get('discountPercent'))
        amount = line.get('netAmount', line.get('amountExcludingTax'))
        amount = _decimal(amount) if amount is not None else (qty * price * (1 - discount / 100))
        rows.append({
            'line_type': line.get('lineType') or 'Item',
            'item_id': line.get('itemId') or '',
            'item_no': line.get('lineObjectNumber') or line.get('itemNumber') or '',
            'description': line.get('description', ''),
            'quantity': str(qty), 'unit': line.get('unitOfMeasureCode', ''),
            'unit_price': str(price) if line.get('unitPrice') is not None else '', 'discount_percent': str(discount),
            'amount': str(amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
            'tax_percent': str(_decimal(line['taxPercent'])) if line.get('taxPercent') is not None else '',
            'shipment_date': str(line.get('shipmentDate') or '') if line.get('shipmentDate') not in EMPTY_VALUES else '',
        })
    return rows


EMPTY_VALUES = (None, '', '0001-01-01', '00000000-0000-0000-0000-000000000000')
LETTERHEAD_FIELDS = ('displayName', 'addressLine1', 'addressLine2', 'city', 'state', 'postalCode', 'country',
                     'phoneNumber', 'faxNumber', 'email', 'website', 'taxRegistrationNumber')


def _plain(value):
    """A value that can be stored as JSON (POS documents carry Decimals)."""
    if isinstance(value, Decimal):
        return format(value, 'f')
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _described(client, name, fetch):
    """What `fetch(client)` returns, asked once per client (so once per sync), or {} if LS Central
    refuses it. Test clients without the call get {} too."""
    cache = client.__dict__.setdefault('_ims_described', {}) if client is not None else {}
    if name not in cache:
        try:
            cache[name] = fetch(client) if client is not None and hasattr(client, name) else {}
        except LsCentralError as exc:
            logger.warning('LS Central %s unavailable: %s', name, exc)
            cache[name] = {}
    return cache[name]


def _header(doc, client=None):
    """The invoice's filled-in header fields, with the payment terms spelled out and the company
    letterhead added, ready to store on the LsCentralInvoice."""
    header = {k: _plain(v) for k, v in doc.items()
              if k != 'salesInvoiceLines' and not k.startswith('@') and v not in EMPTY_VALUES}
    terms = _described(client, 'payment_terms', lambda c: c.payment_terms()).get(doc.get('paymentTermsId'))
    if terms:
        header['paymentTerms'] = terms
    company = _described(client, 'company_information', lambda c: c.company_information())
    letterhead = {k: company[k] for k in LETTERHEAD_FIELDS if company.get(k) not in EMPTY_VALUES}
    if letterhead:
        header['company'] = letterhead
    return header


SYSTEM_NOTE_PREFIX = 'LS Central:'


def _build_items(invoice, rows, matcher):
    """Create the pick-list items from the LS Central lines. Returns (rows, unmatched)."""
    from inventory.models import DispatchComment, InvoiceItem

    unmatched, rounded, added, items = [], [], [], []
    for row in rows:
        qty = Decimal(row['quantity'])
        if row['line_type'] != 'Item' or qty <= 0:
            continue    # comments, G/L accounts, charges — nothing to pick
        price = Decimal(row['unit_price']) if row['unit_price'] else None
        product = matcher.match(row['item_no'], row['description'], row['unit'], price)
        if not product:
            product = matcher.create(row, invoice.invoice_number)
            if product:
                added.append(product)
        if not product:
            if not row.get('non_stock'):
                unmatched.append({k: row[k] for k in ('item_no', 'description', 'quantity', 'unit')})
            continue
        row['product_id'], row['sku'] = product.pk, product.sku
        whole = int(qty.quantize(Decimal('1'), rounding=ROUND_HALF_UP)) or 1
        if whole != qty:
            rounded.append(f'{product.name}: {qty} → {whole}')
        items.append(InvoiceItem(invoice=invoice, product=product, quantity=whole,
                                 unit_price=product.unit_price if price is None else price,
                                 discount_percent=Decimal(row['discount_percent'])))
    InvoiceItem.objects.bulk_create(items)

    notes = []
    if added:
        notes.append(f'{SYSTEM_NOTE_PREFIX} these items were not in the catalogue and have been added to '
                     'Products automatically. They have no stock in the system yet — receive it before '
                     'they can be ticked off:')
        notes += [f'• {p.sku} — {p.name}' for p in added]
    if unmatched:
        notes.append(f'{SYSTEM_NOTE_PREFIX} these lines have no matching product in the catalogue and '
                     'are not in the pick list — check them against the LS Central invoice:')
        notes += [f'• {u["item_no"] or "(no item no.)"} — {u["description"]} × {u["quantity"]} {u["unit"]}'.rstrip()
                  for u in unmatched]
    if rounded:
        notes.append(f'{SYSTEM_NOTE_PREFIX} part quantities were rounded to whole units:')
        notes += [f'• {r}' for r in rounded]
    if notes:
        DispatchComment.objects.create(invoice=invoice, author=None, body='\n'.join(notes))
    return rows, unmatched


def import_invoice(doc, matcher=None):
    """Create (or link) the Invoice for one LS Central invoice. Returns its LsCentralInvoice."""
    from inventory.models import Invoice

    matcher = matcher or ProductMatcher()
    number = str(doc.get('number') or '').strip()
    if not number:
        raise LsCentralError('An LS Central invoice has no number.')
    ls_status = str(doc.get('status') or '')
    header = _header(doc, matcher.client)

    with transaction.atomic():
        existing = Invoice.objects.filter(invoice_number=number).first()
        if existing:
            # LS Central decides the site, whoever uploaded the invoice: its lines are stored with it.
            existing.site = _site(doc)
            existing.save(update_fields=['site'])
            return LsCentralInvoice.objects.create(
                invoice=existing, ls_id=doc['id'], ls_number=number, ls_status=ls_status,
                invoice_date=_date(doc.get('invoiceDate')), linked_existing=True, lines=_line_rows(doc),
                receipt_no=str(doc.get('receiptNo') or '')[:30], header=header)

        invoice = Invoice.objects.create(
            invoice_number=number,
            cashier=None,
            site=_site(doc),
            customer_name=str(doc.get('customerName') or '')[:200],
            account_number=str(doc.get('customerNumber') or '')[:100],
            payment_method=doc.get('paymentMethod') or ('credit' if doc.get('customerNumber') else 'cash'),
            status='paid' if ls_status == 'Paid' else 'unpaid',
            dispatch_status='pending',
            due_date=_date(doc.get('dueDate')),
            total_amount=_decimal(doc.get('totalAmountIncludingTax')),
            tax_amount=_decimal(doc.get('totalTaxAmount')),
            salesperson=str(doc.get('salesperson') or doc.get('salespersonCode') or '')[:100],
            payment_terms=str(header.get('paymentTerms') or '')[:100],
            notes='Imported from LS Central.',
            # Till sales show when they were rung up, as on the receipt, not when they were imported.
            created_at=sale_time(doc.get('soldAt')) or timezone.now(),
        )

        rows, unmatched = _build_items(invoice, _line_rows(doc), matcher)
        return LsCentralInvoice.objects.create(
            invoice=invoice, ls_id=doc['id'], ls_number=number, ls_status=ls_status,
            invoice_date=_date(doc.get('invoiceDate')), unmatched_lines=unmatched, lines=rows,
            receipt_no=str(doc.get('receiptNo') or '')[:30], header=header)


def _refresh_lines(record_pk, doc, matcher):
    """Rebuild the pick list of a still-pending imported invoice from the latest LS Central data.

    Picks up products added to the catalogue (or better matching) since the import, and fills in the
    stored lines of invoices imported before they were kept. Returns 1 if the invoice was rebuilt.
    """
    record = LsCentralInvoice.objects.select_related('invoice').get(pk=record_pk)
    if record.linked_existing or record.invoice.dispatch_status != 'pending':
        return 0
    if record.lines and not record.unmatched_lines:
        return 0    # complete already
    return _rebuild(record, _line_rows(doc), matcher)


def _rebuild(record, rows, matcher):
    """Replace the invoice's pick list and system notes with ones built from `rows`. Returns 1 if it changed."""
    invoice = record.invoice
    with transaction.atomic():
        old = sorted(invoice.items.values_list('product_id', 'quantity'))
        invoice.items.all().delete()
        invoice.comments.filter(author=None, body__startswith=SYSTEM_NOTE_PREFIX).delete()
        rows, unmatched = _build_items(invoice, rows, matcher)
        record.lines, record.unmatched_lines = rows, unmatched
        record.save(update_fields=['lines', 'unmatched_lines'])
        return int(sorted(invoice.items.values_list('product_id', 'quantity')) != old)


def complete_pick_list(invoice):
    """Called when a dispatcher opens a pending LS Central invoice: lines that are still not in the
    catalogue are added to Products and put on the pick list. Returns the products added."""
    record = LsCentralInvoice.objects.select_related('invoice').filter(invoice=invoice).first()
    if (not record or record.linked_existing or not record.unmatched_lines or not record.lines
            or record.invoice.dispatch_status != 'pending'):
        return []
    try:
        client = LsCentralClient.from_settings()
    except LsCentralError:
        client = None   # not configured: build from the stored invoice lines alone
    matcher = ProductMatcher(client)
    keep = ('line_type', 'item_id', 'item_no', 'description', 'quantity', 'unit', 'unit_price',
            'discount_percent', 'amount', 'tax_percent', 'shipment_date')
    _rebuild(record, [{k: row.get(k, '') for k in keep} for row in record.lines], matcher)
    return matcher.created


def _watermark():
    """The invoice number to fetch after: the newest imported, or, when the last run left older
    invoices waiting (the batch limit), the number that run started after."""
    last = LsCentralSync.objects.filter(finished_at__isnull=False).first()
    if last and last.resume_after:
        return last.resume_after
    numbers = [n for n in LsCentralInvoice.objects.values_list('ls_number', flat=True) if n.isdecimal()]
    return max(numbers, key=int) if numbers else None


def newest_first(doc):
    """Sort key: the highest invoice number (then the latest date) first."""
    number = str(doc.get('number') or '')
    return int(number) if number.isdecimal() else -1, str(doc.get('invoiceDate') or '')


def _fetch_invoices(client, since, newest):
    """Invoices dated since `since`, plus any numbered after `newest`.

    The second query catches invoices posted now with an old date (e.g. month end), which the date
    filter alone never returns.
    """
    docs = client.sales_invoices(since)
    if not newest:
        return docs     # first sync: the date window only, not the whole history
    seen = {d.get('id') for d in docs}
    for doc in client.sales_invoices_after(newest):
        number = str(doc.get('number') or '')
        # LS Central compares numbers as text, where '99' comes after '106230'.
        if doc.get('id') not in seen and number.isdecimal() and int(number) > int(newest):
            docs.append(doc)
    return docs


class DatabaseBusy(Exception):
    """The database stayed locked by other work through every retry."""


def with_retry(func, *args, **kwargs):
    """Call func; when SQLite reports the database locked, wait and try again (each attempt has
    already waited the connection's own timeout). Raises DatabaseBusy if it never frees up.
    A ProductMatcher among the arguments forgets products whose insert was rolled back."""
    for attempt in range(3):
        try:
            return func(*args, **kwargs)
        except OperationalError as exc:
            if 'locked' not in str(exc) and 'busy' not in str(exc):
                raise
            logger.warning('Database busy (attempt %s): %s', attempt + 1, exc)
            for arg in args:
                if isinstance(arg, ProductMatcher):
                    arg.reload()
            time.sleep(2 + attempt * 3)
    raise DatabaseBusy('The database stayed busy')


# One sync at a time: a thread lock in this process, and a lock file shared by the server's worker
# processes (Linux, i.e. Docker/Azure). The operating system frees the file lock when its process
# dies, so a sync cut short by a restart never blocks the next one. Where file locks are not
# available, an unfinished LsCentralSync row younger than STALE_RUN counts as running.
_running = threading.Lock()
STALE_RUN = timedelta(minutes=15)
LOCK_FILE = Path(tempfile.gettempdir()) / 'ahliki-ls-central-sync.lock'
INTERRUPTED = 'Stopped part-way: the IMS was shut down or restarted during this sync. The next sync carries on.'


class _ProcessLock:
    """Non-blocking exclusive lock on LOCK_FILE; a no-op where fcntl is missing (Windows)."""

    def __init__(self):
        self.file = None

    def acquire(self):
        if fcntl is None:
            return True
        self.file = open(LOCK_FILE, 'a')
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.file.close()
            self.file = None
            return False

    def release(self):
        if self.file:
            fcntl.flock(self.file, fcntl.LOCK_UN)
            self.file.close()
            self.file = None

    @staticmethod
    def held_elsewhere():
        if fcntl is None:
            return False
        with open(LOCK_FILE, 'a') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False


def _unfinished():
    return LsCentralSync.objects.filter(finished_at__isnull=True, started_at__gte=timezone.now() - STALE_RUN)


def sync_running():
    if _running.locked():
        return True
    if fcntl is not None:
        return _ProcessLock.held_elsewhere()
    return _unfinished().exists()


def close_interrupted_runs():
    """Mark runs whose process died part-way as stopped. Only safe while holding the sync lock."""
    return LsCentralSync.objects.filter(finished_at__isnull=True).update(
        finished_at=timezone.now(), ok=False, message=INTERRUPTED)


def sync_invoices(user=None, days=None, client=None, force_pos=False, everything=False):
    """Import new LS Central invoices: back-office ones and store (POS) sales. Returns the
    LsCentralSync record of the run, or None when another sync is still running (two at once
    would only fight over the database). `force_pos` checks the stores now, not on their timer.
    `everything` (Sync now) imports all of the day's invoices, drafts and till sales in one go,
    instead of LS_CENTRAL_IMPORT_BATCH a run."""
    if not _running.acquire(blocking=False):
        return None
    process_lock = _ProcessLock()
    try:
        if not process_lock.acquire():
            return None     # another worker process is syncing
        if fcntl is not None:
            with_retry(close_interrupted_runs)  # we hold the lock, so an unfinished run is a dead one
        elif _unfinished().exists():
            return None
        return _sync(user, days, client, force_pos, everything)
    finally:
        process_lock.release()
        _running.release()


def in_background(sync, wait=20, **kwargs):
    """Run `sync` (sync_invoices) in its own thread, so a long import never holds up a page.
    Waits up to `wait` seconds. Returns ('busy', None) when a sync is already running,
    ('done', run) when it finished in time, otherwise ('running', None)."""
    if sync_running():
        return 'busy', None
    result = {}

    def work():
        try:
            result['run'] = sync(**kwargs)
        except Exception:
            logger.exception('LS Central sync failed')
        finally:
            close_old_connections()

    thread = threading.Thread(target=work, name='ls-central-sync-now', daemon=True)
    thread.start()
    thread.join(wait)
    if thread.is_alive():
        return 'running', None
    run = result.get('run')
    return ('done', run) if run is not None else ('busy', None)


def _sync(user, days, client, force_pos, everything=False):
    run = LsCentralSync.objects.create(triggered_by=user if user and user.is_authenticated else None)
    days = settings.LS_CENTRAL_SYNC_DAYS if days is None else days
    errors, rematched, from_stores = [], 0, 0
    batch, started, waiting = 0 if everything else settings.LS_CENTRAL_IMPORT_BATCH, 0, 0
    try:
        client = client or LsCentralClient.from_settings()
        matcher = ProductMatcher(client)
        # Kept until every new invoice is in, so a run that stops early never skips any.
        run.resume_after = _watermark() or ''
        docs = _fetch_invoices(client, timezone.localdate() - timedelta(days=days), run.resume_after)
        drafts, gone = _pending_drafts(client)
        seen = {d.get('id') for d in docs}
        docs += [d for d in drafts if d.get('id') not in seen]
        docs.sort(key=newest_first, reverse=True)
        known = dict(LsCentralInvoice.objects.filter(ls_id__in=[d.get('id') for d in docs])
                     .values_list('ls_id', 'pk'))
        for doc in docs:
            if not doc.get('id') or str(doc.get('status', '')).lower() in NOT_FOR_DISPATCH:
                continue
            if doc['id'] not in known:
                posted_draft = with_retry(_match_posted_draft, doc)
                if posted_draft:
                    known[doc['id']] = posted_draft
            if doc['id'] in known:
                rematched += with_retry(_refresh_draft, known[doc['id']], doc, matcher)
                run.updated += with_retry(_update_status, known[doc['id']], doc)
                rematched += with_retry(_refresh_lines, known[doc['id']], doc, matcher)
                with_retry(refresh_header, known[doc['id']], doc, matcher.client)
                continue
            if batch and started >= batch:
                waiting += 1    # older: left for the next sync
                continue
            started += 1
            try:
                record = with_retry(import_invoice, doc, matcher)
            except IntegrityError:
                continue    # imported at the same moment by another worker
            except LsCentralError as exc:
                errors.append(str(exc))
                continue
            if not record.linked_existing:
                run.imported += 1
                run.unmatched_lines += len(record.unmatched_lines)
        removed = sum(with_retry(_remove_deleted_draft, pk) for pk in gone)
        if not waiting:
            run.resume_after = ''
        if hasattr(client, 'web_service'):      # store sales come from the ledgers
            from .pos import sync_pos
            from .tills import sync_tills
            try:
                from_stores = sync_pos(client, matcher, force=force_pos, limit=0 if everything else None)
            except LsCentralError as exc:
                errors.append(f'Store (POS) invoices: {exc}')
            try:    # today's sales, before their statements are posted
                from_stores += sync_tills(client, matcher, limit=0 if everything else None)
            except LsCentralError as exc:
                errors.append(f"Today's till sales: {exc}")
            run.imported += from_stores
        run.ok = True
        parts = [f'{run.imported} new invoice{"s" if run.imported != 1 else ""} imported'
                 + (f' ({from_stores} from the store tills)' if from_stores else '')]
        if waiting:
            parts.append(f'{waiting} older invoice{"s" if waiting != 1 else ""} waiting for the next sync')
        if run.updated:
            parts.append(f'{run.updated} marked paid')
        if removed:
            parts.append(f'{removed} draft{"s" if removed != 1 else ""} deleted in LS Central '
                         'removed from Pending Dispatch')
        if matcher.created:
            parts.append(f'{len(matcher.created)} product{"s" if len(matcher.created) != 1 else ""} '
                         'added to the catalogue')
        if rematched:
            parts.append(f'{rematched} pick list{"s" if rematched != 1 else ""} filled in from new catalogue matches')
        if run.unmatched_lines:
            parts.append(f'{run.unmatched_lines} line{"s" if run.unmatched_lines != 1 else ""} '
                         'without a catalogue match')
        run.message = ', '.join(parts) + '.' + (' ' + ' '.join(errors) if errors else '')
    except LsCentralError as exc:
        run.message = str(exc)
    except DatabaseBusy:
        logger.warning('LS Central sync stopped: the database stayed busy')
        run.message = (f'{run.imported} new invoice{"s" if run.imported != 1 else ""} imported, then the '
                       'database stayed busy with other work, so the sync stopped. Nothing was lost: '
                       'the rest are imported on the next sync.')
    except Exception as exc:   # keep a record of unexpected failures too
        logger.exception('LS Central sync failed')
        run.message = f'Unexpected error: {exc}'
    run.finished_at = timezone.now()
    with_retry(run.save)
    try:
        prune_syncs()
    except DatabaseBusy:
        pass    # tried again after the next sync
    return run


SYNC_HISTORY = timedelta(days=7)    # the Recent syncs list keeps a week


def prune_syncs():
    """Delete sync records older than SYNC_HISTORY. Returns how many were deleted."""
    old = LsCentralSync.objects.filter(started_at__lt=timezone.now() - SYNC_HISTORY)
    return with_retry(old.delete)[0]


def _pending_drafts(client):
    """Fresh copies of the drafts still waiting in Pending Dispatch, whatever their date, so edits
    made in LS Central reach the pick list. A draft that has since been posted comes back as the
    posted invoice. Returns (docs, gone): gone are the records LS Central no longer has at all."""
    pending = list(LsCentralInvoice.objects.filter(
        ls_status__iexact=DRAFT, linked_existing=False, invoice__dispatch_status='pending')
        .values_list('pk', 'ls_id', 'ls_number'))
    if not pending:
        return [], []
    drafts = {d.get('id'): d for d in client.sales_invoices_where("status eq 'Draft'")}
    docs, gone = [], []
    for pk, ls_id, number in pending:
        doc = drafts.get(ls_id)
        if not doc:     # posted (keeping its id, or under a new one) or deleted
            found = client.sales_invoices_where(f"number eq '{str(number).replace(chr(39), chr(39) * 2)}'")
            doc = next((d for d in found if d.get('id') == ls_id), None) or next(
                (d for d in found if str(d.get('status', '')).lower() != DRAFT), None)
        if doc:
            docs.append(doc)
        else:
            gone.append(pk)
    return docs, gone


def _match_posted_draft(doc):
    """When a draft is posted under a new id, point its record at the posted invoice, so it is
    updated instead of imported twice. Returns the record's pk, or None."""
    if str(doc.get('status', '')).lower() == DRAFT:
        return None
    record = LsCentralInvoice.objects.filter(ls_number=str(doc.get('number') or '').strip(),
                                             ls_status__iexact=DRAFT).first()
    if not record:
        return None
    record.ls_id = doc['id']
    record.save(update_fields=['ls_id'])
    return record.pk


LINE_FIELDS = ('line_type', 'item_no', 'description', 'quantity', 'unit', 'unit_price', 'discount_percent', 'amount')


def _refresh_draft(record_pk, doc, matcher):
    """While an imported invoice is a draft and still pending, keep it in step with LS Central:
    customer, totals, and the pick list when the lines change. Returns 1 if the pick list changed."""
    record = LsCentralInvoice.objects.select_related('invoice').get(pk=record_pk)
    invoice = record.invoice
    if record.ls_status.lower() != DRAFT or record.linked_existing or invoice.dispatch_status != 'pending':
        return 0
    header = {
        'customer_name': str(doc.get('customerName') or '')[:200],
        'account_number': str(doc.get('customerNumber') or '')[:100],
        'total_amount': _decimal(doc.get('totalAmountIncludingTax')),
        'tax_amount': _decimal(doc.get('totalTaxAmount')),
        'due_date': _date(doc.get('dueDate')),
    }
    changed = [name for name, value in header.items() if getattr(invoice, name) != value]
    if changed:
        for name in changed:
            setattr(invoice, name, header[name])
        invoice.save(update_fields=changed)
    invoice_date = _date(doc.get('invoiceDate'))
    if record.invoice_date != invoice_date:
        record.invoice_date = invoice_date
        record.save(update_fields=['invoice_date'])
    rows = _line_rows(doc)
    if [[r.get(k) for k in LINE_FIELDS] for r in record.lines or []] == [[r[k] for k in LINE_FIELDS] for r in rows]:
        return 0
    return _rebuild(record, rows, matcher)


def refresh_header(record_pk, doc, client=None):
    """Store the latest header of an imported invoice (filling it in on invoices imported before
    headers were kept) and its payment terms. Returns 1 if anything changed."""
    record = LsCentralInvoice.objects.select_related('invoice').get(pk=record_pk)
    header = _header(doc, client)
    changed = 0
    if record.header != header:
        record.header = header
        record.save(update_fields=['header'])
        changed = 1
    terms = str(header.get('paymentTerms') or '')[:100]
    if terms and record.invoice.payment_terms != terms:
        record.invoice.payment_terms = terms
        record.invoice.save(update_fields=['payment_terms'])
        changed = 1
    return changed


def _remove_deleted_draft(record_pk):
    """A draft deleted in LS Central before it was dispatched: there is nothing to ship."""
    record = LsCentralInvoice.objects.select_related('invoice').filter(pk=record_pk).first()
    if not record or record.invoice.dispatch_status != 'pending':
        return 0
    logger.info('LS Central draft %s was deleted there; removing it from Pending Dispatch', record.ls_number)
    record.invoice.delete()     # its items, comments and this record go with it
    return 1


def _update_status(record_pk, doc):
    """Keep an imported invoice's payment status and site up to date. Returns 1 if it was marked paid."""
    record = LsCentralInvoice.objects.select_related('invoice').get(pk=record_pk)
    new_status = str(doc.get('status') or '')
    changed = 0
    if new_status == 'Paid' and record.invoice.status == 'unpaid':
        record.invoice.status = 'paid'
        record.invoice.save(update_fields=['status'])
        changed = 1
    site = _site(doc)
    if site and record.invoice.site != site:
        record.invoice.site = site
        record.invoice.save(update_fields=['site'])
    if record.ls_status != new_status:
        record.ls_status = new_status
        record.save(update_fields=['ls_status'])
    return changed
