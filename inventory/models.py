from django.db import models
from decimal import Decimal
from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator
from django.utils import timezone
from django.db.models.functions import Lower
from django.db.models.signals import post_save
from django.dispatch import receiver


# The sites of the business. Invoices belong to one, staff are given access by site.
SITES = ('HDQ', 'SAV', 'TAU', 'VAI')


class UserProfile(models.Model):
    ROLE_CHOICES = [
        ('admin', 'Admin'),
        ('manager', 'Manager'),
        ('finance', 'Finance'),
        ('warehouse', 'Warehouse Lead'),
        ('wms_operator', 'WMS Operator'),
        ('wms_dispatcher', 'WMS Dispatcher'),
        ('cashier', 'Sales / Cashier'),
        ('custom_broker', 'Customs Broker'),
    ]
    # Which side of the business each role works on — used to group staff
    # and audit entries in the admin.
    DEPARTMENT_CHOICES = [
        ('management', 'Management'),
        ('finance', 'Finance'),
        ('warehouse', 'Warehouse & WMS'),
        ('containers', 'Containers (CMS)'),
        ('sales', 'Sales'),
    ]
    ROLE_DEPARTMENTS = {
        'admin': 'management',
        'manager': 'management',
        'finance': 'finance',
        'warehouse': 'warehouse',
        'wms_operator': 'warehouse',
        'wms_dispatcher': 'warehouse',
        'custom_broker': 'containers',
        'cashier': 'sales',
    }

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='cashier')
    # Comma-separated, e.g. 'HDQ,SAV'. Empty means no invoices (see site_access.py).
    sites = models.CharField(max_length=100, blank=True, default='', db_default='',
                             help_text='Set on the Users page. The Admin role sees every site.')

    @property
    def site_list(self):
        chosen = self.sites.split(',')
        return [site for site in SITES if site in chosen]

    def set_sites(self, chosen):
        self.sites = ','.join(site for site in SITES if site in chosen)

    def __str__(self):
        return f"{self.user.username} ({self.get_role_display()})"

    @property
    def department(self):
        # Superusers can do everything, whatever role their profile was left on.
        if self.user.is_superuser:
            return 'management'
        return self.ROLE_DEPARTMENTS.get(self.role, 'management')

    def get_department_display(self):
        return dict(self.DEPARTMENT_CHOICES)[self.department]

    @classmethod
    def roles_in_department(cls, department):
        return [role for role, dept in cls.ROLE_DEPARTMENTS.items() if dept == department]


@receiver(post_save, sender=User)
def create_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.get_or_create(user=instance)


class Supplier(models.Model):
    name = models.CharField(max_length=200)
    contact_name = models.CharField(max_length=200, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class Category(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)

    class Meta:
        verbose_name_plural = 'Categories'

    def __str__(self):
        return self.name


class Product(models.Model):
    sku = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=200)
    category = models.ForeignKey(Category, on_delete=models.SET_NULL, null=True, related_name='products')
    supplier = models.ForeignKey(Supplier, on_delete=models.SET_NULL, null=True, related_name='products')
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    cost_price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    reorder_level = models.PositiveIntegerField(default=10, help_text='Alert when stock falls below this')
    unit = models.CharField(max_length=50, default='each', help_text='e.g. each, kg, litre, carton')
    barcode = models.CharField(max_length=200, blank=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.sku} — {self.name}"

    @property
    def current_stock(self):
        result = self.stock_movements.aggregate(total=models.Sum('quantity'))
        return result['total'] or 0

    @property
    def is_low_stock(self):
        return self.current_stock <= self.reorder_level

    @property
    def stock_value(self):
        return self.current_stock * self.cost_price


class PurchaseOrder(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('received', 'Received'),
        ('partial', 'Partially Received'),
        ('cancelled', 'Cancelled'),
    ]
    po_number = models.CharField(max_length=100, unique=True)
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name='purchase_orders')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expected_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    def __str__(self):
        return self.po_number


class PurchaseOrderItem(models.Model):
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity_ordered = models.PositiveIntegerField()
    quantity_received = models.PositiveIntegerField(default=0)
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.purchase_order.po_number} — {self.product.name}"


class GoodsReceivedNote(models.Model):
    grn_number = models.CharField(max_length=100, unique=True)
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.SET_NULL, null=True, blank=True, related_name='grns')
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name='grns')
    received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    received_at = models.DateTimeField(default=timezone.now)
    has_discrepancy = models.BooleanField(default=False)
    notes = models.TextField(blank=True)

    def __str__(self):
        return self.grn_number


