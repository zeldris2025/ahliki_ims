from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from django.db.models import Case, Value, When
from django.utils.html import format_html, format_html_join
from .models import (AuditLog, UserProfile, Supplier, Category, Product, PurchaseOrder,
                     PurchaseOrderItem, GoodsReceivedNote, GRNItem,
                     StockMovement, Sale, SaleItem, StockAlert,
                     Container, ContainerItem, ContainerComment, ContainerType, ShipmentTracking)
from .csv_import import CSVImportMixin, to_bool, to_decimal, to_int

admin.site.site_header = "Ah Liki IMS Admin"
admin.site.site_title = "Ah Liki IMS"

# ── Staff, grouped by the side of the business they work on ──────────────────

def department_case(superuser='is_superuser', role='profile__role'):
    """SQL expression giving each staff member's department key, matching
    UserProfile.department. The arguments are the paths to User.is_superuser
    and UserProfile.role from the model being listed."""
    whens = [When(**{superuser: True}, then=Value('management'))]
    whens += [When(**{f'{role}__in': UserProfile.roles_in_department(dept)}, then=Value(dept))
              for dept, _ in UserProfile.DEPARTMENT_CHOICES]
    return Case(*whens, default=Value('management'))


# Departments in the order they are listed, for sorting staff into groups.
DEPARTMENT_ORDER = Case(*[When(dept_key=dept, then=Value(i))
                          for i, (dept, _) in enumerate(UserProfile.DEPARTMENT_CHOICES)])


class DepartmentFilter(admin.SimpleListFilter):
    """Filter staff by department (Warehouse, Containers, Sales…) — the
    queryset must be annotated with `dept_key` (see department_case)."""
    title = 'department'
    parameter_name = 'department'

    def lookups(self, request, model_admin):
        return UserProfile.DEPARTMENT_CHOICES

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(dept_key=self.value())
        return queryset


class UserProfileInline(admin.StackedInline):
    model = UserProfile
    can_delete = False
    verbose_name_plural = 'Role & department'
    fields = ['role', 'department_name', 'sites']
    readonly_fields = ['department_name', 'sites']

    @admin.display(description='Department')
    def department_name(self, obj):
        return obj.get_department_display() if obj.pk else 'Set by role when saved'


admin.site.unregister(User)


@admin.register(User)
class StaffUserAdmin(UserAdmin):
    inlines = [UserProfileInline]
    list_display = ['username', 'full_name', 'department', 'role', 'is_active', 'last_login']
    list_filter = [DepartmentFilter, 'profile__role', 'is_active', 'is_superuser']
    list_select_related = ['profile']

    def get_queryset(self, request):
        # Built here rather than via super(), which orders before dept_order exists.
        qs = self.model._default_manager.annotate(dept_key=department_case()).annotate(dept_order=DEPARTMENT_ORDER)
        return qs.order_by(*self.get_ordering(request))

    def get_ordering(self, request):
        return ['dept_order', 'username']  # annotated in get_queryset, so not allowed in `ordering`

    @admin.display(description='Full name', ordering='first_name')
    def full_name(self, obj):
        return obj.get_full_name() or '—'

    @admin.display(description='Department', ordering='dept_order')
    def department(self, obj):
        return dict(UserProfile.DEPARTMENT_CHOICES)[obj.dept_key]

    @admin.display(description='Role', ordering='profile__role')
    def role(self, obj):
        profile = getattr(obj, 'profile', None)
        return profile.get_role_display() if profile else '—'


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ['user', 'department', 'role', 'sites']
    readonly_fields = ['sites']
    list_filter = [DepartmentFilter, 'role']
    list_select_related = ['user']
    search_fields = ['user__username', 'user__first_name', 'user__last_name']

    def get_queryset(self, request):
        # Built here rather than via super(), which orders before dept_order exists.
        qs = self.model._default_manager.annotate(dept_key=department_case('user__is_superuser', 'role')).annotate(dept_order=DEPARTMENT_ORDER)
        return qs.order_by(*self.get_ordering(request))

    def get_ordering(self, request):
        return ['dept_order', 'user__username']  # annotated in get_queryset, so not allowed in `ordering`

    @admin.display(description='Department', ordering='dept_order')
    def department(self, obj):
        return dict(UserProfile.DEPARTMENT_CHOICES)[obj.dept_key]


