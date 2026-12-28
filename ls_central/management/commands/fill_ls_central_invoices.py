from django.core.management.base import BaseCommand, CommandError

from ls_central.client import LsCentralClient, LsCentralError
from ls_central.models import LsCentralInvoice
from ls_central.sync import ProductMatcher, _header, _line_rows, _refresh_lines, refresh_header, with_retry

ASK_AT_ONCE = 15    # invoice numbers per LS Central request


def fill_lines(record_pk, doc, matcher):
    """Store the lines of an invoice imported before lines were kept. A still-pending invoice gets its
    pick list rebuilt from them, as the sync does; a dispatched one only gets them for its document.
    Returns 1 if lines were stored."""
    record = LsCentralInvoice.objects.select_related('invoice').get(pk=record_pk)
    if record.lines:
        return 0
    if not record.linked_existing and record.invoice.dispatch_status == 'pending':
        _refresh_lines(record_pk, doc, matcher)
        record.refresh_from_db(fields=['lines'])
        return int(bool(record.lines))
    record.lines = _line_rows(doc)
    record.save(update_fields=['lines'])
    return int(bool(record.lines))


class Command(BaseCommand):
    help = ('Fill in the full LS Central header (addresses, references, payment terms, letterhead) and the '
            'lines of invoices imported before they were kept, so their invoice document is complete.')

    def add_arguments(self, parser):
        parser.add_argument('--all', action='store_true',
                            help='Refresh every imported invoice, not only those with no header yet.')

    def handle(self, *args, all=False, **options):
        try:
            client = LsCentralClient.from_settings()
        except LsCentralError as exc:
            raise CommandError(str(exc))
        records = (LsCentralInvoice.objects.all() if all
                   else LsCentralInvoice.objects.filter(header={}) | LsCentralInvoice.objects.filter(lines=[]))
        records = list(records.values_list('pk', 'ls_id', 'ls_number'))
        # Store sales are not in the salesInvoices API: they only get the letterhead.
        pos = [pk for pk, ls_id, _ in records if ls_id.startswith('POS:')]
        back_office = {number: pk for pk, ls_id, number in records if not ls_id.startswith('POS:')}

        filled = missing = 0
        matcher = ProductMatcher(client)
        numbers = sorted(back_office)
        for start in range(0, len(numbers), ASK_AT_ONCE):
            chunk = numbers[start:start + ASK_AT_ONCE]
            where = ' or '.join(f"number eq '{n.replace(chr(39), chr(39) * 2)}'" for n in chunk)
            try:
                docs = client.sales_invoices_where(where)
            except LsCentralError as exc:
                raise CommandError(f'Stopped after {filled} invoices: {exc}')
            found = {str(d.get('number') or ''): d for d in docs}
            for number in chunk:
                if number in found:
                    changed = with_retry(refresh_header, back_office[number], found[number], client)
                    changed |= with_retry(fill_lines, back_office[number], found[number], matcher)
                    filled += bool(changed)
                else:
                    missing += 1
        letterhead = _header({}, client)
        if letterhead:
            for pk in pos:
                record = LsCentralInvoice.objects.get(pk=pk)
                if not record.header:
                    record.header = letterhead
                    with_retry(record.save, update_fields=['header'])
                    filled += 1

        self.stdout.write(self.style.SUCCESS(
            f'{filled} invoice{"s" if filled != 1 else ""} filled in.'
            + (f' {missing} no longer found in LS Central.' if missing else '')))