class GRNItem(models.Model):
    grn = models.ForeignKey(GoodsReceivedNote, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity_received = models.PositiveIntegerField()
    batch_number = models.CharField(max_length=100, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    def __str__(self):
        return f"{self.grn.grn_number} — {self.product.name}"


class StockMovement(models.Model):
    MOVEMENT_TYPES = [
        ('in', 'Stock In'),
        ('out', 'Stock Out'),
        ('adjustment', 'Adjustment'),
        ('return', 'Return'),
    ]
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='stock_movements')
    movement_type = models.CharField(max_length=20, choices=MOVEMENT_TYPES)
    quantity = models.IntegerField(help_text='Positive for in, negative for out')
    reference = models.CharField(max_length=200, blank=True, help_text='GRN or Sale number')
    batch_number = models.CharField(max_length=100, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    performed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    timestamp = models.DateTimeField(default=timezone.now)
    notes = models.TextField(blank=True)

    def __str__(self):
        return f"{self.product.sku} {self.movement_type} {self.quantity} @ {self.timestamp:%d/%m/%Y}"


class Sale(models.Model):
    sale_number = models.CharField(max_length=100, unique=True)
    cashier = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='sales')
    created_at = models.DateTimeField(default=timezone.now)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    customer_name = models.CharField(max_length=200, blank=True)
    account_number = models.CharField(max_length=100, blank=True, help_text='BC account for credit customers')
    payment_method = models.CharField(max_length=50, default='cash',
        choices=[('cash','Cash'),('credit','Credit Account'),('eftpos','EFTPOS')])
    notes = models.TextField(blank=True)

    def __str__(self):
        return self.sale_number

    def calculate_total(self):
        total = sum(item.line_total for item in self.items.all())
        self.total_amount = total
        self.save(update_fields=['total_amount'])
        return total


class SaleItem(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)

    @property
    def line_total(self):
        return self.quantity * self.unit_price

    def __str__(self):
        return f"{self.sale.sale_number} — {self.product.name} x{self.quantity}"


class StockAlert(models.Model):
    ALERT_TYPES = [
        ('low_stock', 'Low Stock'),
        ('expiry', 'Expiry Warning'),
        ('discrepancy', 'GRN Discrepancy'),
    ]
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='alerts')
    alert_type = models.CharField(max_length=20, choices=ALERT_TYPES)
    message = models.TextField()
    is_resolved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)

    def __str__(self):
        return f"{self.get_alert_type_display()} — {self.product.name}"


class Quote(models.Model):
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('sent', 'Sent'),
        ('converted', 'Converted to Invoice'),
        ('expired', 'Expired'),
    ]
    quote_number = models.CharField(max_length=100, unique=True)
    cashier = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='quotes')
    customer_name = models.CharField(max_length=200, blank=True)
    account_number = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    created_at = models.DateTimeField(default=timezone.now)
    valid_until = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    converted_to = models.OneToOneField('Invoice', on_delete=models.SET_NULL, null=True, blank=True, related_name='from_quote')

    def __str__(self):
        return self.quote_number

    def calculate_total(self):
        total = sum(item.line_total for item in self.items.all())
        self.total_amount = total
        self.save(update_fields=['total_amount'])
        return total


class QuoteItem(models.Model):
    quote = models.ForeignKey(Quote, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)

    @property
    def line_total(self):
        discounted = self.unit_price * (1 - self.discount_percent / 100)
        return self.quantity * discounted

    def __str__(self):
        return f"{self.quote.quote_number} — {self.product.name}"


class Invoice(models.Model):
    STATUS_CHOICES = [
        ('unpaid', 'Unpaid'),
        ('paid', 'Paid'),
        ('overdue', 'Overdue'),
        ('void', 'Void'),
    ]
    DISPATCH_STATUS_CHOICES = [
        ('pending', 'Pending Dispatch'),
        ('dispatched', 'Dispatched'),
    ]
    invoice_number = models.CharField(max_length=100, unique=True)
    # Who can see the invoice depends on this; with no site, only admins can.
    site = models.CharField(max_length=20, blank=True, default='', db_default='')
    cashier = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='invoices')
    customer_name = models.CharField(max_length=200, blank=True)
    account_number = models.CharField(max_length=100, blank=True)
    payment_method = models.CharField(max_length=50, default='cash',
        choices=[('cash','Cash'),('credit','Credit Account'),('eftpos','EFTPOS'),('cheque','Cheque')])
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='unpaid')
    dispatch_status = models.CharField(max_length=20, choices=DISPATCH_STATUS_CHOICES, default='pending')
    dispatched_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='dispatched_invoices')
    dispatched_at = models.DateTimeField(null=True, blank=True)
    truck_plate = models.CharField(max_length=50, blank=True, help_text='Delivery truck plate number')
    created_at = models.DateTimeField(default=timezone.now)
    due_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Uploaded invoice fields
    invoice_file = models.FileField(upload_to='invoices/', blank=True, null=True)
    salesperson = models.CharField(max_length=100, blank=True)
    payment_terms = models.CharField(max_length=100, blank=True, help_text='e.g. Net 7 days')
    sales_territory = models.CharField(max_length=50, blank=True)

    def __str__(self):
        return self.invoice_number

    @property
    def is_ls_draft(self):
        """Imported from LS Central while still a draft there (not posted yet, may still change)."""
        from django.core.exceptions import ObjectDoesNotExist
        try:
            return self.ls_central.ls_status.lower() == 'draft'
        except ObjectDoesNotExist:
            return False

    def calculate_total(self):
        subtotal = sum(item.line_total for item in self.items.all())
        self.tax_amount = round(subtotal * Decimal('0.15'), 2)
        self.total_amount = subtotal + self.tax_amount
        self.save(update_fields=['total_amount', 'tax_amount'])
        return self.total_amount


class InvoiceItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)

    @property
    def line_total(self):
        discounted = self.unit_price * (1 - self.discount_percent / 100)
        return self.quantity * discounted

    def __str__(self):
        return f"{self.invoice.invoice_number} — {self.product.name}"


class DispatchReturn(models.Model):
    """Goods of a dispatched invoice that came back. The invoice line keeps the quantity that was
    dispatched, and its amounts don't change: credits are handled in LS Central."""
    REASON_CHOICES = [
        ('not_wanted', 'Not wanted'),
        ('wrong_item', 'Wrong item'),
        ('damaged', 'Damaged'),
        ('other', 'Other'),
    ]
    item = models.ForeignKey(InvoiceItem, on_delete=models.CASCADE, related_name='returns')
    quantity = models.PositiveIntegerField()
    reason = models.CharField(max_length=20, choices=REASON_CHOICES)
    note = models.CharField(max_length=255, blank=True)
    restocked = models.BooleanField(default=True, help_text='Whether the goods went back into stock')
    returned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='dispatch_returns')
    returned_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['returned_at', 'pk']

    def __str__(self):
        return f"{self.item} × {self.quantity} returned"


