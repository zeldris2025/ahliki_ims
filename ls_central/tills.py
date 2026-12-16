"""Today's store (POS) sales, read straight from the till transactions, before they are posted.

The ledgers (pos.py) only have a till sale once its store statement is posted, normally the next
working morning. The LS transaction tables have it as soon as the till closes the sale, so each sync
imports today's sales from there. When the statement is posted the ledger import finds the same
number already imported and leaves it alone, so nothing comes in twice.

A till transaction becomes invoice <store>-<terminal>-<transaction no.> when it is posted (e.g.
HDQ-HDQ07-4769). The number printed on the receipt (8830) is different: it is kept as the record's
receipt_no so a sale can be found by the receipt the customer holds.

In the transaction tables a sale has negative amounts and quantities, a refund positive ones.
Voided sales and refunds are not imported (the ledger import skips refunds too).
"""
import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.utils import timezone

from .models import LsCentralInvoice
from .pos import MAX_DAYS, not_yet_imported, save_invoices, store_of
from .sync import _decimal, sale_time, with_retry

logger = logging.getLogger(__name__)

HEADER_FIELDS = ('StoreNo,PosTerminalNo,TransactionNo,ReceiptNo,TransactionType,EntryStatus,Date,Time,'
                 'CustomerNo,GrossAmount,AmountToAccount,SaleIsReturnSale')
LINE_FIELDS = ('POSTerminalNo,TransactionNo,LineNo,ItemNo,Quantity,UnitOfMeasure,UOMQuantity,NetAmount')


def receipt_number(receipt, terminal):
    """'8830' for receipt 00000HDQ07000008830 on terminal HDQ07 — the number printed on the receipt."""
    receipt = str(receipt or '')
    tail = receipt.split(terminal, 1)[1] if terminal and terminal in receipt else receipt[-9:]
    return str(int(tail)) if tail.isdecimal() else receipt


def sold_at(header):
    """'2026-12-15T15:30:14.337' — when the sale was rung up, for putting the latest first."""
    return f"{header.get('Date') or ''}T{header.get('Time') or ''}"


def invoice_number(header):
    return f"{header.get('StoreNo')}-{header.get('PosTerminalNo')}-{header.get('TransactionNo')}"


def is_sale(header):
    """A finished, not voided sale (refunds and mixed transactions that refund more are not)."""
    return (header.get('TransactionType') == 'Sales'
            and str(header.get('EntryStatus') or '').strip() in ('', '_x0020_')     # not 'Voided'
            and not header.get('SaleIsReturnSale')
            and _decimal(header.get('GrossAmount')) < 0
            and store_of(invoice_number(header)) is not None)


def _sale_lines(client, headers, day):
    """The sales lines of these transactions: one query per terminal, run side by side."""
    by_terminal = defaultdict(list)
    for h in headers:
        by_terminal[h['PosTerminalNo']].append(int(h['TransactionNo']))

    def fetch(terminal):
        numbers = by_terminal[terminal]
        quoted = terminal.replace("'", "''")
        return client.analytics('lscTransSalesEntries', {
            '$filter': (f"POSTerminalNo eq '{quoted}' and Date eq {day.isoformat()} "
                        f'and TransactionNo ge {min(numbers)} and TransactionNo le {max(numbers)}'),
            '$select': LINE_FIELDS})

    rows = defaultdict(list)
    with ThreadPoolExecutor(max_workers=6) as pool:
        for terminal, found in zip(by_terminal, pool.map(fetch, list(by_terminal))):
            for row in found:
                rows[(terminal, int(row.get('TransactionNo') or 0))].append(row)
    return rows