# ── Audit log (read-only: nobody can add, edit or delete entries) ─────────────

@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ['timestamp', 'who', 'department', 'action_badge', 'area', 'object_type', 'object_repr', 'ip_address']
    list_filter = ['department', 'action', 'area', 'role', 'timestamp']
    search_fields = ['username', 'object_repr', 'object_type', 'object_id', 'ip_address', 'path']
    date_hierarchy = 'timestamp'
    list_per_page = 100
    fields = ['timestamp', 'who', 'role_name', 'department', 'action', 'area', 'object_type', 'object_id',
              'object_repr', 'changes_table', 'ip_address', 'path']
    readonly_fields = fields

    ACTION_COLOURS = {'create': '#166534', 'update': '#1e40af', 'delete': '#991b1b',
                      'login': '#374151', 'logout': '#374151', 'login_failed': '#b45309'}

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='User', ordering='username')
    def who(self, obj):
        return obj.username or 'System'

    @admin.display(description='Role')
    def role_name(self, obj):
        return dict(UserProfile.ROLE_CHOICES).get(obj.role, obj.role or '—')

    @admin.display(description='Action', ordering='action')
    def action_badge(self, obj):
        return format_html('<strong style="color:{}">{}</strong>',
                           self.ACTION_COLOURS.get(obj.action, '#374151'), obj.get_action_display())

    @admin.display(description='Changes')
    def changes_table(self, obj):
        if not obj.changes:
            return '—'
        rows = format_html_join('', '<tr><th>{}</th><td>{}</td><td>{}</td></tr>',
                                ((field.replace('_', ' '), old or '—', new or '—')
                                 for field, (old, new) in obj.changes.items()))
        return format_html('<table><thead><tr><th>Field</th><th>Before</th><th>After</th></tr></thead>'
                           '<tbody>{}</tbody></table>', rows)

@admin.register(Supplier)
class SupplierAdmin(CSVImportMixin, admin.ModelAdmin):
    list_display = ['name', 'contact_name', 'phone', 'email']
    search_fields = ['name', 'contact_name', 'email']

    csv_columns = [
        ('name', True, 'Supplier name — the unique key. Re-using a name updates that supplier.'),
        ('contact_name', False, 'Person to contact.'),
        ('phone', False, 'Phone number.'),
        ('email', False, 'Email address.'),
        ('address', False, 'Postal address.'),
    ]
    csv_sample_rows = [
        ['Pacific Foods Ltd', 'John Tavita', '+685 22334', 'sales@pacificfoods.ws', 'Vaitele, Apia'],
        ['Samoa Beverages', 'Mele Fa\'aui', '+685 55667', 'orders@samoabev.ws', 'Sogi, Apia'],
    ]

    def import_csv_row(self, row):
        name = row.get('name', '')
        if not name:
            raise ValueError('name is required')
        supplier, created = Supplier.objects.get_or_create(name=name)
        for field in ('contact_name', 'phone', 'email', 'address'):
            if row.get(field):
                setattr(supplier, field, row[field])
        supplier.save()
        return 'created' if created else 'updated'


@admin.register(Category)
class CategoryAdmin(CSVImportMixin, admin.ModelAdmin):
    list_display = ['name']
    search_fields = ['name']

    csv_columns = [
        ('name', True, 'Category name — the unique key. Re-using a name updates that category.'),
        ('description', False, 'Free-text description.'),
    ]
    csv_sample_rows = [
        ['Beverages', 'Soft drinks, juices and water'],
        ['Dry Goods', 'Rice, flour, sugar and other shelf-stable goods'],
    ]

    def import_csv_row(self, row):
        name = row.get('name', '')
        if not name:
            raise ValueError('name is required')
        category, created = Category.objects.get_or_create(name=name)
        if row.get('description'):
            category.description = row['description']
            category.save()
        return 'created' if created else 'updated'


