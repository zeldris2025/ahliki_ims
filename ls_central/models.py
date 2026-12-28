from django.conf import settings
from django.db import models

class LsCentralInvoice(models.Model):
    """Links an invoice in Warehouse Dispatch to the LS Central invoice it was imported from."""

    invoice = models.OneToOneField('inventory.Invoice', on_delete=models.CASCADE, related_name='ls_central')
    ls_id = models.CharField('LS Central id', max_length=64, unique=True)
    ls_number = models.CharField('LS Central number', max_length=100)
    ls_status = models.CharField(max_length=30, blank=True)
    # Store (POS) sales only: the number printed on the till receipt (e.g. 8830), which is not the
    # invoice number (HDQ-HDQ07-4769). Lets staff find a sale by the receipt the customer holds.
    receipt_no = models.CharField('till receipt no.', max_length=30, blank=True, db_index=True)
    invoice_date = models.DateField(null=True, blank=True)
    # Lines that could not be matched to a product in the catalogue, as LS Central sent them.
    unmatched_lines = models.JSONField(default=list, blank=True)
    # Every line of the LS Central invoice (items, charges, comments), used to draw the invoice document.
    lines = models.JSONField(default=list, blank=True)
    # Every filled-in header field of the LS Central invoice as it was sent (bill-to and ship-to
    # addresses, your reference, payment terms…) plus the company letterhead, used to draw the
    # invoice document. Kept whole, so a field LS Central starts filling in is kept too.
    header = models.JSONField(default=dict, blank=True)
    linked_existing = models.BooleanField(default=False,
                                          help_text='The invoice was already in the system (e.g. uploaded as a PDF) '
                                                    'and was linked instead of imported again.')
    imported_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-imported_at']
        verbose_name = 'LS Central invoice'

    def __str__(self):
        return self.ls_number


class LsCentralSync(models.Model):
    """One run of the invoice import, for the status page."""

    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    ok = models.BooleanField(default=False)
    imported = models.PositiveIntegerField(default=0)
    updated = models.PositiveIntegerField(default=0)
    unmatched_lines = models.PositiveIntegerField(default=0)
    message = models.TextField(blank=True)
    # When a run left older back-office invoices for later: the invoice number the next run starts after.
    resume_after = models.CharField(max_length=20, blank=True)
    triggered_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ['-started_at']
        verbose_name = 'LS Central sync'

    def __str__(self):
        return f'{self.started_at:%Y-%m-%d %I:%M %p} — {"ok" if self.ok else "failed"}'

    @property
    def is_recent(self):
        """Started within the last 15 minutes: an unfinished run this young is still going."""
        from datetime import timedelta
        from django.utils import timezone
        return self.started_at >= timezone.now() - timedelta(minutes=15)


class LsCentralPosDay(models.Model):
    """How far the store (POS) sales of one day have been imported, so finished days are not asked again."""

    day = models.DateField(unique=True)
    posted = models.PositiveIntegerField(default=0, help_text='POS invoices LS Central had for the day')
    imported = models.PositiveIntegerField(default=0, help_text='Of those, how many are in the IMS')
    complete = models.BooleanField(default=False, help_text="All of the day's posted invoices are imported")
    checked_at = models.DateTimeField()

    class Meta:
        ordering = ['-day']
        verbose_name = 'LS Central POS day'

    def __str__(self):
        return f'{self.day}: {self.imported}/{self.posted}'