# ── WMS: PALLETS & SHELF LOCATIONS ────────────────────────────────────────────

class ShelfLocation(models.Model):
    code = models.CharField(max_length=20, unique=True)   # e.g. A1, B2, Z3, AA1
    letter = models.CharField(max_length=10)               # the row: A–Z, or a longer name added later (AA)
    story = models.PositiveSmallIntegerField()             # the level within the row: 1, 2, 3…

    class Meta:
        ordering = ['letter', 'story']

    def __str__(self):
        return self.code

    def current_pallets(self):
        return Pallet.objects.filter(
            location_history__shelf=self,
            location_history__is_current=True,
        )


class Pallet(models.Model):
    """A physical pallet. Its contents are PalletItem lines, so one pallet can hold
    several products (a mixed pallet). A pallet received through a GRN takes the GRN
    number as its lot number: the printed GRN is taped to the pallet and doubles as its label."""
    lot_number = models.CharField(max_length=100, unique=True)
    grn = models.ForeignKey(GoodsReceivedNote, on_delete=models.SET_NULL, null=True, blank=True,
                            related_name='pallets')
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='pallets_created')
    notes = models.TextField(blank=True)

    def __str__(self):
        return self.lot_number

    @property
    def current_location(self):
        assignment = self.location_history.filter(is_current=True).first()
        return assignment.shelf if assignment else None

    @property
    def lines(self):
        """The pallet's contents; uses prefetched items when present."""
        return list(self.items.all())

    @property
    def contents_label(self):
        """Short text for tight spaces: the product name, or 'Mixed · N products'."""
        lines = self.lines
        if not lines:
            return '—'
        if len(lines) == 1:
            return lines[0].product.name
        return f'Mixed · {len(lines)} products'

    @property
    def is_mixed(self):
        return len({i.product_id for i in self.lines}) > 1

    @property
    def total_quantity(self):
        return sum(i.quantity for i in self.lines)

    @property
    def earliest_expiry(self):
        dates = [i.expiry_date for i in self.lines if i.expiry_date]
        return min(dates) if dates else None


class PalletItem(models.Model):
    """One product line on a pallet."""
    pallet = models.ForeignKey(Pallet, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='pallet_items')
    quantity = models.PositiveIntegerField()
    expiry_date = models.DateField(null=True, blank=True)
    grn_item = models.ForeignKey(GRNItem, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='pallet_items')
    container_item = models.ForeignKey('ContainerItem', on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='pallet_items')

    class Meta:
        ordering = ['pk']

    def __str__(self):
        return f"{self.pallet.lot_number} — {self.product.name} x{self.quantity}"


class PalletLocation(models.Model):
    pallet = models.ForeignKey(Pallet, on_delete=models.CASCADE, related_name='location_history')
    shelf = models.ForeignKey(ShelfLocation, on_delete=models.CASCADE, related_name='pallet_assignments')
    assigned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='shelf_assignments')
    assigned_at = models.DateTimeField(auto_now_add=True)
    is_current = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    def __str__(self):
        return f"{self.pallet.lot_number} @ {self.shelf.code}"