@admin.register(Product)
class ProductAdmin(CSVImportMixin, admin.ModelAdmin):
    list_display = ['sku', 'name', 'category', 'supplier', 'unit_price', 'reorder_level', 'is_active']
    list_filter = ['category', 'supplier', 'is_active']
    search_fields = ['sku', 'name', 'barcode']

    csv_columns = [
        ('sku', True, 'Product code — the unique key. Re-using an SKU updates that product.'),
        ('name', True, 'Product name.'),
        ('category', False, 'Category name. Created automatically if it does not exist yet.'),
        ('supplier', False, 'Supplier name. Created automatically if it does not exist yet.'),
        ('unit_price', False, 'Selling price, e.g. 12.50. Defaults to 0.'),
        ('cost_price', False, 'Buying price, e.g. 8.00. Defaults to 0.'),
        ('reorder_level', False, 'Whole number — alert when stock falls to or below it. Defaults to 10.'),
        ('unit', False, 'Unit of measure, e.g. each, kg, carton. Defaults to "each".'),
        ('barcode', False, 'Barcode number.'),
        ('description', False, 'Free-text description.'),
        ('is_active', False, 'yes/no (also accepts true/false or 1/0). Defaults to yes.'),
    ]
    csv_sample_rows = [
        ['BEV-001', 'Cola 1.5L', 'Beverages', 'Samoa Beverages', '8.50', '6.00', '24', 'each',
         '9412345678901', 'Bottled cola, 1.5 litre', 'yes'],
        ['DRY-001', 'Rice 10kg', 'Dry Goods', 'Pacific Foods Ltd', '45.00', '36.00', '10', 'bag',
         '', 'Long grain white rice', 'yes'],
    ]

    def import_csv_row(self, row):
        sku = row.get('sku', '')
        name = row.get('name', '')
        if not sku:
            raise ValueError('sku is required')
        if not name:
            raise ValueError('name is required')

        product, created = Product.objects.get_or_create(
            sku=sku, defaults={'name': name, 'unit_price': 0})
        product.name = name

        if row.get('category'):
            product.category = Category.objects.get_or_create(name=row['category'])[0]
        if row.get('supplier'):
            product.supplier = Supplier.objects.get_or_create(name=row['supplier'])[0]
        if row.get('unit_price') or created:
            product.unit_price = to_decimal(row.get('unit_price'))
        if row.get('cost_price') or created:
            product.cost_price = to_decimal(row.get('cost_price'))
        if row.get('reorder_level') or created:
            product.reorder_level = to_int(row.get('reorder_level'), 10)
        if row.get('unit'):
            product.unit = row['unit']
        if row.get('barcode'):
            product.barcode = row['barcode']
        if row.get('description'):
            product.description = row['description']
        if row.get('is_active'):
            product.is_active = to_bool(row['is_active'])

        product.full_clean(exclude=['category', 'supplier'])
        product.save()
        return 'created' if created else 'updated'

class GRNItemInline(admin.TabularInline):
    model = GRNItem
    extra = 1

@admin.register(GoodsReceivedNote)
class GRNAdmin(admin.ModelAdmin):
    list_display = ['grn_number', 'supplier', 'received_by', 'received_at', 'has_discrepancy']
    inlines = [GRNItemInline]

@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ['timestamp', 'product', 'movement_type', 'quantity', 'reference', 'performed_by']
    list_filter = ['movement_type']

class SaleItemInline(admin.TabularInline):
    model = SaleItem
    extra = 1

@admin.register(Sale)
class SaleAdmin(admin.ModelAdmin):
    list_display = ['sale_number', 'cashier', 'customer_name', 'total_amount', 'payment_method', 'created_at']
    inlines = [SaleItemInline]

@admin.register(StockAlert)
class StockAlertAdmin(admin.ModelAdmin):
    list_display = ['alert_type', 'product', 'is_resolved', 'created_at']
    list_filter = ['alert_type', 'is_resolved']


class ContainerItemInline(admin.TabularInline):
    model = ContainerItem
    extra = 1


class ContainerCommentInline(admin.TabularInline):
    model = ContainerComment
    extra = 0


@admin.register(ContainerType)
class ContainerTypeAdmin(admin.ModelAdmin):
    list_display = ['name', 'is_active']
    list_filter = ['is_active']
    search_fields = ['name']
    list_editable = ['is_active']


@admin.register(Container)
class ContainerAdmin(admin.ModelAdmin):
    list_display = ['container_number', 'container_type', 'supplier', 'status', 'arrival_date',
                    'created_by', 'checked_in_at', 'opened_at', 'closed_at']
    list_filter = ['status', 'supplier', 'container_type']
    search_fields = ['container_number', 'vessel', 'container_type__name']
    inlines = [ContainerItemInline, ContainerCommentInline]