def _document(header, lines, customer_name):
    number = invoice_number(header)
    total = -_decimal(header.get('GrossAmount'))
    on_account = _decimal(header.get('AmountToAccount')) > 0
    doc_lines, net = [], Decimal(0)
    for line in sorted(lines, key=lambda r: r.get('LineNo') or 0):
        # Quantity is in the base unit; UOMQuantity, when set, in the unit sold (11 BALE60, not 660 EACH).
        qty = -_decimal(line.get('UOMQuantity') or line.get('Quantity'))
        amount = -_decimal(line.get('NetAmount'))
        net += amount
        if not qty and not amount:
            continue
        doc_lines.append({
            'lineType': 'Item',
            'lineObjectNumber': line.get('ItemNo') or '',
            'description': line.get('ItemNo') or '',
            'quantity': format(qty.normalize(), 'f'),
            'unitOfMeasureCode': line.get('UnitOfMeasure') or '',
            'unitPrice': (amount / qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if qty else None,
            'netAmount': amount,
        })
    return {
        'id': f'POS:{number}',
        'number': number,
        'status': 'Open' if on_account else 'Paid',
        'invoiceDate': header.get('Date'),
        'soldAt': sold_at(header),
        'shortcutDimension1Code': header.get('StoreNo'),
        'customerNumber': header.get('CustomerNo') or '',
        'customerName': customer_name,
        'paymentMethod': 'credit' if on_account else 'cash',
        'totalAmountIncludingTax': total,
        'totalTaxAmount': total - net,
        'receiptNo': receipt_number(header.get('ReceiptNo'), header.get('PosTerminalNo')),
        'salesInvoiceLines': doc_lines,
    }


def _describe(client, docs):
    """Item descriptions from the catalogue for the lines (the transaction lines carry only the item no.)."""
    numbers = sorted({line['lineObjectNumber'] for d in docs for line in d['salesInvoiceLines']
                      if line['lineObjectNumber']})
    names = {}
    for start in range(0, len(numbers), 40):
        where = ' or '.join(f"No eq '{n.replace(chr(39), chr(39) * 2)}'" for n in numbers[start:start + 40])
        for row in client.catalogue_items(where):
            names[row.get('No')] = row.get('Description') or ''
    for doc in docs:
        for line in doc['salesInvoiceLines']:
            line['description'] = names.get(line['lineObjectNumber']) or line['description']


def till_sales(client, day, only_new=True, limit=None):
    """The finished sales the tills recorded on `day`, shaped like salesInvoices documents.
    With `only_new`, lines are read only for sales not imported yet (the usual case: a handful)."""
    headers = [h for h in client.analytics('lscTransactionHeaders', {
        '$filter': f"Date eq {day.isoformat()} and TransactionType eq 'Sales'",
        '$select': HEADER_FIELDS}) if is_sale(h)]
    if only_new:
        new = {d['id'] for d in not_yet_imported([{'id': f'POS:{invoice_number(h)}'} for h in headers])}
        headers = [h for h in headers if f'POS:{invoice_number(h)}' in new]
    if not headers:
        return []
    if limit:   # the latest sales first, by time of sale across all tills; the rest on the next sync
        headers = sorted(headers, key=sold_at, reverse=True)[:limit]
    return sale_documents(client, headers, day)


def sale_documents(client, headers, day):
    """These till sales of `day`, with their lines, shaped like salesInvoices documents."""
    lines = _sale_lines(client, headers, day)
    names = client.customer_names(h.get('CustomerNo') for h in headers)
    docs = [_document(h, lines[(h['PosTerminalNo'], int(h['TransactionNo']))], names.get(h.get('CustomerNo'), ''))
            for h in headers]
    _describe(client, docs)
    return docs


def sync_tills(client, matcher=None, limit=None):
    """Import today's till sales that are not in the IMS yet, the latest first: at most `limit`
    (default LS_CENTRAL_IMPORT_BATCH; 0 for all of them). Returns how many were added."""
    if not settings.LS_CENTRAL_IMPORT_POS:
        return 0
    limit = settings.LS_CENTRAL_IMPORT_BATCH if limit is None else limit
    docs = till_sales(client, timezone.localdate(), limit=limit or None)
    return save_invoices(docs, matcher, limit=limit) if docs else 0


LIVE_DAYS = 1   # the watch imports sales from today and yesterday (a till that sent them late)


def import_sales(client, headers, matcher=None):
    """Import the finished sales among these transaction headers that are not in the IMS yet: all
    of them, from today or yesterday (older ones come with their posted statement). Returns how many."""
    if not settings.LS_CENTRAL_IMPORT_POS:
        return 0
    first = timezone.localdate() - timedelta(days=LIVE_DAYS)
    sales = [h for h in headers if is_sale(h) and str(h.get('Date') or '') >= first.isoformat()]
    if not sales:
        return 0
    new = {d['id'] for d in not_yet_imported([{'id': f'POS:{invoice_number(h)}'} for h in sales])}
    by_day = defaultdict(list)
    for h in sales:
        if f'POS:{invoice_number(h)}' in new:
            by_day[h['Date']].append(h)
    docs = []
    for day, found in by_day.items():
        docs += sale_documents(client, found, date.fromisoformat(day))
    return save_invoices(docs, matcher, limit=0) if docs else 0


def fill_receipt_numbers(client, days=MAX_DAYS):
    """Give till invoices imported from the ledgers (past `days` days) their receipt numbers.
    Returns how many were filled. One query per terminal that has invoices missing one."""
    from inventory.models import Invoice
    since = timezone.localdate() - timedelta(days=days)
    missing = defaultdict(dict)
    for pk, number in LsCentralInvoice.objects.filter(
            ls_id__startswith='POS:', receipt_no='', invoice_date__gte=since).values_list('pk', 'ls_number'):
        store, terminal, transaction = (number.split('-') + ['', '', ''])[:3]
        if store_of(number) and transaction.isdecimal():
            missing[terminal][int(transaction)] = pk
    if not missing:
        return 0

    def fetch(terminal):
        numbers = missing[terminal]
        quoted = terminal.replace("'", "''")
        return client.analytics('lscTransactionHeaders', {
            '$filter': (f"PosTerminalNo eq '{quoted}' and TransactionNo ge {min(numbers)} "
                        f'and TransactionNo le {max(numbers)}'),
            '$select': 'PosTerminalNo,TransactionNo,ReceiptNo,Date,Time'})

    filled = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for terminal, rows in zip(missing, pool.map(fetch, list(missing))):
            for row in rows:
                pk = missing[terminal].get(int(row.get('TransactionNo') or 0))
                if pk and row.get('ReceiptNo'):
                    filled += with_retry(LsCentralInvoice.objects.filter(pk=pk, receipt_no='').update,
                                         receipt_no=receipt_number(row['ReceiptNo'], terminal)[:30])
                    sold = sale_time(sold_at(row))
                    if sold:    # the ledgers give only the date: show the time it was rung up
                        with_retry(Invoice.objects.filter(ls_central__pk=pk).update, created_at=sold)
    return filled


def fix_sale_times(client, days=MAX_DAYS):
    """Give till invoices of the past `days` days the time they were rung up (invoices imported
    before the time of sale was kept show their import time). Returns how many changed."""
    from inventory.models import Invoice
    changed = 0
    for back in range(days + 1):
        day = timezone.localdate() - timedelta(days=back)
        times = {}
        for h in client.analytics('lscTransactionHeaders', {
                '$filter': f"Date eq {day.isoformat()} and TransactionType eq 'Sales'",
                '$select': 'StoreNo,PosTerminalNo,TransactionNo,Date,Time'}):
            sold = sale_time(sold_at(h))
            if sold:
                times[invoice_number(h)] = sold
        for pk, number, created in Invoice.objects.filter(
                ls_central__ls_id__startswith='POS:', invoice_number__in=list(times)).values_list(
                'pk', 'invoice_number', 'created_at'):
            if created != times[number]:
                changed += with_retry(Invoice.objects.filter(pk=pk).update, created_at=times[number])
    return changed