class DispatchComment(models.Model):
    invoice = models.ForeignKey('Invoice', on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment on {self.invoice.invoice_number} by {self.author}"


# ── CONTAINERS: WHARF → HQ → OPEN → PALLETIZE → CLOSE ─────────────────────────

class ContainerType(models.Model):
    """A type of container — the shipping line plus the size, e.g. 'Matson 40 FT'.
    Maintained in the admin panel and offered as a dropdown when lodging a container."""

    name = models.CharField(max_length=120, unique=True,
                            help_text='Name and size, e.g. Matson 40 FT')
    is_active = models.BooleanField(default=True,
                                    help_text='Untick to hide this type from the dropdown')

    class Meta:
        ordering = ['name']
        verbose_name = 'Container type'
        verbose_name_plural = 'Container types'

    def __str__(self):
        return self.name


class Container(models.Model):
    """A shipping container lodged by the customs broker at the wharf and then
    tracked through check-in at HQ, opening, palletizing and closing."""

    STATUS_AT_WHARF = 'at_wharf'
    STATUS_CHECKED_IN = 'checked_in'
    STATUS_OPENED = 'opened'
    STATUS_PALLETIZED = 'palletized'
    STATUS_CLOSED = 'closed'

    STATUS_CHOICES = [
        (STATUS_AT_WHARF, 'At Wharf'),
        (STATUS_CHECKED_IN, 'Checked In at HQ'),
        (STATUS_OPENED, 'Opened'),
        (STATUS_PALLETIZED, 'Palletized'),
        (STATUS_CLOSED, 'Closed'),
    ]

    # Ordered flow — used to compare progress.
    STATUS_ORDER = [STATUS_AT_WHARF, STATUS_CHECKED_IN, STATUS_OPENED,
                    STATUS_PALLETIZED, STATUS_CLOSED]

    container_number = models.CharField(max_length=100, unique=True,
                                        help_text='e.g. MSKU1234567')
    supplier = models.ForeignKey(Supplier, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='containers')
    container_type = models.ForeignKey(ContainerType, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='containers', verbose_name='Type of container')
    vessel = models.CharField(max_length=200, blank=True, help_text='Vessel / voyage name')
    arrival_date = models.DateField(null=True, blank=True, help_text='Date the container landed at the wharf')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_AT_WHARF)
    notes = models.TextField(blank=True)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                   related_name='containers_lodged')
    created_at = models.DateTimeField(auto_now_add=True)

    checked_in_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='containers_checked_in')
    checked_in_at = models.DateTimeField(null=True, blank=True)

    opened_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='containers_opened')
    opened_at = models.DateTimeField(null=True, blank=True)

    palletized_at = models.DateTimeField(null=True, blank=True)

    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='containers_closed')
    closed_at = models.DateTimeField(null=True, blank=True)

    # GRN generated when the container is opened — this is what puts stock on hand.
    grn = models.OneToOneField(GoodsReceivedNote, on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='container')
    # The tracked B/L this container came in on, if the broker followed it on the Atlas.
    tracking = models.ForeignKey('ShipmentTracking', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='containers', verbose_name='Tracked B/L')
    # The CMS box at the HQ yard this manifest was added for; closing marks it Empty.
    cms_container = models.OneToOneField('CmsContainer', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='warehouse_container', verbose_name='CMS container')

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.container_number

    def status_rank(self):
        try:
            return self.STATUS_ORDER.index(self.status)
        except ValueError:
            return 0

    def has_reached(self, status):
        return self.status_rank() >= self.STATUS_ORDER.index(status)

    @property
    def is_editable(self):
        """The broker may only amend the manifest before the container is opened."""
        return self.status in (self.STATUS_AT_WHARF, self.STATUS_CHECKED_IN)

    @property
    def total_quantity(self):
        return self.items.aggregate(t=models.Sum('quantity'))['t'] or 0

    @property
    def palletized_quantity(self):
        return PalletItem.objects.filter(container_item__container=self).aggregate(
            t=models.Sum('quantity'))['t'] or 0

    @property
    def remaining_quantity(self):
        return max(self.total_quantity - self.palletized_quantity, 0)

    @property
    def is_fully_palletized(self):
        return self.items.exists() and self.remaining_quantity == 0

    def refresh_palletized_status(self):
        """Move to (or back from) the 'palletized' status as pallets are built."""
        if self.status == self.STATUS_OPENED and self.is_fully_palletized:
            self.status = self.STATUS_PALLETIZED
            self.palletized_at = timezone.now()
            self.save(update_fields=['status', 'palletized_at'])
        elif self.status == self.STATUS_PALLETIZED and not self.is_fully_palletized:
            self.status = self.STATUS_OPENED
            self.palletized_at = None
            self.save(update_fields=['status', 'palletized_at'])


class ContainerItem(models.Model):
    """A line on the container manifest, entered by the customs broker."""
    container = models.ForeignKey(Container, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='container_items')
    quantity = models.PositiveIntegerField()
    expiry_date = models.DateField(null=True, blank=True)
    notes = models.CharField(max_length=200, blank=True)
    # Set when the container is opened and the GRN is generated.
    grn_item = models.ForeignKey(GRNItem, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='container_items')

    class Meta:
        ordering = ['pk']

    def __str__(self):
        return f"{self.container.container_number} — {self.product.name} x{self.quantity}"

    @property
    def palletized_quantity(self):
        return self.pallet_items.aggregate(t=models.Sum('quantity'))['t'] or 0

    @property
    def remaining_quantity(self):
        return max(self.quantity - self.palletized_quantity, 0)

    @property
    def is_fully_palletized(self):
        return self.remaining_quantity == 0