@admin.register(ShipmentTracking)
class ShipmentTrackingAdmin(admin.ModelAdmin):
    list_display = ['request_number', 'request_type', 'scac', 'vessel_name', 'origin_port', 'eta_at',
                    'arrived_at', 't49_status', 'show_in_my_containers', 'last_synced_at']
    list_filter = ['t49_status', 'request_type', 'show_in_my_containers']
    search_fields = ['request_number', 'vessel_name', 'container_numbers']
    readonly_fields = ['t49_request_id', 't49_shipment_id', 'last_synced_at', 'last_sync_message', 'created_at']


# ── CMS — Container Management ────────────────────────────────────────────────
from .models import CmsContainer, ContainerReturn, Driver, ShippingLine, VesselVoyage, Yard  # noqa: E402


@admin.register(Yard)
class YardAdmin(admin.ModelAdmin):
    list_display = ['code', 'description', 'latitude', 'longitude', 'is_active', 'sort_order']
    list_editable = ['is_active', 'sort_order']
    search_fields = ['code', 'description']


@admin.register(ShippingLine)
class ShippingLineAdmin(admin.ModelAdmin):
    list_display = ['name', 'return_days']
    search_fields = ['name']


class PickListAdmin(CSVImportMixin, admin.ModelAdmin):
    """The names offered in a CMS dropdown: add them one by one, or import a CSV."""
    list_display = ['name', 'is_active', 'created_at']
    list_editable = ['is_active']
    list_filter = ['is_active']
    search_fields = ['name']

    def import_csv_row(self, row):
        name = ' '.join(row.get('name', '').split())
        if not name:
            raise ValueError('the name is blank')
        entry = self.model.objects.filter(name__iexact=name).first()
        created = entry is None
        if created:
            entry = self.model(name=name)
        if row.get('is_active'):
            entry.is_active = to_bool(row['is_active'])
        try:
            entry.full_clean()
        except forms.ValidationError as exc:
            raise ValueError(' '.join(exc.messages))
        entry.save()
        return 'created' if created else 'updated'


@admin.register(VesselVoyage)
class VesselVoyageAdmin(PickListAdmin):
    csv_columns = [('name', True, 'Vessel and voyage, e.g. Southern Lily 2441N. '
                                  'The heading can also be Vessel Voyage, Vessel or Voyage.'),
                   ('is_active', False, 'yes/no: no hides it from the dropdown. New names default to yes.')]
    csv_sample_rows = [['Southern Lily 2441N', 'yes'], ['Capitaine Quiros 112', 'yes']]
    csv_aliases = {'name': 'name', 'vesselvoyage': 'name', 'vesselvoyages': 'name', 'vessel': 'name',
                   'vessels': 'name', 'vesselname': 'name', 'voyage': 'name', 'isactive': 'is_active', 'active': 'is_active'}


@admin.register(Driver)
class DriverAdmin(PickListAdmin):
    csv_columns = [('name', True, "The driver's name. The heading can also be Driver or Driver Name."),
                   ('is_active', False, 'yes/no: no hides them from the dropdown. New names default to yes.')]
    csv_sample_rows = [['Sione T.', 'yes'], ['Example Driver', 'yes']]
    csv_aliases = {'name': 'name', 'driver': 'name', 'drivers': 'name', 'drivername': 'name',
                   'isactive': 'is_active', 'active': 'is_active'}


class ContainerReturnInline(admin.TabularInline):
    model = ContainerReturn
    extra = 0
    readonly_fields = ['location', 'created_at']


@admin.register(CmsContainer)
class CmsContainerAdmin(admin.ModelAdmin):
    list_display = ['code', 'yard', 'status', 'owner', 'vessel_voyage', 'arrival_date', 'driver', 'returned']
    list_filter = ['returned', 'status', 'yard', 'owner']
    search_fields = ['code', 'description', 'vessel_voyage', 'driver', 'note']
    date_hierarchy = 'arrival_date'
    inlines = [ContainerReturnInline]


from .models import PendingContainer  # noqa: E402


@admin.register(PendingContainer)
class PendingContainerAdmin(admin.ModelAdmin):
    list_display = ['code', 'description', 'owner', 'vessel_voyage', 'eta']
    list_filter = ['owner']
    search_fields = ['code', 'description', 'vessel_voyage', 'note']


