import re
from datetime import date
from decimal import Decimal

from django import template

from ..client import is_configured
from ..models import LsCentralInvoice, LsCentralSync
from ..views import is_ls_admin, latest_import
from ..watch import is_live

register = template.Library()


def _address(h, prefix, name=''):
    """The lines of one address block of the invoice header (prefix: sellTo, billTo or shipTo)."""
    town = ' '.join(filter(None, (h.get(f'{prefix}City'), h.get(f'{prefix}State'), h.get(f'{prefix}PostCode'))))
    return [line for line in (name, h.get(f'{prefix}AddressLine1'), h.get(f'{prefix}AddressLine2'), town,
                              COUNTRIES.get(h.get(f'{prefix}Country'), h.get(f'{prefix}Country'))) if line]


COUNTRIES = {'WS': 'Samoa', 'AS': 'American Samoa', 'NZ': 'New Zealand', 'AU': 'Australia', 'FJ': 'Fiji',
             'TO': 'Tonga', 'US': 'United States'}


def _company_address(company):
    town = ' '.join(filter(None, (company.get('city'), company.get('state'), company.get('postalCode'))))
    return [line for line in (company.get('addressLine1'), company.get('addressLine2'), town,
                              COUNTRIES.get(company.get('country'), company.get('country'))) if line]


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


@register.inclusion_tag('ls_central/_invoice_document.html')
def ls_invoice_document(invoice, collapsible=False, open=True):
    """The invoice as LS Central sent it, laid out like LS Central's printed sales invoice, for
    invoices imported from LS Central (nothing otherwise).

    With `collapsible`, it is drawn as a dropdown with a one-line summary (closed unless `open`),
    so long invoices don't push the dispatch checklist down the page.
    """
    record = LsCentralInvoice.objects.filter(invoice=invoice).first()
    if not record:
        return {'record': None}
    lines = record.lines or []
    for line in lines:
        line['unmatched'] = (not record.linked_existing and line.get('line_type') == 'Item'
                             and 'product_id' not in line and not line.get('non_stock') and Decimal(line.get('quantity') or 0) > 0)
    h = record.header or {}
    company = h.get('company') or {}
    bill_to_name = h.get('billToName') or invoice.customer_name or 'Walk-in'
    ship_to_name = h.get('shipToName') or ''
    bill_to = _address(h, 'billTo', bill_to_name) or _address(h, 'sellTo', bill_to_name)
    ship_to = _address(h, 'shipTo', ship_to_name)
    if ship_to_name and h.get('shipToContact'):
        ship_to.insert(1, f'Attn: {h["shipToContact"]}')
    # Only worth showing when it differs from where the bill goes.
    if ship_to == bill_to or ship_to == [ship_to_name]:
        ship_to = []

    total = invoice.total_amount
    tax = invoice.tax_amount
    subtotal = Decimal(str(h['totalAmountExcludingTax'])) if h.get('totalAmountExcludingTax') is not None else total - tax
    discount = Decimal(str(h.get('discountAmount') or 0))
    remaining = Decimal(str(h['remainingAmount'])) if h.get('remainingAmount') is not None else None
    tax_rates = sorted({line['tax_percent'] for line in lines if line.get('tax_percent') not in (None, '')},
                       key=Decimal)
    shipment = min(filter(None, (_date(line.get('shipment_date')) for line in lines)), default=None)

    details = [
        ('Invoice No.', record.ls_number),
        ('Till receipt No.', record.receipt_no),
        ('Document Date', record.invoice_date),
        ('Posting Date', _date(h.get('postingDate')) if h.get('postingDate') != h.get('invoiceDate') else None),
        ('Due Date', invoice.due_date),
        ('Customer No.', h.get('billToCustomerNumber') or invoice.account_number),
        ('Your Reference', h.get('externalDocumentNumber')),
        ('Customer PO No.', h.get('customerPurchaseOrderReference')
         if h.get('customerPurchaseOrderReference') != h.get('externalDocumentNumber') else None),
        ('Order No.', h.get('orderNumber')),
        ('Salesperson', invoice.salesperson),
        ('Payment Terms', h.get('paymentTerms') or invoice.payment_terms),
        ('Shipment Date', shipment),
        ('Phone No.', h.get('phoneNumber') if re.search(r'[1-9]', str(h.get('phoneNumber') or '')) else None),
        ('Site', h.get('shortcutDimension1Code') or invoice.site),
        ('Customer Group', h.get('shortcutDimension2Code')),
        ('Currency', h.get('currencyCode') if h.get('currencyCode') not in (None, '', 'WST') else None),
    ]
    return {
        'record': record, 'invoice': invoice, 'lines': lines,
        'collapsible': collapsible, 'open': open,
        'line_count': sum(1 for line in lines if line.get('line_type') != 'Comment') or len(record.unmatched_lines or []),
        'unmatched': record.unmatched_lines if not lines else [],
        'company': company,
        'company_name': company.get('displayName') or 'Ah Liki Wholesale',
        'company_address': _company_address(company),
        'bill_to': bill_to, 'ship_to': ship_to,
        'details': [(label, value) for label, value in details if value],
        'show_tax_column': bool(tax_rates),
        'subtotal': subtotal, 'discount': discount, 'tax': tax, 'total': total,
        'tax_label': f'VAGST {tax_rates[0].rstrip("0").rstrip(".")}%' if len(tax_rates) == 1 and Decimal(tax_rates[0]) else 'VAGST',
        # LS Central often reports 0 on invoices that are still open, so only a part payment is shown.
        'remaining': remaining if remaining is not None and 0 < remaining < total else None,
        'prices_include_tax': bool(h.get('pricesIncludeTax')),
    }


@register.inclusion_tag('ls_central/_dispatch_bar.html', takes_context=True)
def ls_central_bar(context):
    """Sync button and last-sync line for the Warehouse Dispatch page."""
    request = context.get('request')
    return {
        'configured': is_configured(),
        'last': LsCentralSync.objects.first(),
        'latest': latest_import(),
        'live': is_live(),
        'request': request,
        'csrf_token': context.get('csrf_token'),
        'can_configure': bool(request) and is_ls_admin(request.user),
    }