class ContainerComment(models.Model):
    """Notes against a container — used for damage/breakage reports raised
    after unloading and before the container is closed."""
    container = models.ForeignKey(Container, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    body = models.TextField()
    is_damage = models.BooleanField(default=False, help_text='Flag as a damaged / broken goods report')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment on {self.container.container_number} by {self.author}"


# ── SHIPMENT TRACKING: B/L → TERMINAL49 → AH LIKI ATLAS ───────────────────────

class ShipmentTracking(models.Model):
    """A bill of lading (or booking / container number) the customs broker is
    following on the water before it lands at Apia. Registered with Terminal49;
    voyage details come back from Terminal49 where the plan allows, otherwise the
    broker fills them in and the Atlas estimates the ship's position from ETD/ETA."""

    TYPE_CHOICES = [
        ('bill_of_lading', 'Bill of Lading'),
        ('booking_number', 'Booking Number'),
        ('container', 'Container Number'),
    ]

    # Terminal49 tracking request statuses, plus 'not_sent' when the API was unreachable.
    T49_STATUS_CHOICES = [
        ('not_sent', 'Not sent'),
        ('pending', 'Pending'),
        ('awaiting_manifest', 'Awaiting manifest'),
        ('created', 'Tracking'),
        ('failed', 'Failed'),
        ('tracking_stopped', 'Tracking stopped'),
    ]

    POSITION_LIVE = 'terminal49'
    POSITION_ESTIMATED = 'estimated'

    request_number = models.CharField(max_length=100, verbose_name='Bill of lading #',
                                      help_text='B/L, booking or container number')
    request_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='bill_of_lading')
    scac = models.CharField(max_length=10, blank=True, verbose_name='Shipping line (SCAC)',
                            help_text='Leave blank to let Terminal49 detect the shipping line')

    supplier = models.ForeignKey(Supplier, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='shipments_tracked')
    show_in_my_containers = models.BooleanField(default=True)

    # Terminal49 bookkeeping
    t49_request_id = models.CharField(max_length=64, blank=True)
    t49_shipment_id = models.CharField(max_length=64, blank=True)
    t49_status = models.CharField(max_length=20, choices=T49_STATUS_CHOICES, default='not_sent')
    t49_failed_reason = models.CharField(max_length=255, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_sync_message = models.CharField(max_length=255, blank=True)

    # Voyage — filled from Terminal49 or entered by the broker
    shipping_line = models.CharField(max_length=120, blank=True)
    vessel_name = models.CharField(max_length=200, blank=True)
    voyage_number = models.CharField(max_length=50, blank=True)
    origin_port = models.CharField(max_length=120, blank=True, verbose_name='Port of loading',
                                   help_text='e.g. Auckland, Shanghai, NZAKL')
    destination_port = models.CharField(max_length=120, blank=True, default='Apia, Samoa')
    departed_at = models.DateTimeField(null=True, blank=True, verbose_name='Departed (ETD/ATD)')
    eta_at = models.DateTimeField(null=True, blank=True, verbose_name='ETA Apia')
    arrived_at = models.DateTimeField(null=True, blank=True, verbose_name='Arrived (ATA)')
    container_numbers = models.TextField(blank=True,
                                         help_text='Container numbers on this B/L, one per line or comma separated')

    # Ship position for the Atlas
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    heading = models.FloatField(null=True, blank=True)
    speed_knots = models.FloatField(null=True, blank=True)
    position_at = models.DateTimeField(null=True, blank=True)
    # Raw Terminal49 route GeoJSON (paid plans only) — drawn on the Atlas when present.
    route_geojson = models.TextField(blank=True)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                   related_name='shipments_tracked')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['eta_at', '-created_at']
        verbose_name = 'Tracked shipment'
        verbose_name_plural = 'Tracked shipments'

    def __str__(self):
        return self.request_number

    @property
    def container_number_list(self):
        import re
        return [n for n in re.split(r'[\s,;]+', self.container_numbers.upper()) if n]

    @property
    def is_demo(self):
        from .terminal49 import DEMO_PREFIX
        return self.request_number.upper().startswith(DEMO_PREFIX)

    @property
    def has_arrived(self):
        if self.arrived_at:
            return True
        return bool(self.eta_at and self.eta_at <= timezone.now() and self.lodged_count)

    @property
    def lodged_count(self):
        return self.containers.count()

    @property
    def days_to_eta(self):
        if not self.eta_at:
            return None
        return (self.eta_at.date() - timezone.localdate()).days


# ── CMS: CONTAINER MANAGEMENT SYSTEM (Customs Broker) ─────────────────────────
#
# Where every box is sitting around Upolu, who owns it, and when it has to go
# back to the wharf. Separate from the warehouse manifest flow above.

class Yard(models.Model):
    """A container yard on Upolu. The coordinates place its pin on the Ah Liki Atlas."""
    WHARF = 'WHARF'
    WHARF_NOTE = 'NOT YET RELEASED'
    HQ = 'HQ-ALW-VAI'   # the warehouse yard — its boxes are unloaded through Warehouse → Containers

    code = models.CharField(max_length=40, unique=True, help_text='e.g. HQ-ALW-VAI')
    description = models.CharField(max_length=200, blank=True)
    latitude = models.FloatField(help_text='Pin position on the Atlas — drag the pin to adjust')
    longitude = models.FloatField()
    is_active = models.BooleanField(default=True, help_text='Untick to hide this yard from dropdowns')
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['sort_order', 'code']

    def __str__(self):
        return self.code


class ShippingLine(models.Model):
    """Who owns the box, and how many days after arrival it must be back at the wharf."""
    AH_LIKI = 'ALW'   # Ah Liki's own boxes (freezers, storage) — never unloaded by the warehouse

    name = models.CharField(max_length=80, unique=True, verbose_name='Shipping name')
    return_days = models.PositiveIntegerField(null=True, blank=True,
                                              help_text='Days after arrival the container must be returned. '
                                                        'Leave blank if it never has to go back.')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Shipping line'

    def __str__(self):
        return self.name


class PickListEntry(models.Model):
    """A name offered in a CMS dropdown, kept in the admin (typed in or imported from CSV).
    Containers store the name itself, so changing the list never changes a container."""
    name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True, help_text='Untick to hide it from the dropdown')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True
        ordering = ['name']
        constraints = [models.UniqueConstraint(Lower('name'), name='%(class)s_unique_name',
                                               violation_error_message='That name is already on the list.')]

    def __str__(self):
        return self.name

    def clean(self):
        self.name = ' '.join(self.name.split())


class VesselVoyage(PickListEntry):
    class Meta(PickListEntry.Meta):
        verbose_name = 'Vessel voyage'


class Driver(PickListEntry):
    class Meta(PickListEntry.Meta):
        verbose_name = 'Driver'