@admin.register(ContainerReturn)
class ContainerReturnAdmin(admin.ModelAdmin):
    list_display = ['container', 'yard', 'status', 'location', 'returned_date', 'staff_name', 'driver']
    list_filter = ['status', 'yard']
    search_fields = ['container__code', 'staff_name', 'driver']


from .models import ContainerTransfer  # noqa: E402


@admin.register(ContainerTransfer)
class ContainerTransferAdmin(admin.ModelAdmin):
    list_display = ['container', 'from_yard', 'to_yard', 'transferred_date', 'driver', 'staff_name', 'note']
    list_filter = ['from_yard', 'to_yard']
    search_fields = ['container__code', 'driver', 'staff_name', 'note']


from .models import CmsAuditLog  # noqa: E402


@admin.register(CmsAuditLog)
class CmsAuditLogAdmin(admin.ModelAdmin):
    """View-only, like the Audit Log tab in the CMS: nobody can add, change or delete entries."""
    list_display = ['created_at', 'username', 'action', 'object_label', 'summary', 'source', 'ip_address']
    list_filter = ['action', 'created_at']
    search_fields = ['object_label', 'summary', 'username', 'full_name']
    readonly_fields = [f.name for f in CmsAuditLog._meta.fields]
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ── Scheduled emails ──────────────────────────────────────────────────────────
from django import forms  # noqa: E402
from django.contrib import messages  # noqa: E402
from django.http import HttpResponse  # noqa: E402
from django.shortcuts import get_object_or_404, redirect  # noqa: E402
from django.urls import path, reverse  # noqa: E402

from .forms import CmsEmailSettingsForm, EmailScheduleForm  # noqa: E402
from .models import CmsEmail, CmsEmailSettings, EmailSchedule  # noqa: E402


@admin.register(EmailSchedule)
class EmailScheduleAdmin(admin.ModelAdmin):
    form = EmailScheduleForm
    list_display = ['name', 'enabled', 'report', 'frequency', 'send_time', 'days_display', 'recipient_count', 'last_sent_at', 'last_result',
                    'buttons']
    list_editable = ['enabled']
    readonly_fields = ['last_sent_at', 'last_result']
    actions = ['send_selected_now']
    fieldsets = [
        (None, {'fields': ['name', 'enabled', 'report', 'recipients', 'sender']}),
        ('When', {'fields': ['frequency', 'send_time', 'days', 'covers_days', 'weekday', 'month_day']}),
        ('Last sent', {'fields': ['last_sent_at', 'last_result']}),
    ]

    @admin.display(description='Recipients')
    def recipient_count(self, obj):
        return len(obj.recipient_list())

    @admin.display(description='')
    def buttons(self, obj):
        return format_html('<a class="button" href="{}">Send now</a> <a class="button" href="{}" target="_blank">Preview</a>',
                           reverse('admin:inventory_emailschedule_send', args=[obj.pk]),
                           reverse('admin:inventory_emailschedule_preview', args=[obj.pk]))

    def get_urls(self):
        own = [
            path('<int:pk>/send/', self.admin_site.admin_view(self.send_view), name='inventory_emailschedule_send'),
            path('<int:pk>/preview/', self.admin_site.admin_view(self.preview_view),
                 name='inventory_emailschedule_preview'),
        ]
        return own + super().get_urls()

    def _send(self, request, schedule):
        from .yard_report import send
        try:
            self.message_user(request, f'{schedule}: {send(schedule)}', messages.SUCCESS)
        except Exception as exc:     # kept on the schedule by send()
            self.message_user(request, f'{schedule}: sending failed — {exc}', messages.ERROR)

    def send_view(self, request, pk):
        """Asks first (GET), sends on POST."""
        from django.template.response import TemplateResponse
        schedule = get_object_or_404(EmailSchedule, pk=pk)
        if not self.has_change_permission(request, schedule):
            return redirect('admin:index')
        if request.method == 'POST':
            self._send(request, schedule)
            return redirect('admin:inventory_emailschedule_changelist')
        return TemplateResponse(request, 'admin/inventory/emailschedule/send_confirm.html', {
            **self.admin_site.each_context(request), 'opts': self.model._meta, 'schedule': schedule,
            'title': f'Send “{schedule}” now?'})

    def preview_view(self, request, pk):
        """The email as it would be sent now, in the browser (nothing is sent)."""
        from .yard_report import build_message
        schedule = get_object_or_404(EmailSchedule, pk=pk)
        if not self.has_view_permission(request, schedule):
            return redirect('admin:index')
        message = build_message(schedule)
        html = next(content for content, mimetype in message.alternatives if mimetype == 'text/html')
        return HttpResponse(html)

    @admin.action(description='Send the selected emails now')
    def send_selected_now(self, request, queryset):
        for schedule in queryset:
            self._send(request, schedule)