class CmsContainer(models.Model):
    STATUS_FULL = 'full'
    STATUS_STORAGE = 'storage'
    STATUS_EMPTY = 'empty'
    STATUS_CHOICES = [
        (STATUS_FULL, 'Full'),
        (STATUS_STORAGE, 'Storage'),
        (STATUS_EMPTY, 'Empty'),
    ]

    code = models.CharField(max_length=20, db_index=True, verbose_name='Container code')
    description = models.CharField(max_length=255, blank=True)
    yard = models.ForeignKey(Yard, on_delete=models.PROTECT, related_name='containers')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_FULL)
    owner = models.ForeignKey(ShippingLine, on_delete=models.PROTECT, related_name='containers',
                              verbose_name='Owned')
    vessel_voyage = models.CharField(max_length=120, blank=True, verbose_name='Vessel voyage')
    arrival_date = models.DateField(null=True, blank=True, verbose_name='A/Date')
    driver = models.CharField(max_length=120, blank=True, help_text='Driver who delivered the container to the yard')
    note = models.TextField(blank=True)
    returned = models.BooleanField(default=False)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='cms_containers')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['returned', 'arrival_date', 'code']
        verbose_name = 'CMS container'
        constraints = [
            # The same box can come back on a later voyage once the last visit was returned.
            models.UniqueConstraint(fields=['code'], condition=models.Q(returned=False),
                                    name='cms_unique_active_container_code'),
        ]

    def __str__(self):
        return self.code

    def save(self, *args, **kwargs):
        self.apply_wharf_note()
        super().save(*args, **kwargs)

    def apply_wharf_note(self):
        """A container sitting at the wharf has not been released by customs yet."""
        if self.yard_id and self.yard.code == Yard.WHARF and Yard.WHARF_NOTE not in self.note.upper():
            self.note = '\n'.join(filter(None, [Yard.WHARF_NOTE, self.note]))

    @property
    def return_due(self):
        if self.arrival_date and self.owner_id and self.owner.return_days is not None:
            from datetime import timedelta
            return self.arrival_date + timedelta(days=self.owner.return_days)
        return None

    @property
    def days_left(self):
        """Days until the return is due (negative once overdue); None if there is no deadline."""
        due = self.return_due
        if due is None or self.returned:
            return None
        return (due - timezone.localdate()).days

    @property
    def is_overdue(self):
        return self.days_left is not None and self.days_left < 0

    @property
    def days_overdue(self):
        left = self.days_left
        return -left if left is not None and left < 0 else 0

    @property
    def days_on_island(self):
        if not self.arrival_date:
            return None
        return (timezone.localdate() - self.arrival_date).days


class PendingContainer(models.Model):
    """A container on its way that has not reached the port. Devan moves it to the container list
    (it becomes a CmsContainer) and removes it from here."""
    code = models.CharField(max_length=20, unique=True, verbose_name='Container code')
    description = models.CharField(max_length=255, blank=True)
    owner = models.ForeignKey(ShippingLine, on_delete=models.PROTECT, null=True, blank=True,
                              related_name='pending_containers', verbose_name='Owned')
    vessel_voyage = models.CharField(max_length=120, blank=True, verbose_name='Vessel voyage')
    eta = models.DateField(null=True, blank=True, verbose_name='ETA')
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='cms_pending_containers')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = [models.F('eta').asc(nulls_last=True), 'code']
        verbose_name = 'Pending container'

    def __str__(self):
        return self.code

    @property
    def days_to_eta(self):
        """Days until it is expected (negative once the ETA has passed); None without an ETA."""
        return (self.eta - timezone.localdate()).days if self.eta else None


class ContainerReturn(models.Model):
    """A container taken back to the wharf. Yard and status are kept as they were
    when it left, so the record stays true if the container is edited later."""
    LOCATION = 'Wharf'

    container = models.ForeignKey(CmsContainer, on_delete=models.CASCADE, related_name='returns')
    description = models.CharField(max_length=255, blank=True)
    yard = models.ForeignKey(Yard, on_delete=models.SET_NULL, null=True, blank=True, related_name='returns')
    status = models.CharField(max_length=10, choices=CmsContainer.STATUS_CHOICES)
    location = models.CharField(max_length=40, default=LOCATION, editable=False)
    returned_date = models.DateField(null=True, blank=True)
    staff_name = models.CharField(max_length=120, blank=True)
    driver = models.CharField(max_length=120, blank=True, help_text='Driver who took the container back to the wharf')
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='cms_returns')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-returned_date', '-created_at']
        verbose_name = 'Returned container'

    def __str__(self):
        return f"{self.container.code} returned {self.returned_date or ''}".strip()


class ContainerTransfer(models.Model):
    """One move of a container from one yard to another. Every transfer is kept,
    so a container moved several times shows its whole trail."""
    container = models.ForeignKey(CmsContainer, on_delete=models.CASCADE, related_name='transfers')
    from_yard = models.ForeignKey(Yard, on_delete=models.SET_NULL, null=True, related_name='transfers_out')
    to_yard = models.ForeignKey(Yard, on_delete=models.SET_NULL, null=True, related_name='transfers_in')
    transferred_date = models.DateField()
    driver = models.CharField(max_length=120, blank=True)
    staff_name = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=255, blank=True)
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='cms_transfers')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-transferred_date', '-created_at']
        verbose_name = 'Container transfer'

    def __str__(self):
        return f"{self.container.code}: {self.from_yard} → {self.to_yard}"


class ScheduledRun(models.Model):
    """One row per scheduled job per day. Every gunicorn worker (and every Azure instance) runs the
    scheduler, so the first to insert today's row does the work and the rest skip it."""
    job = models.CharField(max_length=50)
    run_date = models.DateField()
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    result = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-run_date', 'job']
        constraints = [models.UniqueConstraint(fields=['job', 'run_date'], name='scheduled_run_once_a_day')]

    def __str__(self):
        return f'{self.job} {self.run_date}'