# ── CMS notification emails ───────────────────────────────────────────────────

@admin.register(CmsEmailSettings)
class CmsEmailSettingsAdmin(admin.ModelAdmin):
    """One page: the menu link opens it straight away."""
    form = CmsEmailSettingsForm
    readonly_fields = ['last_sent_at', 'last_result']
    fieldsets = [
        (None, {'fields': ['enabled', 'sender', 'recipients']}),
        ('What to email about', {'fields': ['actions']}),
        ('Last email', {'fields': ['last_sent_at', 'last_result']}),
    ]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if self.has_view_permission(request):
            CmsEmailSettings.objects.get_or_create(pk=1)
        return redirect('admin:inventory_cmsemailsettings_change', 1)

    def get_urls(self):
        return [path('preview/', self.admin_site.admin_view(self.preview_view),
                     name='inventory_cmsemailsettings_preview')] + super().get_urls()

    def preview_view(self, request):
        """What an email looks like (nothing is sent)."""
        from .cms_notify import test_message
        if not self.has_view_permission(request):
            return redirect('admin:index')
        return HttpResponse(test_message(CmsEmailSettings.load(), request.user).alternatives[0][0])

    def response_change(self, request, obj):
        if '_test' in request.POST:
            from .cms_notify import test_message
            if not obj.recipient_list():
                self.message_user(request, 'Saved. Add at least one address under "Send to" to send a test.', messages.WARNING)
            else:
                try:
                    test_message(obj, request.user).send()
                    self.message_user(request, f'Saved, and a test email was sent from {obj.sender} to '
                                               f'{", ".join(obj.recipient_list())}.', messages.SUCCESS)
                except Exception as exc:
                    self.message_user(request, f'Saved, but the test email from {obj.sender} failed: {exc}', messages.ERROR)
        else:
            self.message_user(request, 'Saved.', messages.SUCCESS)
        return redirect('admin:inventory_cmsemailsettings_change', obj.pk)


@admin.register(CmsEmail)
class CmsEmailAdmin(admin.ModelAdmin):
    """What was emailed, and what is waiting or failed. View-only, apart from Send again."""
    list_display = ['created_at', 'container', 'action', 'staff', 'state', 'sent_at', 'sent_to', 'error']
    list_filter = [('sent_at', admin.EmptyFieldListFilter), 'entry__action', 'created_at']
    search_fields = ['entry__object_label', 'entry__username', 'entry__full_name']
    list_select_related = ['entry']
    list_display_links = None
    actions = ['send_again']

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='Container')
    def container(self, obj):
        return obj.entry.object_label

    @admin.display(description='Action')
    def action(self, obj):
        return obj.entry.get_action_display()

    @admin.display(description='Staff')
    def staff(self, obj):
        return obj.entry.full_name or obj.entry.username or 'System'

    @admin.display(description='Status')
    def state(self, obj):
        from .cms_notify import MAX_ATTEMPTS
        if obj.sent_at:
            return 'Sent'
        return 'Not sent' if obj.attempts >= MAX_ATTEMPTS else 'Trying again' if obj.error else 'Waiting'

    @admin.action(description='Send the selected emails again', permissions=['change'])
    def send_again(self, request, queryset):
        """Picked up by the scheduler within a minute. The whole batch goes, as it was one email."""
        batches = set(queryset.values_list('batch', flat=True))
        CmsEmail.objects.filter(batch__in=batches).update(sent_at=None, claimed_at=None, next_try_at=None, attempts=0, error='')
        self.message_user(request, f'{len(batches)} email(s) will be sent again within a minute or two.', messages.SUCCESS)