class AuditLog(models.Model):
    """Who did what, and when. Written automatically (see inventory/audit.py)
    for every record created, changed or deleted, and for every sign-in.
    The user's name, role and department are copied in so the entry still
    reads correctly after the account is changed or removed."""
    ACTION_CHOICES = [
        ('create', 'Created'),
        ('update', 'Updated'),
        ('delete', 'Deleted'),
        ('login', 'Logged in'),
        ('logout', 'Logged out'),
        ('login_failed', 'Failed login'),
    ]
    AREA_CHOICES = [
        ('products', 'Products & Suppliers'),
        ('warehouse', 'Warehouse'),
        ('wms', 'WMS'),
        ('containers', 'Containers (CMS)'),
        ('sales', 'Sales & Invoices'),
        ('users', 'Users & Access'),
        ('other', 'Other'),
    ]
    DEPARTMENT_CHOICES = UserProfile.DEPARTMENT_CHOICES + [('system', 'System / Unknown')]

    timestamp = models.DateTimeField(default=timezone.now, db_index=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='audit_logs')
    username = models.CharField(max_length=150, blank=True)
    role = models.CharField(max_length=20, blank=True)
    department = models.CharField(max_length=20, choices=DEPARTMENT_CHOICES, default='system', db_index=True)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, db_index=True)
    area = models.CharField(max_length=20, choices=AREA_CHOICES, default='other', db_index=True)
    object_type = models.CharField('record type', max_length=100, blank=True)
    object_id = models.CharField('record ID', max_length=64, blank=True)
    object_repr = models.CharField('record', max_length=255, blank=True)
    changes = models.JSONField(default=dict, blank=True)
    ip_address = models.CharField('IP address', max_length=64, blank=True)
    path = models.CharField('page', max_length=255, blank=True)

    class Meta:
        ordering = ['-timestamp', '-id']
        verbose_name = 'Audit log entry'
        verbose_name_plural = 'Audit log'

    def __str__(self):
        who = self.username or 'System'
        what = f" {self.object_type} {self.object_repr}".rstrip() if self.object_type else ''
        return f"{who} {self.get_action_display().lower()}{what}"


class AuditLogQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise PermissionError('The CMS audit log is read-only.')

    def delete(self):
        raise PermissionError('The CMS audit log is read-only.')


class CmsAuditLog(models.Model):
    """Who did what in the Container Management System, and when.

    Read-only once written: the model refuses edits and deletes, and database triggers (migration
    0023) block UPDATE and DELETE on the table itself. The user is stored as a plain id + username
    copy — not a foreign key — so deleting a user never touches the log.
    """
    ACTION_CHOICES = [
        ('pending_added', 'Pending container added'),
        ('pending_edited', 'Pending container edited'),
        ('pending_deleted', 'Pending container deleted'),
        ('devanned', 'Devanned'),
        ('container_added', 'Container added'),
        ('container_edited', 'Container edited'),
        ('container_deleted', 'Container deleted'),
        ('transferred', 'Transferred'),
        ('status_changed', 'Status changed'),
        ('returned', 'Returned to wharf'),
        ('return_undone', 'Return undone'),
        ('imported', 'CSV import'),
        ('exported', 'CSV export'),
        ('shipping_added', 'Shipping line added'),
        ('shipping_edited', 'Shipping line edited'),
        ('shipping_deleted', 'Shipping line deleted'),
        ('yard_moved', 'Yard pin moved'),
    ]

    created_at = models.DateTimeField(default=timezone.now, db_index=True, editable=False)
    user_id = models.IntegerField(null=True, blank=True, editable=False)
    username = models.CharField(max_length=150, blank=True, editable=False)
    full_name = models.CharField(max_length=150, blank=True, editable=False)
    action = models.CharField(max_length=30, choices=ACTION_CHOICES, db_index=True, editable=False)
    object_type = models.CharField(max_length=30, blank=True, editable=False)   # container, shipping_line, yard
    object_id = models.IntegerField(null=True, blank=True, editable=False)
    object_label = models.CharField(max_length=120, blank=True, db_index=True, editable=False)  # e.g. container code
    summary = models.CharField(max_length=500, editable=False)
    changes = models.JSONField(default=dict, blank=True, editable=False)   # {field: [before, after]}
    source = models.CharField(max_length=60, blank=True, editable=False)   # page, bulk action, CSV import, warehouse…
    ip_address = models.GenericIPAddressField(null=True, blank=True, editable=False)

    objects = AuditLogQuerySet.as_manager()

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'CMS audit log entry'
        verbose_name_plural = 'CMS audit log'

    def __str__(self):
        return f'{self.created_at:%d %b %Y %I:%M %p} {self.username or "system"}: {self.summary}'

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PermissionError('The CMS audit log is read-only.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError('The CMS audit log is read-only.')


CMS_SENDER = 'cms@ahliki.com'


def split_addresses(text):
    """Email addresses typed one per line, or separated by commas, spaces or semicolons."""
    import re
    return [a for a in re.split(r'[\s,;]+', text or '') if a]


def default_email_actions():
    """Every CMS action except CSV exports, which change nothing."""
    return ','.join(value for value, _ in CmsAuditLog.ACTION_CHOICES if value != 'exported')


class CmsEmailSettings(models.Model):
    """Who is emailed about changes in the CMS, and from which mailbox. One row, edited in the admin.
    Each CmsAuditLog entry with a ticked action is emailed (inventory/cms_notify.py)."""
    enabled = models.BooleanField(default=True, verbose_name='Send notification emails')
    sender = models.EmailField(default=CMS_SENDER, verbose_name='Send from',
                               help_text='Emails come from this mailbox. It must be a mailbox in the Ah Liki Office 365.')
    recipients = models.TextField(blank=True, verbose_name='Send to',
                                  help_text='Who receives the emails: one address per line, or separated by commas. '
                                            'Nothing is sent while this is empty.')
    actions = models.TextField(blank=True, default=default_email_actions, verbose_name='Email about')
    last_sent_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_result = models.CharField(max_length=255, blank=True, editable=False)

    class Meta:
        verbose_name = 'CMS email notifications'
        verbose_name_plural = 'CMS email notifications'

    def __str__(self):
        return 'CMS email notifications'

    @classmethod
    def load(cls):
        """The saved settings; before anyone has saved them, the defaults (no recipients, so nothing is sent)."""
        return cls.objects.filter(pk=1).first() or cls(pk=1)

    def recipient_list(self):
        return split_addresses(self.recipients)

    def action_list(self):
        return [a for a in (self.actions or '').split(',') if a]

    def wants(self, action):
        return self.enabled and action in self.action_list() and bool(self.recipient_list())


class CmsEmail(models.Model):
    """A CMS audit log entry to be emailed. Entries made by one click (e.g. a CSV import) share a batch
    and go out as one email. Kept after sending, so the admin shows what was sent."""
    entry = models.ForeignKey(CmsAuditLog, on_delete=models.CASCADE, related_name='emails', editable=False)
    batch = models.UUIDField(db_index=True, editable=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True, editable=False)
    claimed_at = models.DateTimeField(null=True, blank=True, editable=False)   # a process is sending it now
    next_try_at = models.DateTimeField(null=True, blank=True, editable=False)
    attempts = models.PositiveSmallIntegerField(default=0, editable=False)
    sent_at = models.DateTimeField(null=True, blank=True, db_index=True, editable=False)
    sent_to = models.TextField(blank=True, editable=False)
    error = models.CharField(max_length=500, blank=True, editable=False)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'CMS email'
        verbose_name_plural = 'CMS emails sent'

    def __str__(self):
        return f'{self.entry.object_label}: {self.entry.get_action_display()}'


class EmailSchedule(models.Model):
    """A container report emailed on a timetable, set up on the CMS Reports page or in the admin. The scheduler
    (inventory/scheduler.py) sends each enabled schedule once on each day it is due, at its time."""
    DEFAULT_SENDER = CMS_SENDER
    REPORT_YARD, REPORT_MOVEMENTS = 'yard', 'movements'
    REPORTS = [(REPORT_YARD, 'Yard report: what is in the yards, and what is overdue'),
               (REPORT_MOVEMENTS, 'Movements report: everything done in the period, and by whom')]
    DAILY, WEEKLY, MONTHLY = 'daily', 'weekly', 'monthly'
    FREQUENCIES = [(DAILY, 'Daily'), (WEEKLY, 'Weekly'), (MONTHLY, 'Monthly')]
    WEEKDAYS = [('0', 'Mon'), ('1', 'Tue'), ('2', 'Wed'), ('3', 'Thu'), ('4', 'Fri'), ('5', 'Sat'), ('6', 'Sun')]

    name = models.CharField(max_length=100, default='Container yard report')
    enabled = models.BooleanField(default=True)
    report = models.CharField(max_length=20, choices=REPORTS, default=REPORT_YARD)
    frequency = models.CharField(max_length=10, choices=FREQUENCIES, default=DAILY)
    recipients = models.TextField(help_text='Email addresses to send to: one per line, or separated by commas.')
    sender = models.EmailField(default=DEFAULT_SENDER,
                               help_text='Sent from this mailbox. It must be a mailbox in the Ah Liki Office 365.')
    send_time = models.TimeField(default='07:00', help_text='Apia time.')
    # Weekdays: the days a daily report is sent, or the one day of a weekly report.
    days = models.CharField(max_length=20, default='0,1,2,3,4,5,6', help_text='The days it is sent.')
    month_day = models.PositiveSmallIntegerField(
        default=1, verbose_name='Day of the month', validators=[MinValueValidator(1), MaxValueValidator(31)],
        help_text='Monthly reports are sent on this day and cover the month before. '
                  'In a shorter month, 29 to 31 means its last day.')
    covers_days = models.PositiveSmallIntegerField(
        default=1, help_text='Daily reports: how many days back to cover (1 = the last 24 hours).')
    created_at = models.DateTimeField(auto_now_add=True)
    last_sent_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_result = models.CharField(max_length=255, blank=True, editable=False)

    class Meta:
        ordering = ['send_time', 'name']
        verbose_name = 'scheduled email'
        verbose_name_plural = 'scheduled emails'

    def __str__(self):
        return self.name

    @property
    def job(self):
        """Its name in ScheduledRun, so it is sent once a day."""
        return f'email_schedule:{self.pk}'

    def recipient_list(self):
        return split_addresses(self.recipients)

    def day_list(self):
        return [d for d in (self.days or '').split(',') if d]

    def days_display(self):
        picked = self.day_list()
        if self.frequency == self.MONTHLY:
            return f'Day {self.month_day} of each month'
        if self.frequency == self.WEEKLY:
            return ', '.join(f'Every {label}' for value, label in self.WEEKDAYS if value in picked) or 'Never'
        if len(picked) == 7:
            return 'Every day'
        return ', '.join(label for value, label in self.WEEKDAYS if value in picked) or 'Never'
    days_display.short_description = 'Days'

    def period(self, now=None):
        """(start, end, wording) of what a report sent now covers: a daily one the last day(s) up to now,
        a weekly one the 7 full days before today, a monthly one the calendar month before."""
        from datetime import timedelta
        now = timezone.localtime(now) if now else timezone.localtime()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if self.frequency == self.WEEKLY:
            start = midnight - timedelta(days=7)
            return start, midnight, f'{start:%d %b} to {midnight - timedelta(days=1):%d %b %Y}'
        if self.frequency == self.MONTHLY:
            end = midnight.replace(day=1)
            start = (end - timedelta(days=1)).replace(day=1)
            return start, end, f'{start:%B %Y}'
        days = self.covers_days or 1
        return now - timedelta(days=days), None, 'the last 24 hours' if days == 1 else f'the last {days} days'
