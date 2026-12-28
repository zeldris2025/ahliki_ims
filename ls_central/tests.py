from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from inventory.models import DispatchComment, Invoice, Product, UserProfile

from .client import LsCentralClient, LsCentralError, NotConfigured
from .models import LsCentralInvoice
from .sync import ProductMatcher, sync_invoices

KEYS = dict(LS_CENTRAL_TENANT_ID='tenant', LS_CENTRAL_CLIENT_ID='client', LS_CENTRAL_CLIENT_SECRET='secret',
            LS_CENTRAL_ENVIRONMENT='Production', LS_CENTRAL_COMPANY='')


def ls_invoice(number='SI-1001', status='Open', lines=None, **extra):
    doc = {
        'id': f'id-{number}', 'number': number, 'status': status,
        'invoiceDate': timezone.localdate().isoformat(), 'dueDate': '2026-12-01',
        'shortcutDimension1Code': 'HDQ',
        'customerNumber': 'C0042', 'customerName': 'Apia Mini Mart', 'salesperson': 'JS',
        'totalAmountIncludingTax': 230.0, 'totalTaxAmount': 30.0,
        'salesInvoiceLines': lines if lines is not None else [
            {'lineType': 'Item', 'lineObjectNumber': 'RICE10', 'description': 'Rice 10kg',
             'quantity': 4, 'unitPrice': 50.0, 'discountPercent': 0, 'unitOfMeasureCode': 'BAG'},
        ],
    }
    doc.update(extra)
    return doc


class FakeClient:
    def __init__(self, docs, items=None):
        self.docs = docs
        self.items = items or {}
        self.item_calls = []

    def sales_invoices(self, since):
        return [d for d in self.docs if d['invoiceDate'] >= since.isoformat()]

    def sales_invoices_after(self, number):
        return [d for d in self.docs if d['number'] > number]     # compared as text, like LS Central

    def sales_invoices_where(self, where):
        field, value = where.split(' eq ')     # the two filters the sync uses: status, number
        return [d for d in self.docs if str(d[field]) == value.strip("'")]

    def item(self, item_id):
        self.item_calls.append(item_id)
        if item_id not in self.items:
            raise LsCentralError('Not found (404)')
        return self.items[item_id]


@override_settings(**KEYS)
class SyncTests(TestCase):
    def setUp(self):
        self.rice = Product.objects.create(sku='RICE10', name='Rice 10kg', unit_price=Decimal('50'))

    def test_new_invoice_goes_to_dispatch(self):
        run = sync_invoices(client=FakeClient([ls_invoice()]))
        self.assertTrue(run.ok)
        self.assertEqual(run.imported, 1)
        inv = Invoice.objects.get(invoice_number='SI-1001')
        self.assertEqual(inv.dispatch_status, 'pending')
        self.assertEqual(inv.customer_name, 'Apia Mini Mart')
        self.assertEqual(inv.account_number, 'C0042')
        self.assertEqual(inv.total_amount, Decimal('230'))
        item = inv.items.get()
        self.assertEqual((item.product, item.quantity, item.unit_price), (self.rice, 4, Decimal('50')))
        self.assertEqual(inv.ls_central.ls_id, 'id-SI-1001')

    def test_second_sync_does_not_duplicate(self):
        sync_invoices(client=FakeClient([ls_invoice()]))
        run = sync_invoices(client=FakeClient([ls_invoice()]))
        self.assertEqual(run.imported, 0)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_paid_later_updates_status(self):
        sync_invoices(client=FakeClient([ls_invoice()]))
        run = sync_invoices(client=FakeClient([ls_invoice(status='Paid')]))
        self.assertEqual(run.updated, 1)
        self.assertEqual(Invoice.objects.get().status, 'paid')

    def test_drafts_are_imported_and_labelled(self):
        run = sync_invoices(client=FakeClient([ls_invoice(status='Draft')]))
        self.assertEqual(run.imported, 1)
        inv = Invoice.objects.get()
        self.assertTrue(inv.is_ls_draft)
        self.assertEqual(inv.dispatch_status, 'pending')
        self.assertEqual(inv.items.get().quantity, 4)

    def test_draft_edits_in_ls_central_reach_the_pick_list(self):
        sync_invoices(client=FakeClient([ls_invoice(status='Draft')]))
        edited = ls_invoice(status='Draft', invoiceDate='2020-01-31', customerName='Apia Mini Mart Ltd',
                            totalAmountIncludingTax=115.0, totalTaxAmount=15.0, lines=[
            {'lineType': 'Item', 'lineObjectNumber': 'RICE10', 'description': 'Rice 10kg',
             'quantity': 2, 'unitPrice': 50.0, 'discountPercent': 0, 'unitOfMeasureCode': 'BAG'}])
        sync_invoices(client=FakeClient([edited]))      # found as a pending draft, whatever its date
        inv = Invoice.objects.get()
        self.assertEqual(inv.items.get().quantity, 2)
        self.assertEqual((inv.customer_name, inv.total_amount), ('Apia Mini Mart Ltd', Decimal('115')))

    def test_posted_draft_loses_its_label_without_duplicating(self):
        sync_invoices(client=FakeClient([ls_invoice(status='Draft')]))
        sync_invoices(client=FakeClient([ls_invoice(status='Open')]))
        inv = Invoice.objects.get()
        self.assertFalse(inv.is_ls_draft)
        # Posted under a new id: the same invoice is updated, not imported again.
        sync_invoices(client=FakeClient([ls_invoice(number='SI-2002', status='Draft')]))
        run = sync_invoices(client=FakeClient([ls_invoice(number='SI-2002', status='Paid', id='posted-2002')]))
        self.assertEqual(run.imported, 0)
        posted = Invoice.objects.get(invoice_number='SI-2002')
        self.assertFalse(posted.is_ls_draft)
        self.assertEqual((posted.ls_central.ls_id, posted.status), ('posted-2002', 'paid'))

    def test_draft_deleted_in_ls_central_leaves_pending_dispatch(self):
        sync_invoices(client=FakeClient([ls_invoice(status='Draft'), ls_invoice(number='SI-1002')]))
        run = sync_invoices(client=FakeClient([ls_invoice(number='SI-1002')]))
        self.assertEqual(list(Invoice.objects.values_list('invoice_number', flat=True)), ['SI-1002'])
        self.assertIn('1 draft deleted in LS Central', run.message)

    def test_draft_label_shows_on_dispatch_pages(self):
        sync_invoices(client=FakeClient([ls_invoice(status='Draft')]))
        user = User.objects.create_superuser('boss', password='x')
        self.client.force_login(user)
        inv = Invoice.objects.get()
        self.assertContains(self.client.get(reverse('warehouse_dispatch_list') + '?when=all'), '>Draft</span>')
        self.assertContains(self.client.get(reverse('warehouse_dispatch_detail', args=[inv.pk])), 'Draft in LS Central')

    def test_missing_and_fractional_lines_are_noted(self):
        lines = [
            {'lineType': 'Item', 'lineObjectNumber': 'NOPE', 'description': 'Mystery', 'quantity': 2, 'unitPrice': 5},
            {'lineType': 'Item', 'lineObjectNumber': 'rice10', 'description': 'Rice', 'quantity': 2.5, 'unitPrice': 50},
            {'lineType': 'Item', 'lineObjectNumber': '', 'description': 'No item number', 'quantity': 1},
            {'lineType': 'Comment', 'description': 'Deliver after 2pm', 'quantity': 0},
        ]
        run = sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))
        self.assertEqual(run.unmatched_lines, 1)        # only the line with no item number
        inv = Invoice.objects.get()
        self.assertEqual(inv.items.get(product=self.rice).quantity, 3)   # 2.5 rounded, SKU matched case-insensitively
        self.assertTrue(inv.items.filter(product__sku='NOPE').exists())   # added to the catalogue
        note = DispatchComment.objects.get(invoice=inv).body
        self.assertIn('NOPE — Mystery', note)
        self.assertIn('No item number', note)
        self.assertIn('2.5 → 3', note)

    def test_matched_by_name_when_item_no_is_not_a_sku(self):
        # Same name, two units of measure: the line's unit picks the right one.
        Product.objects.create(sku='BUTTER-6', name='Anchor Butter 40*227G', unit='6pack', unit_price=Decimal('20'))
        case = Product.objects.create(sku='BUTTER-40', name='Anchor Butter 40*227G', unit='case40',
                                      unit_price=Decimal('130'))
        lines = [{'lineType': 'Item', 'lineObjectNumber': 'AL10000097', 'description': 'Anchor  Butter 40*227G ',
                  'quantity': 2, 'unitPrice': 125, 'unitOfMeasureCode': 'CASE40'}]
        run = sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))
        self.assertEqual(run.unmatched_lines, 0)
        item = Invoice.objects.get().items.get()
        self.assertEqual((item.product, item.quantity, item.unit_price), (case, 2, Decimal('125')))
        stored = LsCentralInvoice.objects.get().lines
        self.assertEqual((stored[0]['item_no'], stored[0]['sku']), ('AL10000097', 'BUTTER-40'))

    def test_pending_invoice_is_refilled_when_product_appears(self):
        lines = [{'lineType': 'Item', 'lineObjectNumber': '', 'description': 'Sugar 1kg', 'quantity': 3,
                  'unitPrice': 4}]
        sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))
        inv = Invoice.objects.get()
        self.assertFalse(inv.items.exists())
        self.assertTrue(inv.comments.exists())

        sugar = Product.objects.create(sku='SUGAR1', name='Sugar 1kg', unit_price=Decimal('4'))
        run = sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))
        self.assertIn('1 pick list filled in', run.message)
        self.assertEqual(inv.items.get().product, sugar)
        self.assertFalse(inv.comments.exists())     # the "no match" note is gone
        self.assertEqual(LsCentralInvoice.objects.get().unmatched_lines, [])

    def test_dispatched_invoice_is_not_rebuilt(self):
        lines = [{'lineType': 'Item', 'lineObjectNumber': '', 'description': 'Sugar 1kg', 'quantity': 3}]
        sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))
        Invoice.objects.update(dispatch_status='dispatched')
        Product.objects.create(sku='SUGAR1', name='Sugar 1kg', unit_price=Decimal('4'))
        sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))
        self.assertFalse(Invoice.objects.get().items.exists())

    def test_missing_stock_item_is_added_to_catalogue(self):
        lines = [
            {'lineType': 'Item', 'itemId': 'g-chicken', 'lineObjectNumber': 'AL10003380',
             'description': 'Tanumapua Chicken Whole 2pcs', 'quantity': 3, 'unitPrice': 21.5,
             'unitOfMeasureCode': 'EACH'},
            {'lineType': 'Item', 'itemId': 'g-chicken', 'lineObjectNumber': 'AL10003380',
             'description': 'Tanumapua Chicken Whole 2pcs', 'quantity': 1, 'unitPrice': 21.5,
             'unitOfMeasureCode': 'EACH'},
            {'lineType': 'Item', 'itemId': 'g-sundry', 'lineObjectNumber': 'TRUCK SUNDRY',
             'description': 'FREIGHT', 'quantity': 1, 'unitPrice': 30},
        ]
        client = FakeClient([ls_invoice(lines=lines)], items={
            'g-chicken': {'number': 'AL10003380', 'displayName': 'Tanumapua Chicken Whole 2pcs', 'type': 'Inventory',
                          'baseUnitOfMeasureCode': 'EACH', 'gtin': '9400001', 'unitPrice': 22, 'unitCost': 15},
            'g-sundry': {'number': 'TRUCK SUNDRY', 'displayName': 'Truck sundry', 'type': 'Non-Inventory'},
        })
        run = sync_invoices(client=client)
        self.assertIn('1 product added to the catalogue', run.message)
        self.assertEqual(run.unmatched_lines, 0)
        self.assertEqual(sorted(client.item_calls), ['g-chicken', 'g-sundry'])   # each card read once

        chicken = Product.objects.get(sku='AL10003380')
        self.assertEqual((chicken.name, chicken.unit, chicken.unit_price, chicken.cost_price, chicken.barcode),
                         ('Tanumapua Chicken Whole 2pcs', 'each', Decimal('21.5'), Decimal('15'), '9400001'))
        self.assertFalse(Product.objects.filter(sku='TRUCK SUNDRY').exists())
        inv = Invoice.objects.get()
        self.assertEqual(sorted(inv.items.values_list('quantity', flat=True)), [1, 3])
        self.assertIn('added to Products automatically', inv.comments.get().body)
        self.assertTrue(LsCentralInvoice.objects.get().lines[2]['non_stock'])

    def test_item_card_unreadable_product_made_from_invoice_line(self):
        lines = [{'lineType': 'Item', 'itemId': 'g-x', 'lineObjectNumber': 'AL9', 'description': 'Mystery Box',
                  'quantity': 2, 'unitPrice': 5, 'unitOfMeasureCode': 'CASE12'}]
        run = sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))   # item lookup refused
        self.assertEqual(run.unmatched_lines, 0)
        product = Product.objects.get(sku='AL9')
        self.assertEqual((product.name, product.unit, product.unit_price), ('Mystery Box', 'case12', Decimal('5')))
        self.assertEqual(Invoice.objects.get().items.get().product, product)

    def test_existing_invoice_number_is_linked_not_duplicated(self):
        Invoice.objects.create(invoice_number='SI-1001', customer_name='Uploaded PDF')
        run = sync_invoices(client=FakeClient([ls_invoice()]))
        self.assertEqual(run.imported, 0)
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertTrue(LsCentralInvoice.objects.get().linked_existing)
        self.assertEqual(Invoice.objects.get().site, 'HDQ')

    def test_payment_status_is_ignored(self):
        docs = [ls_invoice(number=f'10000{n}', status=status) for n, status in
                enumerate(['Open', 'Paid', ' ', 'Draft', 'In Review', 'Canceled', 'Corrective'])]
        sync_invoices(client=FakeClient(docs))
        self.assertEqual(set(Invoice.objects.values_list('invoice_number', flat=True)),
                         {'100000', '100001', '100002', '100003'})     # drafts too

    def test_backdated_invoice_with_a_new_number_is_imported(self):
        current = ls_invoice(number='106230')
        sync_invoices(client=FakeClient([current]))
        docs = [current,
                ls_invoice(number='106231', status='Paid', invoiceDate='2020-01-31'),
                ls_invoice(number='106100', invoiceDate='2020-01-31'),    # history
                ls_invoice(number='99999', invoiceDate='2020-01-31')]     # only newer when compared as text
        run = sync_invoices(client=FakeClient(docs))
        self.assertEqual(run.imported, 1)
        self.assertTrue(Invoice.objects.filter(invoice_number='106231').exists())

    @override_settings(LS_CENTRAL_IMPORT_BATCH=2)
    def test_newest_invoices_come_first_and_the_rest_follow(self):
        sync_invoices(client=FakeClient([ls_invoice(number='106000')]))
        docs = [ls_invoice(number=str(n), invoiceDate='2020-01-31') for n in range(106001, 106006)]
        run = sync_invoices(client=FakeClient(docs))
        self.assertEqual(run.imported, 2)
        self.assertIn('3 older invoices waiting', run.message)
        self.assertEqual(set(Invoice.objects.values_list('invoice_number', flat=True)),
                         {'106000', '106005', '106004'})
        sync_invoices(client=FakeClient(docs))     # backdated, so only the resume point finds them
        run = sync_invoices(client=FakeClient(docs))
        self.assertEqual(Invoice.objects.count(), 6)
        self.assertEqual(run.resume_after, '')

    @override_settings(LS_CENTRAL_IMPORT_BATCH=2)
    def test_sync_now_pulls_the_whole_day_in_one_go(self):
        docs = [ls_invoice(number=str(n)) for n in range(106001, 106006)]
        docs.append(ls_invoice(number='SI-1001', status='Draft', id='draft-1'))
        run = sync_invoices(client=FakeClient(docs), everything=True)
        self.assertEqual(run.imported, 6)       # every invoice and the draft, not 2
        self.assertNotIn('waiting', run.message)
        self.assertEqual(run.resume_after, '')

    def test_first_sync_does_not_import_history(self):
        sync_invoices(client=FakeClient([ls_invoice(number='106100', invoiceDate='2020-01-31')]))
        self.assertFalse(Invoice.objects.exists())

    def test_connection_error_is_recorded(self):
        class Broken:
            def sales_invoices(self, since):
                raise LsCentralError('Could not reach LS Central: timed out')
        run = sync_invoices(client=Broken())
        self.assertFalse(run.ok)
        self.assertIn('timed out', run.message)


class ConfigTests(TestCase):
    @override_settings(LS_CENTRAL_TENANT_ID='', LS_CENTRAL_CLIENT_ID='', LS_CENTRAL_CLIENT_SECRET='')
    def test_missing_keys_named(self):
        with self.assertRaises(NotConfigured) as ctx:
            LsCentralClient.from_settings()
        self.assertIn('LS_CENTRAL_CLIENT_SECRET', str(ctx.exception))

    @override_settings(**KEYS)
    def test_api_address(self):
        client = LsCentralClient.from_settings()
        self.assertEqual(client.base, 'https://api.businesscentral.dynamics.com/v2.0/tenant/Production/api/v2.0')

    def test_company_picked_by_name(self):
        client = LsCentralClient('t', 'c', 's', 'Production', company='ah liki wholesale')
        with mock.patch.object(client, 'companies', return_value=[
                {'id': 'a', 'name': 'CRONUS'}, {'id': 'b', 'name': 'Ah Liki Wholesale'}]):
            self.assertEqual(client.company_id(), 'b')


@override_settings(**KEYS)
class ViewTests(TestCase):
    def login(self, role):
        user = User.objects.create_user(role, password='pw')
        UserProfile.objects.update_or_create(user=user, defaults={'role': role, 'sites': 'HDQ'})
        self.client.force_login(user)

    def test_dispatcher_sees_bar_and_can_sync(self):
        self.login('wms_dispatcher')
        resp = self.client.get(reverse('warehouse_dispatch_list'))
        self.assertContains(resp, 'LS Central invoices')
        self.assertNotContains(resp, f'href="{reverse("ls_central:status")}"')   # settings link is admin-only
        with mock.patch('ls_central.views.sync_invoices') as sync:
            sync.return_value = mock.Mock(ok=True, message='1 new invoice imported.')
            resp = self.client.post(reverse('ls_central:sync'), {'next': reverse('warehouse_dispatch_list')})
        self.assertRedirects(resp, reverse('warehouse_dispatch_list'), fetch_redirect_response=False)

    def test_status_page_hides_secret_and_is_admin_only(self):
        self.login('wms_dispatcher')
        self.assertNotEqual(self.client.get(reverse('ls_central:status')).status_code, 200)
        self.client.logout()
        self.login('admin')
        resp = self.client.get(reverse('ls_central:status'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, '>secret<')
        self.assertContains(resp, 'set (6 characters, hidden)')

    def test_dispatch_page_knows_when_new_invoices_arrive(self):
        self.login('wms_dispatcher')
        url = reverse('ls_central:latest')
        self.assertEqual(self.client.get(url).json(), {'latest': 0})
        self.assertContains(self.client.get(reverse('warehouse_dispatch_list')), 'data-latest="0"')
        sync_invoices(client=FakeClient([ls_invoice()]))
        newest = LsCentralInvoice.objects.get().pk
        self.assertEqual(self.client.get(url).json(), {'latest': newest})
        self.assertContains(self.client.get(reverse('warehouse_dispatch_list')), f'data-latest="{newest}"')

    def test_recent_syncs_are_paged(self):
        from .models import LsCentralSync
        for n in range(20):     # run 19 is the latest
            run = LsCentralSync.objects.create(ok=True, message=f'run {n:02d} done')
            LsCentralSync.objects.filter(pk=run.pk).update(
                started_at=timezone.now() - timezone.timedelta(minutes=20 - n))
        self.login('admin')
        first = self.client.get(reverse('ls_central:status'))
        self.assertContains(first, 'run 19 done')
        self.assertNotContains(first, 'run 04 done')
        self.assertContains(first, 'Page 1 / 2')
        second = self.client.get(reverse('ls_central:status') + '?sync_page=2')
        self.assertContains(second, 'run 04 done')
        self.assertNotContains(second, 'run 19 done')

    def test_imported_invoice_pages_render_without_cashier_or_comment_author(self):
        self.login('wms_dispatcher')
        run = sync_invoices(client=FakeClient([ls_invoice(lines=[
            {'lineType': 'Item', 'lineObjectNumber': 'UNKNOWN', 'description': 'Unmatched item',
             'quantity': 2, 'unitPrice': 5},
        ])]))
        self.assertTrue(run.ok)
        invoice = Invoice.objects.get(invoice_number='SI-1001')

        dispatch = self.client.get(reverse('warehouse_dispatch_detail', args=[invoice.pk]))
        self.assertEqual(dispatch.status_code, 200)
        self.assertContains(dispatch, 'Uploaded by</td><td>LS Central')
        self.assertContains(dispatch, 'System')
        self.assertContains(dispatch, 'Unmatched item')

        detail = self.client.get(reverse('invoice_detail', args=[invoice.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Uploaded by</td><td>LS Central')

    def test_imported_invoice_shows_document_and_can_be_dispatched(self):
        self.login('wms_dispatcher')
        sync_invoices(client=FakeClient([ls_invoice(lines=[
            {'lineType': 'Item', 'itemId': 'g-fr', 'lineObjectNumber': 'FREIGHT', 'description': 'Air freight',
             'quantity': 1, 'unitPrice': 30},
            {'lineType': 'Comment', 'description': 'Deliver after 2pm'},
        ])], items={'g-fr': {'number': 'FREIGHT', 'type': 'Service'}}))
        invoice = Invoice.objects.get(invoice_number='SI-1001')
        page = self.client.get(reverse('warehouse_dispatch_detail', args=[invoice.pk]))
        self.assertContains(page, 'Invoice Document')
        self.assertContains(page, 'Air freight')
        self.assertContains(page, 'Non-stock item')
        self.assertContains(page, 'Deliver after 2pm')
        self.assertContains(page, 'Confirm Dispatch')   # nothing to tick, but it can still be cleared
        self.assertFalse(Product.objects.filter(sku='FREIGHT').exists())

        resp = self.client.post(reverse('warehouse_dispatch_submit', args=[invoice.pk]), {'truck_plate': 'S1234'})
        self.assertEqual(resp.status_code, 302)
        invoice.refresh_from_db()
        self.assertEqual(invoice.dispatch_status, 'dispatched')

    def test_process_dispatch_adds_missing_products(self):
        self.login('wms_dispatcher')
        lines = [{'lineType': 'Item', 'lineObjectNumber': 'AL10003380', 'description': 'Tanumapua Chicken Whole 2pcs',
                  'quantity': 3, 'unitPrice': 21.5, 'unitOfMeasureCode': 'EACH'}]
        with mock.patch('ls_central.sync.ProductMatcher.create', return_value=None):
            sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))   # imported while it couldn't be added
        invoice = Invoice.objects.get()
        self.assertFalse(invoice.items.exists())

        with override_settings(LS_CENTRAL_TENANT_ID=''):   # LS Central not reachable from the page
            page = self.client.get(reverse('warehouse_dispatch_detail', args=[invoice.pk]))
        self.assertContains(page, '1 product not in the catalogue added to Products from this invoice: AL10003380')
        self.assertContains(page, 'Order Checklist')
        self.assertContains(page, 'Tanumapua Chicken Whole 2pcs')
        product = Product.objects.get(sku='AL10003380')
        self.assertEqual(invoice.items.get().product, product)
        self.assertEqual(LsCentralInvoice.objects.get().unmatched_lines, [])

        # Opening it again adds nothing more.
        self.client.get(reverse('warehouse_dispatch_detail', args=[invoice.pk]))
        self.assertEqual(Product.objects.filter(sku='AL10003380').count(), 1)

    def _invoice_with_unstocked_item(self):
        Product.objects.create(sku='AL10003380', name='Tanumapua Chicken Whole 2pcs', unit_price=Decimal('6'))
        sync_invoices(client=FakeClient([ls_invoice(lines=[
            {'lineType': 'Item', 'lineObjectNumber': 'AL10003380', 'description': 'Tanumapua Chicken Whole 2pcs',
             'quantity': 3, 'unitPrice': 6}])]))
        return Invoice.objects.get()

    @override_settings(DISPATCH_ALLOW_NO_STOCK=True)
    def test_item_with_no_stock_can_be_dispatched_in_testing_mode(self):
        from inventory.models import StockMovement
        self.login('wms_dispatcher')
        invoice = self._invoice_with_unstocked_item()
        item = invoice.items.get()
        page = self.client.get(reverse('warehouse_dispatch_detail', args=[invoice.pk]))
        self.assertContains(page, 'Testing mode')
        self.assertNotContains(page, 'title="No stock available"')
        self.assertContains(page, f'name="dispatch_qty_{item.pk}"')

        self.client.post(reverse('warehouse_dispatch_submit', args=[invoice.pk]), {
            'truck_plate': 'S1234', 'checked_items': [item.pk], f'dispatch_qty_{item.pk}': 3})
        invoice.refresh_from_db()
        self.assertEqual(invoice.dispatch_status, 'dispatched')
        self.assertEqual(StockMovement.objects.get(product=item.product).quantity, -3)

    @override_settings(DISPATCH_ALLOW_NO_STOCK=False)
    def test_item_with_no_stock_blocks_dispatch_when_testing_mode_is_off(self):
        self.login('wms_dispatcher')
        invoice = self._invoice_with_unstocked_item()
        item = invoice.items.get()
        page = self.client.get(reverse('warehouse_dispatch_detail', args=[invoice.pk]))
        self.assertNotContains(page, 'Testing mode')
        self.assertContains(page, 'title="No stock available"')

        self.client.post(reverse('warehouse_dispatch_submit', args=[invoice.pk]), {
            'truck_plate': 'S1234', 'checked_items': [item.pk], f'dispatch_qty_{item.pk}': 3})
        invoice.refresh_from_db()
        self.assertEqual(invoice.dispatch_status, 'pending')

    @override_settings(DISPATCH_ALLOW_NO_STOCK=True)
    def test_changed_quantity_needs_short_or_other_reason(self):
        self.login('wms_dispatcher')
        invoice = self._invoice_with_unstocked_item()
        item = invoice.items.get()
        page = self.client.get(reverse('warehouse_dispatch_detail', args=[invoice.pk]))
        self.assertContains(page, f'name="reason_{item.pk}"')
        self.assertContains(page, '<option value="short">Short</option>', html=True)
        self.assertContains(page, '<option value="other">Other</option>', html=True)

        url = reverse('warehouse_dispatch_submit', args=[invoice.pk])
        data = {'truck_plate': 'S1234', 'checked_items': [item.pk], f'dispatch_qty_{item.pk}': 2}
        for reason in ('', 'nonsense'):
            self.client.post(url, {**data, f'reason_{item.pk}': reason})
            invoice.refresh_from_db()
            self.assertEqual(invoice.dispatch_status, 'pending', reason)

        self.client.post(url, {**data, f'reason_{item.pk}': 'short'})
        invoice.refresh_from_db()
        self.assertEqual(invoice.dispatch_status, 'dispatched')
        self.assertIn('Reason: Short', invoice.comments.get().body)

    def test_long_invoice_is_a_closed_dropdown_above_the_full_checklist(self):
        self.login('wms_dispatcher')
        lines = []
        for n in range(50):
            Product.objects.create(sku=f'P{n}', name=f'Product {n}', unit_price=Decimal('1'))
            lines.append({'lineType': 'Item', 'lineObjectNumber': f'P{n}', 'description': f'Product {n}',
                          'quantity': 1, 'unitPrice': 1})
        sync_invoices(client=FakeClient([ls_invoice(lines=lines)]))
        invoice = Invoice.objects.get()
        page = self.client.get(reverse('warehouse_dispatch_detail', args=[invoice.pk])).content.decode()
        self.assertIn('<details class="card ls-doc" style="margin-bottom:16px">', page)    # closed
        self.assertIn('50 lines', page)
        self.assertEqual(page.count('class="item-check"'), 50)                         # every row ticked off
        self.assertLess(page.index('Invoice Document'), page.index('Order Checklist'))

        # The Invoice page outside dispatch keeps the document laid out in full.
        detail = self.client.get(reverse('invoice_detail', args=[invoice.pk])).content.decode()
        self.assertNotIn('<details', detail)

    def test_invoice_with_nothing_to_pick_opens_the_dropdown(self):
        self.login('wms_dispatcher')
        sync_invoices(client=FakeClient([ls_invoice(lines=[
            {'lineType': 'Account', 'lineObjectNumber': '12206', 'description': 'Trade promo', 'quantity': 1}])]))
        page = self.client.get(reverse('warehouse_dispatch_detail', args=[Invoice.objects.get().pk]))
        self.assertContains(page, '<details class="card ls-doc" style="margin-bottom:16px" open>')

    def test_invoice_imported_before_lines_were_stored_still_renders(self):
        self.login('wms_dispatcher')
        sync_invoices(client=FakeClient([ls_invoice()]))
        LsCentralInvoice.objects.update(lines=[])
        invoice = Invoice.objects.get()
        for name in ('warehouse_dispatch_detail', 'invoice_detail'):
            resp = self.client.get(reverse(name, args=[invoice.pk]))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'Invoice Document')


class FakeLedgers:
    """The three ledgers for one POS sale, one refund and one back-office invoice."""

    def web_service(self, name, params=None):
        def cle(number, kind, amount):
            return {'Document_No': number, 'Document_Type': kind, 'Amount_LCY': amount,
                    'Customer_No': 'CL1', 'Customer_Name': 'Apia Mini Mart', 'Due_Date': '2026-11-20'}

        def value(entry, number, item, qty, amount):
            return {'Entry_No': entry or 999, 'Item_Ledger_Entry_No': entry, 'Document_No': number,
                    'Item_No': item, 'Item_Description': f'{item} description',
                    'Invoiced_Quantity': qty, 'Sales_Amount_Actual': amount}

        if name == 'Cust_LedgerEntries':
            return [cle('HDQ-HDQ02-14375', 'Invoice', 115), cle('HDQ-HDQ02-14375', 'Payment', -115),
                    cle('SAV-SAV01-200', 'Invoice', 23),
                    cle('SAV-SAV01-201', 'Credit Memo', -23),
                    cle('106230', 'Invoice', 50)]
        return [value(1, 'HDQ-HDQ02-14375', 'AL1', -48, 90),
                value(1, 'HDQ-HDQ02-14375', 'AL1', 0, 0),       # cost adjustment
                value(0, 'HDQ-HDQ02-14375', 'DELIVERY', -1, 10),
                value(2, 'SAV-SAV01-200', 'AL2', -10, 20)]

    def analytics(self, name, params=None):
        return [{'EntryNo': 1, 'UnitOfMeasureCode': 'CASE24', 'QtyPerUnitOfMeasure': 24},
                {'EntryNo': 2, 'UnitOfMeasureCode': 'EACH', 'QtyPerUnitOfMeasure': 1}]


class PosTests(TestCase):
    def docs(self, stores=None):
        from .pos import pos_invoices
        return pos_invoices(FakeLedgers(), timezone.localdate(), stores)

    def test_only_pos_invoices_are_returned(self):
        self.assertEqual([d['number'] for d in self.docs()], ['HDQ-HDQ02-14375', 'SAV-SAV01-200'])
        self.assertEqual([d['number'] for d in self.docs(['sav'])], ['SAV-SAV01-200'])

    def test_invoice_is_rebuilt_from_the_ledgers(self):
        from .pos import save_invoices
        self.assertEqual(save_invoices(self.docs()), 2)
        paid = Invoice.objects.get(invoice_number='HDQ-HDQ02-14375')
        self.assertEqual((paid.status, paid.payment_method, paid.total_amount, paid.tax_amount),
                         ('paid', 'cash', Decimal('115'), Decimal('15')))
        item = paid.items.get()     # the charge is not picked
        self.assertEqual((item.product.sku, item.product.unit, item.quantity, item.unit_price),
                         ('AL1', 'case24', 2, Decimal('45')))
        unpaid = Invoice.objects.get(invoice_number='SAV-SAV01-200')
        self.assertEqual((unpaid.status, unpaid.payment_method), ('unpaid', 'credit'))

    def test_limit_imports_the_latest_sales_first(self):
        from .pos import save_invoices
        self.assertEqual(save_invoices(self.docs(), limit=1), 1)
        self.assertEqual(Invoice.objects.get().invoice_number, 'HDQ-HDQ02-14375')
        self.assertEqual(save_invoices(self.docs(), limit=1), 1)

    def test_repeat_import_adds_nothing(self):
        from .pos import save_invoices
        save_invoices(self.docs())
        self.assertEqual(save_invoices(self.docs()), 0)
        self.assertEqual(Invoice.objects.count(), 2)

    @override_settings(**KEYS)
    def test_command_only_previews_without_save(self):
        from io import StringIO

        from django.core.management import call_command
        out = StringIO()
        today = timezone.localdate().isoformat()
        with mock.patch.object(LsCentralClient, 'from_settings', return_value=FakeLedgers()):
            call_command('import_pos_invoices', '--from', today, '--to', today, stdout=out)
        self.assertIn('Preview only', out.getvalue())
        self.assertFalse(Invoice.objects.exists())

    def test_pos_numbers_do_not_disturb_the_back_office_sync(self):
        from .pos import save_invoices
        save_invoices(self.docs())
        run = sync_invoices(client=FakeClient([ls_invoice(number='106231')]))
        self.assertTrue(run.ok)
        self.assertEqual(run.imported, 1)

    def test_older_than_five_days_is_refused(self):
        from django.core.management import CommandError, call_command
        too_old = (timezone.localdate() - timezone.timedelta(days=6)).isoformat()
        with self.assertRaisesMessage(CommandError, 'Only the past 5 days'):
            call_command('import_pos_invoices', '--from', too_old)
        self.assertFalse(Invoice.objects.exists())


class StoresAndBackOffice(FakeClient, FakeLedgers):
    """LS Central with back-office invoices and the ledgers. The stores' sales are posted for
    `posted_days` (days before today; 0 is today). Counts the ledger calls."""

    def __init__(self, docs=(), fail=False, posted_days=(0,)):
        super().__init__(list(docs))
        self.ledger_calls, self.fail, self.posted_days = [], fail, posted_days

    def asked_days(self):
        today = timezone.localdate()
        return [(today - timezone.datetime.strptime(f.split(' eq ')[1].split(' ')[0], '%Y-%m-%d').date()).days
                for name, f in self.ledger_calls if name == 'Cust_LedgerEntries' and 'Document_Type' in f]

    def web_service(self, name, params=None):
        if self.fail:
            raise LsCentralError('The app has no permission to read this data (403)')
        where = (params or {}).get('$filter', '')
        self.ledger_calls.append((name, where))
        posted = {(timezone.localdate() - timezone.timedelta(days=n)).isoformat() for n in self.posted_days}
        if not any(day in where for day in posted):
            return []
        rows = super().web_service(name, params)
        if "Document_Type eq 'Invoice'" in where:
            rows = [r for r in rows if r['Document_Type'] == 'Invoice']
        return rows


@override_settings(**KEYS, LS_CENTRAL_IMPORT_POS=True, LS_CENTRAL_POS_MINUTES=30, LS_CENTRAL_SYNC_DAYS=0)
class AutoPosTests(TestCase):
    def test_sync_imports_store_sales_with_back_office_invoices(self):
        run = sync_invoices(client=StoresAndBackOffice([ls_invoice(number='106231')]))
        self.assertTrue(run.ok, run.message)
        self.assertEqual(run.imported, 3)
        self.assertIn('3 new invoices imported (2 from the store tills)', run.message)
        self.assertEqual(sorted(Invoice.objects.values_list('invoice_number', flat=True)),
                         ['106231', 'HDQ-HDQ02-14375', 'SAV-SAV01-200'])

    def test_back_office_invoices_of_today_only(self):
        yesterday = (timezone.localdate() - timezone.timedelta(days=1)).isoformat()
        sync_invoices(client=StoresAndBackOffice([ls_invoice(number='106231'),
                                                  ls_invoice(number='106230', invoiceDate=yesterday)],
                                                 posted_days=()))
        self.assertEqual(list(Invoice.objects.values_list('invoice_number', flat=True)), ['106231'])

    def test_store_sales_of_the_newest_posted_day_only(self):
        client = StoresAndBackOffice(posted_days=(1, 2))      # yesterday's and older sales are posted
        sync_invoices(client=client, force_pos=True)
        self.assertEqual(client.asked_days(), [0, 1])         # stops at yesterday: today's batch
        self.assertEqual(Invoice.objects.count(), 2)

    def test_on_monday_saturdays_sales_are_found(self):
        client = StoresAndBackOffice(posted_days=(2, 3))
        sync_invoices(client=client, force_pos=True)
        self.assertEqual(client.asked_days(), [0, 1, 2])
        self.assertEqual(Invoice.objects.count(), 2)

    def test_looks_back_three_days_at_most(self):
        client = StoresAndBackOffice(posted_days=(4, 5))
        sync_invoices(client=client, force_pos=True)
        self.assertEqual(client.asked_days(), [0, 1, 2, 3])
        self.assertFalse(Invoice.objects.exists())

    def test_light_check_first_full_ledgers_only_when_something_is_new(self):
        client = StoresAndBackOffice()
        sync_invoices(client=client, force_pos=True)
        self.assertEqual([n for n, _ in client.ledger_calls].count('ValueEntries'), 1)
        client.ledger_calls.clear()
        sync_invoices(client=client, force_pos=True)
        self.assertEqual([n for n, _ in client.ledger_calls], ['Cust_LedgerEntries'])
        self.assertEqual(Invoice.objects.count(), 2)

    def test_automatic_sync_checks_the_stores_every_30_minutes(self):
        client = StoresAndBackOffice()
        sync_invoices(client=client)
        self.assertTrue(client.ledger_calls)
        client.ledger_calls.clear()
        sync_invoices(client=client)                      # 10 minutes later
        self.assertEqual(client.ledger_calls, [])
        sync_invoices(client=client, force_pos=True)      # Sync now
        self.assertTrue(client.ledger_calls)

    def test_ledger_errors_do_not_stop_the_back_office_import(self):
        run = sync_invoices(client=StoresAndBackOffice([ls_invoice(number='106231')], fail=True))
        self.assertTrue(run.ok)
        self.assertEqual(run.imported, 1)
        self.assertIn('Store (POS) invoices: The app has no permission', run.message)

    @override_settings(LS_CENTRAL_IMPORT_POS=False)
    def test_can_be_turned_off(self):
        client = StoresAndBackOffice()
        sync_invoices(client=client, force_pos=True)
        self.assertEqual(client.ledger_calls, [])

    def test_sync_now_button_checks_the_stores(self):
        self.client.force_login(User.objects.create_superuser('boss', password='pw'))
        with mock.patch('ls_central.views.sync_invoices') as sync:
            sync.return_value = mock.Mock(ok=True, message='done')
            self.client.post(reverse('ls_central:sync'))
        self.assertTrue(sync.call_args.kwargs['force_pos'])
        self.assertTrue(sync.call_args.kwargs['everything'])


@override_settings(**KEYS, LS_CENTRAL_IMPORT_POS=True, LS_CENTRAL_POS_MINUTES=30, LS_CENTRAL_SYNC_DAYS=0)
class OneSyncAtATimeTests(TestCase):
    def test_with_a_shared_lock_a_run_cut_short_by_a_restart_does_not_block(self):
        from . import sync as sync_module
        from .models import LsCentralSync

        class FakeFcntl:        # the Linux file lock, held by another worker when `busy`
            LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8
            busy = False

            def flock(self, f, op):
                if op & self.LOCK_EX and self.busy:
                    raise BlockingIOError

        fake = FakeFcntl()
        dead = LsCentralSync.objects.create()       # its process was stopped part-way, a minute ago
        with mock.patch.object(sync_module, 'fcntl', fake):
            fake.busy = True
            self.assertTrue(sync_module.sync_running())
            self.assertIsNone(sync_invoices(client=StoresAndBackOffice([ls_invoice()])))
            fake.busy = False
            self.assertFalse(sync_module.sync_running())
            run = sync_invoices(client=StoresAndBackOffice([ls_invoice()]))
        self.assertTrue(run.ok, run.message)
        dead.refresh_from_db()
        self.assertEqual((dead.ok, dead.message), (False, sync_module.INTERRUPTED))
        self.assertIsNotNone(dead.finished_at)

    def test_syncs_older_than_a_week_are_deleted(self):
        from .models import LsCentralSync
        old = LsCentralSync.objects.create(ok=True, message='last week')
        LsCentralSync.objects.filter(pk=old.pk).update(started_at=timezone.now() - timezone.timedelta(days=8))
        recent = LsCentralSync.objects.create(ok=True, message='yesterday')
        LsCentralSync.objects.filter(pk=recent.pk).update(started_at=timezone.now() - timezone.timedelta(days=1))
        run = sync_invoices(client=StoresAndBackOffice([ls_invoice()]))
        self.assertEqual(set(LsCentralSync.objects.values_list('pk', flat=True)), {recent.pk, run.pk})

    def test_a_second_sync_waits_for_the_first(self):
        from . import sync as sync_module
        with sync_module._running:      # a sync is running in this process
            self.assertIsNone(sync_invoices(client=StoresAndBackOffice([ls_invoice()])))
        self.assertFalse(Invoice.objects.exists())
        self.assertIsNotNone(sync_invoices(client=StoresAndBackOffice([ls_invoice()])))

    def test_an_unfinished_run_elsewhere_blocks_until_it_is_stale(self):
        from .models import LsCentralSync
        other = LsCentralSync.objects.create()      # another server process, still importing
        self.assertIsNone(sync_invoices(client=StoresAndBackOffice([ls_invoice()])))
        LsCentralSync.objects.filter(pk=other.pk).update(started_at=timezone.now() - timezone.timedelta(minutes=20))
        self.assertTrue(sync_invoices(client=StoresAndBackOffice([ls_invoice()])).ok)

    def test_a_busy_database_is_retried(self):
        from django.db import OperationalError
        from . import sync as sync_module
        real, calls = sync_module.import_invoice, []

        def locked_once(doc, matcher=None):
            calls.append(doc['number'])
            if len(calls) == 1:
                raise OperationalError('database is locked')
            return real(doc, matcher)
        with mock.patch.object(sync_module, 'import_invoice', locked_once), mock.patch.object(sync_module.time, 'sleep'):
            run = sync_invoices(client=StoresAndBackOffice([ls_invoice()], posted_days=()))
        self.assertTrue(run.ok, run.message)
        self.assertEqual(run.imported, 1)
        self.assertEqual(len(calls), 2)

    def test_a_database_that_stays_busy_stops_the_sync_cleanly(self):
        from django.db import OperationalError
        from . import sync as sync_module
        with mock.patch.object(sync_module, 'import_invoice', side_effect=OperationalError('database is locked')), \
                mock.patch.object(sync_module.time, 'sleep'):
            run = sync_invoices(client=StoresAndBackOffice([ls_invoice()], posted_days=()))
        self.assertFalse(run.ok)
        self.assertIn('the rest are imported on the next sync', run.message)
        self.assertIsNotNone(run.finished_at)

    def test_sync_now_while_a_sync_runs(self):
        from .models import LsCentralSync
        LsCentralSync.objects.create()
        self.client.force_login(User.objects.create_superuser('boss', password='pw'))
        with mock.patch('ls_central.views.sync_invoices') as sync:
            resp = self.client.post(reverse('ls_central:sync'), follow=True)
        sync.assert_not_called()
        self.assertContains(resp, 'a sync is already running')

    def test_matching_a_line_needs_no_database_query(self):
        Product.objects.create(sku='AL1', name='Rice 10kg', unit='bag', unit_price=Decimal('30'), barcode='999')
        matcher = ProductMatcher()
        matcher.match('x', 'nothing')       # reads the catalogue once
        with self.assertNumQueries(0):
            self.assertEqual(matcher.match('al1').sku, 'AL1')
            self.assertEqual(matcher.match('999').sku, 'AL1')
            self.assertEqual(matcher.match('', 'RICE  10KG').sku, 'AL1')


@override_settings(**KEYS)
class SiteFilterTests(TestCase):
    def setUp(self):
        user = User.objects.create_user('dispatcher', password='pw')
        UserProfile.objects.update_or_create(user=user, defaults={'role': 'admin'})
        self.client.login(username='dispatcher', password='pw')
        for site in ('HDQ', 'SAV', 'TAU', 'VAI', 'CRP', ''):
            for state in ('pending', 'dispatched'):
                invoice = Invoice.objects.create(invoice_number=f'{site or "BLANK"}-{state}', dispatch_status=state,
                                                 site=site)
                LsCentralInvoice.objects.create(invoice=invoice, ls_id=invoice.invoice_number,
                                                ls_number=invoice.invoice_number)
        Invoice.objects.create(invoice_number='UPLOAD-pending', dispatch_status='pending')

    def listed(self, query='', key='pending'):
        page = self.client.get(reverse('warehouse_dispatch_list') + query)
        return sorted(i.invoice_number.rsplit('-', 1)[0] for i in page.context[key])

    def test_each_site(self):
        for site in ('HDQ', 'SAV', 'TAU', 'VAI'):
            self.assertEqual(self.listed(f'?site={site}'), [site])
            self.assertEqual(self.listed(f'?site={site}', 'dispatch_log'), [site])

    def test_several_sites_together(self):
        self.assertEqual(self.listed('?site=&site=HDQ&site=VAI'), ['HDQ', 'VAI'])

    def test_other_catches_unknown_blank_and_uploaded(self):
        self.assertEqual(self.listed('?site=OTHER'), ['BLANK', 'CRP', 'UPLOAD'])
        self.assertEqual(self.listed('?site=OTHER&site=TAU'), ['BLANK', 'CRP', 'TAU', 'UPLOAD'])

    def test_choice_is_remembered_until_all_sites(self):
        self.listed('?site=SAV')
        self.assertEqual(self.listed(), ['SAV'])
        self.assertEqual(len(self.listed('?site=')), 7)
        self.assertEqual(len(self.listed()), 7)

    def test_totals_do_not_shrink_with_the_filter(self):
        options = self.client.get(reverse('warehouse_dispatch_list') + '?site=SAV').context['site_options']
        self.assertEqual([(o['code'], o['pending'], o['dispatched']) for o in options],
                         [('HDQ', 1, 1), ('SAV', 1, 1), ('TAU', 1, 1), ('VAI', 1, 1), ('OTHER', 3, 2)])

    def test_export_follows_the_filter(self):
        body = self.client.get(reverse('warehouse_dispatch_export') + '?site=TAU').content.decode()
        self.assertIn('TAU-dispatched', body)
        self.assertNotIn('HDQ-dispatched', body)

    def test_imports_and_syncs_set_the_site(self):
        doc = ls_invoice(number='106231', shortcutDimension1Code='')
        sync_invoices(client=FakeClient([doc]))
        record = LsCentralInvoice.objects.get(ls_number='106231')
        self.assertEqual(record.invoice.site, '')
        sync_invoices(client=FakeClient([dict(doc, shortcutDimension1Code='SAV')]))    # known: filled in
        record.refresh_from_db()
        self.assertEqual(record.invoice.site, 'SAV')
        sync_invoices(client=FakeClient([ls_invoice(number='106232', shortcutDimension1Code='HDQ')]))
        self.assertEqual(Invoice.objects.get(invoice_number='106232').site, 'HDQ')

    def test_pos_import_sets_the_site(self):
        from .pos import pos_invoices, save_invoices
        save_invoices(pos_invoices(FakeLedgers(), timezone.localdate()))
        self.assertEqual(Invoice.objects.get(invoice_number='SAV-SAV01-200').site, 'SAV')


@override_settings(**KEYS)
class EmptyUserTests(TestCase):
    """LS Central invoices have no cashier, and deleting a user empties cashier and dispatched_by."""

    def test_pages_survive_empty_users(self):
        user = User.objects.create_user('storeman', password='pw')
        UserProfile.objects.update_or_create(user=user, defaults={'role': 'warehouse', 'sites': 'HDQ'})
        self.client.login(username='storeman', password='pw')
        sync_invoices(client=FakeClient([ls_invoice()]))
        Invoice.objects.create(invoice_number='NO-CASHIER', dispatch_status='pending', site='HDQ')
        gone = Invoice.objects.create(invoice_number='NO-DISPATCHER', site='HDQ', dispatch_status='dispatched',
                                      dispatched_at=timezone.now())
        for url in (reverse('dashboard'), reverse('warehouse_dispatch_list'),
                    reverse('warehouse_dispatch_detail', args=[gone.pk]), reverse('invoice_detail', args=[gone.pk])):
            self.assertEqual(self.client.get(url).status_code, 200, url)


class DispatchPagingTests(TestCase):
    def setUp(self):
        user = User.objects.create_user('lead', password='pw')
        UserProfile.objects.update_or_create(user=user, defaults={'role': 'warehouse', 'sites': 'HDQ'})
        self.client.login(username='lead', password='pw')
        now = timezone.now()
        for n in range(65):
            Invoice.objects.create(invoice_number=f'P{n:03}', site='HDQ', customer_name=f'Shop {n}',
                                   created_at=now - timezone.timedelta(minutes=n))
            Invoice.objects.create(invoice_number=f'D{n:03}', site='HDQ', dispatch_status='dispatched',
                                   truck_plate=f'T{n}', dispatched_at=now - timezone.timedelta(days=n))
        Invoice.objects.create(invoice_number='SAV-ONLY', site='SAV')

    def get(self, query=''):
        return self.client.get(reverse('warehouse_dispatch_list') + query)

    def numbers(self, page, key):
        return [i.invoice_number for i in page.context[key]]

    def test_thirty_per_page_on_both_tabs(self):
        page = self.get()
        self.assertEqual(self.numbers(page, 'pending_page'), [f'P{n:03}' for n in range(30)])
        self.assertEqual(len(self.numbers(page, 'log_page')), 30)
        self.assertContains(page, '1–30 of 65')
        self.assertContains(page, '65 pending')
        last = self.get('?page=3&log_page=3')
        self.assertEqual(self.numbers(last, 'pending_page'), [f'P{n:03}' for n in range(60, 65)])
        self.assertEqual(self.numbers(last, 'log_page'), [f'D{n:03}' for n in range(60, 65)])

    def test_pages_cover_every_invoice_once(self):
        seen = []
        for number in (1, 2, 3):
            seen += self.numbers(self.get(f'?page={number}'), 'pending_page')
        self.assertEqual(sorted(seen), [f'P{n:03}' for n in range(65)])

    def test_bad_page_numbers_are_safe(self):
        self.assertEqual(self.numbers(self.get('?page=99'), 'pending_page')[-1], 'P064')
        self.assertEqual(self.numbers(self.get('?page=abc'), 'pending_page')[0], 'P000')

    def test_search_finds_invoices_on_other_pages(self):
        page = self.get('?q=shop 61')
        self.assertEqual(self.numbers(page, 'pending_page'), ['P061'])
        self.assertContains(page, '1 pending')
        log = self.get('?tab=log&lq=T64')
        self.assertEqual(self.numbers(log, 'log_page'), ['D064'])

    def test_dates_filter_the_log(self):
        today = timezone.localdate()
        log = self.get(f'?tab=log&from={today - timezone.timedelta(days=2)}&to={today}')
        self.assertEqual(self.numbers(log, 'log_page'), ['D000', 'D001', 'D002'])

    def test_page_links_keep_searches_tab_and_other_page(self):
        body = self.get('?q=shop&page=2&log_page=2&tab=log&lq=T').content.decode()
        self.assertIn('href="?q=shop&amp;log_page=2&amp;lq=T&page=3"', body)
        self.assertIn('href="?q=shop&amp;page=2&amp;tab=log&amp;lq=T&log_page=3"', body)

    def test_paging_never_shows_another_site(self):
        for number in (1, 2, 3, 4):
            self.assertNotIn('SAV-ONLY', self.numbers(self.get(f'?page={number}&site=SAV'), 'pending_page'))

    def test_query_count_does_not_grow_with_invoices(self):
        self.get()
        with self.assertNumQueries(self._queries()):
            self.get('?page=2')

    def _queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            self.get('?page=1')
        return len(ctx)

    def test_export_still_matches_the_log_search(self):
        body = self.client.get(reverse('warehouse_dispatch_export') + '?q=T64').content.decode()
        self.assertIn('D064', body)
        self.assertNotIn('D063', body)


class FakeTills:
    """LS Central with today's till transactions: a sale on account, a cash sale, a voided sale and a
    refund on HDQ07. Amounts and quantities are negative for sales, as in LS Central."""

    def __init__(self):
        self.calls = []

    def header(self, no, receipt, gross, to_account=0, status='_x0020_', customer='CL1000035', refund=False):
        return {'StoreNo': 'HDQ', 'PosTerminalNo': 'HDQ07', 'TransactionNo': no,
                'ReceiptNo': f'00000HDQ07{receipt:09d}', 'TransactionType': 'Sales', 'EntryStatus': status,
                'Date': timezone.localdate().isoformat(), 'Time': f'15:{no % 60:02d}:14.337',
                'CustomerNo': customer, 'GrossAmount': gross,
                'AmountToAccount': to_account, 'SaleIsReturnSale': refund}

    def analytics(self, name, params=None):
        self.calls.append(name)
        where = (params or {}).get('$filter', '')
        if name == 'lscTransactionHeaders':
            rows = [self.header(4769, 8830, -335.65),
                    self.header(4770, 8831, -115, to_account=115, customer='CL1001660'),
                    self.header(4771, 8832, 0, status='Voided'),
                    self.header(4772, 8833, 50, refund=True)]
            if 'TransactionNo ge' in where:     # receipt numbers of ledger-imported invoices
                low = int(where.split('TransactionNo ge ')[1].split(' ')[0])
                high = int(where.split('TransactionNo le ')[1].split(' ')[0])
                rows = [r for r in rows if low <= r['TransactionNo'] <= high]
            return rows
        if name == 'lscTransSalesEntries':
            return [
                {'POSTerminalNo': 'HDQ07', 'TransactionNo': 4769, 'LineNo': 10000, 'ItemNo': 'AL2032',
                 'Quantity': -20, 'UnitOfMeasure': '20KGBAG', 'UOMQuantity': -1, 'NetAmount': -63.87},
                {'POSTerminalNo': 'HDQ07', 'TransactionNo': 4769, 'LineNo': 20000, 'ItemNo': 'AL0112',
                 'Quantity': -1, 'UnitOfMeasure': 'CASE', 'UOMQuantity': 0, 'NetAmount': -228},
                {'POSTerminalNo': 'HDQ07', 'TransactionNo': 4770, 'LineNo': 10000, 'ItemNo': 'AL0112',
                 'Quantity': -0.5, 'UnitOfMeasure': 'CASE', 'UOMQuantity': 0, 'NetAmount': -100},
            ]
        return []

    def web_service(self, name, params=None):
        return []       # no statements posted yet

    def catalogue_items(self, where=None):
        return [{'No': 'AL2032', 'Description': 'Nz Carrots 20Kg'},
                {'No': 'AL0112', 'Description': 'Anchor Whipping Cream 12*1L'}]

    def customer_names(self, numbers):
        return {'CL1000035': 'HQ CASH CUSTOMER', 'CL1001660': 'LAVA HOTEL APIA'}


class TillsAndBackOffice(FakeTills, FakeClient):
    def __init__(self):
        FakeClient.__init__(self, [])
        FakeTills.__init__(self)


@override_settings(**KEYS, LS_CENTRAL_IMPORT_POS=True, LS_CENTRAL_POS_MINUTES=30, LS_CENTRAL_SYNC_DAYS=0)
class TillTests(TestCase):
    def sync(self, client=None):
        from .tills import sync_tills
        return sync_tills(client or FakeTills())

    def test_receipt_number_is_the_number_printed_on_the_receipt(self):
        from .tills import receipt_number
        self.assertEqual(receipt_number('00000HDQ07000008830', 'HDQ07'), '8830')
        self.assertEqual(receipt_number('00000SAV01000000001', 'SAV01'), '1')

    def test_todays_sales_come_in_before_the_statement_is_posted(self):
        self.assertEqual(self.sync(), 2)       # not the voided sale or the refund
        cash = Invoice.objects.get(invoice_number='HDQ-HDQ07-4769')
        self.assertEqual((cash.customer_name, cash.status, cash.payment_method, cash.total_amount, cash.tax_amount,
                          cash.site, cash.dispatch_status),
                         ('HQ CASH CUSTOMER', 'paid', 'cash', Decimal('335.65'), Decimal('43.78'), 'HDQ', 'pending'))
        self.assertEqual(cash.ls_central.receipt_no, '8830')
        # The unit sold (one 20 kg bag), not the base unit (20 × 1 kg).
        self.assertEqual(sorted((i.product.name, i.product.unit, i.quantity) for i in cash.items.all()),
                         [('Anchor Whipping Cream 12*1L', 'case', 1), ('Nz Carrots 20Kg', '20kgbag', 1)])
        account = Invoice.objects.get(invoice_number='HDQ-HDQ07-4770')
        self.assertEqual((account.customer_name, account.status, account.payment_method),
                         ('LAVA HOTEL APIA', 'unpaid', 'credit'))

    def test_repeat_sync_and_next_mornings_ledger_add_nothing(self):
        from .pos import save_invoices
        self.sync()
        client = FakeTills()
        self.assertEqual(self.sync(client), 0)
        self.assertNotIn('lscTransSalesEntries', client.calls)     # lines are read for new sales only
        posted = {'id': 'POS:HDQ-HDQ07-4769', 'number': 'HDQ-HDQ07-4769', 'status': 'Paid'}
        self.assertEqual(save_invoices([posted]), 0)
        self.assertEqual(Invoice.objects.count(), 2)

    def test_runs_with_every_sync(self):
        run = sync_invoices(client=TillsAndBackOffice())
        self.assertTrue(run.ok, run.message)
        self.assertIn('2 new invoices imported (2 from the store tills)', run.message)

    @override_settings(LS_CENTRAL_IMPORT_BATCH=1)
    def test_automatic_sync_takes_a_batch_and_sync_now_takes_every_sale(self):
        self.assertEqual(self.sync(), 1)
        from .tills import sync_tills
        self.assertEqual(sync_tills(FakeTills(), limit=0), 1)      # the other sale of the day
        self.assertEqual(Invoice.objects.count(), 2)

    def test_latest_sale_comes_first_whichever_till_rang_it_up(self):
        """VAI03 counts far higher than HDQ08, but HDQ08's sale is the later one, so it goes first."""
        class TwoTills(FakeTills):
            def analytics(self, name, params=None):
                if name == 'lscTransactionHeaders':
                    early = {**self.header(26988, 9001, -50), 'StoreNo': 'VAI', 'PosTerminalNo': 'VAI03',
                             'ReceiptNo': '00000VAI03000009001', 'Time': '11:05:00'}
                    late = {**self.header(9089, 13350, -763.12), 'StoreNo': 'HDQ', 'PosTerminalNo': 'HDQ08',
                            'ReceiptNo': '00000HDQ08000013350', 'Time': '15:30:14.337'}
                    return [early, late]
                return []

        from .pos import save_invoices
        from .tills import till_sales
        docs = till_sales(TwoTills(), timezone.localdate(), limit=1)
        self.assertEqual([d['number'] for d in docs], ['HDQ-HDQ08-9089'])
        docs = till_sales(TwoTills(), timezone.localdate())
        self.assertEqual(save_invoices(docs, limit=1), 1)
        self.assertEqual(Invoice.objects.get().invoice_number, 'HDQ-HDQ08-9089')

    def sold_at(self, number):
        return timezone.localtime(Invoice.objects.get(invoice_number=number).created_at).strftime('%H:%M:%S')

    def test_invoice_shows_the_time_it_was_rung_up_not_imported(self):
        self.sync()
        self.assertEqual(self.sold_at('HDQ-HDQ07-4769'), '15:29:14')     # 4769 % 60 = 29

    def test_ledger_imported_and_older_invoices_get_the_time_of_sale(self):
        from .pos import save_invoices
        from .tills import fill_receipt_numbers, fix_sale_times
        save_invoices([{'id': 'POS:HDQ-HDQ07-4770', 'number': 'HDQ-HDQ07-4770', 'status': 'Paid',
                        'invoiceDate': timezone.localdate().isoformat(), 'shortcutDimension1Code': 'HDQ'},
                       {'id': 'POS:HDQ-HDQ07-4769', 'number': 'HDQ-HDQ07-4769', 'status': 'Paid',
                        'invoiceDate': timezone.localdate().isoformat(), 'shortcutDimension1Code': 'HDQ',
                        'receiptNo': '8830'}])
        fill_receipt_numbers(FakeTills())
        self.assertEqual(self.sold_at('HDQ-HDQ07-4770'), '15:30:14')
        self.assertEqual(fix_sale_times(FakeTills(), days=0), 1)           # 4769 had a receipt no. already
        self.assertEqual(self.sold_at('HDQ-HDQ07-4769'), '15:29:14')
        self.assertEqual(fix_sale_times(FakeTills(), days=0), 0)

    @override_settings(LS_CENTRAL_IMPORT_POS=False)
    def test_turned_off_with_the_store_sales(self):
        self.assertEqual(self.sync(), 0)
        self.assertFalse(Invoice.objects.exists())

    def test_ledger_imported_till_invoices_get_their_receipt_numbers(self):
        from .pos import save_invoices
        from .tills import fill_receipt_numbers
        save_invoices([{'id': 'POS:HDQ-HDQ07-4770', 'number': 'HDQ-HDQ07-4770', 'status': 'Paid',
                        'invoiceDate': timezone.localdate().isoformat(), 'shortcutDimension1Code': 'HDQ'}])
        self.assertEqual(fill_receipt_numbers(FakeTills()), 1)
        self.assertEqual(LsCentralInvoice.objects.get().receipt_no, '8831')
        self.assertEqual(fill_receipt_numbers(FakeTills()), 0)

    def test_dispatchers_find_a_sale_by_its_receipt_number(self):
        self.sync()
        user = User.objects.create_user('disp', password='pw')
        UserProfile.objects.update_or_create(user=user, defaults={'role': 'wms_dispatcher', 'sites': 'HDQ'})
        self.client.force_login(user)
        resp = self.client.get(reverse('warehouse_dispatch_list') + '?q=8830&when=all')
        self.assertContains(resp, 'HDQ-HDQ07-4769')
        self.assertContains(resp, 'Receipt 8830')
        self.assertNotContains(resp, 'HDQ-HDQ07-4770')


class FakeTillFeed(FakeTills):
    """The tills as the live watch sees them: each transaction carries LS Central's ReplicationCounter."""

    def __init__(self, counters=None, extra=()):
        super().__init__()
        self.counters = counters or {4769: 101, 4770: 102, 4771: 103, 4772: 104}
        self.extra = list(extra)

    def analytics(self, name, params=None):
        if name == 'lscTransactionHeaders' and 'ReplicationCounter' in (params or {}).get('$filter', ''):
            after = int(params['$filter'].split('ReplicationCounter gt ')[1])
            rows = [{**r, 'ReplicationCounter': self.counters[r['TransactionNo']]}
                    for r in super().analytics(name, {}) if r['TransactionNo'] in self.counters] + self.extra
            return [r for r in rows if r['ReplicationCounter'] > after]
        return super().analytics(name, params)


@override_settings(**KEYS, LS_CENTRAL_IMPORT_POS=True, LS_CENTRAL_WATCH_SECONDS=10)
class LiveWatchTests(TestCase):
    def test_a_new_till_sale_is_imported_on_the_next_check(self):
        from .watch import check
        counter, added = check(FakeTillFeed(), 100)
        self.assertEqual((counter, added), (104, 2))    # not the voided sale or the refund
        self.assertTrue(Invoice.objects.filter(invoice_number='HDQ-HDQ07-4769').exists())

    def test_nothing_new_costs_one_small_query(self):
        from .watch import check
        client = FakeTillFeed()
        self.assertEqual(check(client, 104), (104, 0))
        self.assertEqual(client.calls, ['lscTransactionHeaders'])

    def test_a_sale_changed_later_is_not_imported_twice(self):
        from .watch import check
        check(FakeTillFeed(), 100)
        client = FakeTillFeed(counters={4769: 250})     # e.g. its statement was posted
        self.assertEqual(check(client, 104), (250, 0))
        self.assertNotIn('lscTransSalesEntries', client.calls)
        self.assertEqual(Invoice.objects.count(), 2)

    def test_old_sales_are_left_to_the_posted_statements(self):
        from .watch import check
        old = {**FakeTills().header(5000, 9000, -20), 'ReplicationCounter': 300,
               'Date': (timezone.localdate() - timezone.timedelta(days=3)).isoformat()}
        self.assertEqual(check(FakeTillFeed(counters={}, extra=[old]), 104), (300, 0))

    def test_dispatch_bar_says_when_the_tills_are_live(self):
        from . import watch
        user = User.objects.create_user('disp', password='pw')
        UserProfile.objects.update_or_create(user=user, defaults={'role': 'wms_dispatcher', 'sites': 'HDQ'})
        self.client.force_login(user)
        from .models import LsCentralSync
        LsCentralSync.objects.create(ok=True, finished_at=timezone.now(), message='OK.')
        with mock.patch.object(watch, 'is_live', return_value=True), \
             mock.patch('ls_central.templatetags.ls_central.is_live', return_value=True):
            body = self.client.get(reverse('warehouse_dispatch_list')).content.decode()
        self.assertIn('Tills live', body)
        self.assertIn('setInterval(check, 5000)', body)

    def test_live_means_checked_in_the_last_minute(self):
        from . import watch
        watch.HEARTBEAT.touch()
        now = watch.HEARTBEAT.stat().st_mtime
        self.assertTrue(watch.is_live(now + 30))
        self.assertFalse(watch.is_live(now + 120))
        with override_settings(LS_CENTRAL_WATCH_SECONDS=0):
            self.assertFalse(watch.is_live(now))


class LetterheadClient(FakeClient):
    """A client that can also read payment terms and the company information, like LS Central."""

    def payment_terms(self):
        return {'pt-14': 'Net 14 days'}

    def company_information(self):
        return {'displayName': 'Ah Liki Wholesale', 'addressLine1': 'Vaitele Industrial Estate',
                'country': 'WS', 'website': 'www.ahliki.ws', 'picture@odata.mediaReadLink': 'ignored'}


def full_invoice(**extra):
    """A back-office invoice with the header fields LS Central fills in for Ah Liki."""
    fields = dict(
        paymentTermsId='pt-14', billToName='Apia Mini Mart Ltd', billToCustomerNumber='C0042',
        billToAddressLine1='Beach Road', billToCity='Apia', billToCountry='WS',
        shipToName='Apia Mini Mart Vaitele', shipToContact='Sina', shipToAddressLine1='Main Road',
        shipToCity='Vaitele', shipToCountry='WS', externalDocumentNumber='PO-778',
        customerPurchaseOrderReference='REF-99', postingDate='2026-12-02', currencyCode='WST',
        totalAmountExcludingTax=200.0, remainingAmount=230.0, phoneNumber='685 22334',
        shortcutDimension2Code='MINIMART', orderId='00000000-0000-0000-0000-000000000000',
        lines=[{'lineType': 'Item', 'lineObjectNumber': 'RICE10', 'description': 'Rice 10kg', 'quantity': 4,
                'unitPrice': 50.0, 'discountPercent': 0, 'unitOfMeasureCode': 'BAG', 'taxPercent': 15,
                'shipmentDate': '2026-12-03', 'netAmount': 200.0}])
    fields.update(extra)
    return ls_invoice(**fields)


@override_settings(**KEYS)
class InvoiceDocumentTests(TestCase):
    def setUp(self):
        Product.objects.create(sku='RICE10', name='Rice 10kg', unit_price=Decimal('50'))
        user = User.objects.create_user('disp', password='pw')
        UserProfile.objects.update_or_create(user=user, defaults={'role': 'wms_dispatcher', 'sites': 'HDQ'})
        self.client.force_login(user)

    def test_every_header_field_is_kept_on_import(self):
        sync_invoices(client=LetterheadClient([full_invoice()]))
        record = LsCentralInvoice.objects.get()
        header = record.header
        self.assertEqual(header['billToAddressLine1'], 'Beach Road')
        self.assertEqual(header['externalDocumentNumber'], 'PO-778')
        self.assertEqual(header['shortcutDimension2Code'], 'MINIMART')
        self.assertEqual(header['paymentTerms'], 'Net 14 days')
        self.assertEqual(header['company'], {'displayName': 'Ah Liki Wholesale',
                                             'addressLine1': 'Vaitele Industrial Estate',
                                             'country': 'WS', 'website': 'www.ahliki.ws'})
        self.assertNotIn('orderId', header)              # empty GUIDs are left out
        self.assertNotIn('salesInvoiceLines', header)    # lines are kept separately
        self.assertEqual(record.invoice.payment_terms, 'Net 14 days')
        self.assertEqual((record.lines[0]['tax_percent'], record.lines[0]['shipment_date']), ('15', '2026-12-03'))

    def test_document_is_laid_out_like_the_ls_central_invoice(self):
        sync_invoices(client=LetterheadClient([full_invoice()]))
        invoice = Invoice.objects.get()
        page = self.client.get(reverse('invoice_detail', args=[invoice.pk])).content.decode()
        for text in ('Sales Invoice', 'Ah Liki Wholesale', 'Vaitele Industrial Estate', 'www.ahliki.ws',
                     'Bill-to', 'Apia Mini Mart Ltd', 'Beach Road', 'Apia', 'Samoa',
                     'Ship-to', 'Apia Mini Mart Vaitele', 'Attn: Sina', 'Main Road',
                     'Your Reference', 'PO-778', 'Customer PO No.', 'REF-99', 'Payment Terms', 'Net 14 days',
                     'Posting Date', '02 Dec 2026', 'Shipment Date', '03 Dec 2026', 'Customer Group', 'MINIMART',
                     'VAGST %', 'Subtotal excl. VAGST', 'SAT$200.00', 'VAGST 15%', 'Total incl. VAGST',
                     'SAT$230.00', 'Print invoice'):
            self.assertIn(text, page)
        self.assertNotIn('Currency', page)          # the local currency is not spelled out
        self.assertNotIn('Remaining Amount', page)  # nothing paid yet: same as the total

    def test_dispatch_page_shows_the_same_document(self):
        sync_invoices(client=LetterheadClient([full_invoice()]))
        page = self.client.get(reverse('warehouse_dispatch_detail', args=[Invoice.objects.get().pk]))
        self.assertContains(page, 'Apia Mini Mart Vaitele')
        self.assertContains(page, 'Net 14 days')

    def test_invoice_imported_before_headers_were_kept_is_filled_in_on_the_next_sync(self):
        sync_invoices(client=LetterheadClient([full_invoice()]))
        LsCentralInvoice.objects.update(header={})
        Invoice.objects.update(payment_terms='')
        sync_invoices(client=LetterheadClient([full_invoice()]))
        record = LsCentralInvoice.objects.get()
        self.assertEqual(record.header['shipToName'], 'Apia Mini Mart Vaitele')
        self.assertEqual(record.invoice.payment_terms, 'Net 14 days')

    def test_header_changes_in_ls_central_are_picked_up(self):
        sync_invoices(client=LetterheadClient([full_invoice()]))
        sync_invoices(client=LetterheadClient([full_invoice(remainingAmount=30.0, status='Open')]))
        self.assertEqual(LsCentralInvoice.objects.get().header['remainingAmount'], 30.0)
        page = self.client.get(reverse('invoice_detail', args=[Invoice.objects.get().pk]))
        self.assertContains(page, 'Remaining Amount')

    def test_letterhead_and_terms_are_asked_once_per_sync(self):
        class Counting(LetterheadClient):
            calls = 0

            def company_information(self):
                Counting.calls += 1
                return super().company_information()
        sync_invoices(client=Counting([full_invoice(number='SI-1'), full_invoice(number='SI-2')]))
        self.assertEqual(Counting.calls, 1)

    def test_refused_letterhead_does_not_stop_the_import(self):
        class Refusing(LetterheadClient):
            def company_information(self):
                raise LsCentralError('The app has no permission to read this data (403)')
        run = sync_invoices(client=Refusing([full_invoice()]))
        self.assertTrue(run.ok)
        self.assertNotIn('company', LsCentralInvoice.objects.get().header)
        page = self.client.get(reverse('invoice_detail', args=[Invoice.objects.get().pk]))
        self.assertContains(page, 'Ah Liki Wholesale')      # the default letterhead

    def test_store_sale_with_decimal_amounts_is_stored(self):
        from .pos import pos_invoices, save_invoices
        save_invoices(pos_invoices(FakeLedgers(), timezone.localdate()))
        header = LsCentralInvoice.objects.get(ls_number='HDQ-HDQ02-14375').header
        self.assertEqual(header['totalAmountIncludingTax'], '115')
        page = self.client.get(reverse('invoice_detail', args=[Invoice.objects.get(invoice_number='HDQ-HDQ02-14375').pk]))
        self.assertContains(page, 'Bill-to')
        self.assertNotContains(page, 'Ship-to')

    def test_fill_command_completes_older_invoices(self):
        from django.core.management import call_command
        from io import StringIO
        sync_invoices(client=LetterheadClient([full_invoice()]))
        LsCentralInvoice.objects.update(header={})

        class Lookup(LetterheadClient):
            def sales_invoices_where(self, where):     # "number eq 'SI-1001'" (or several, joined by or)
                wanted = {part.split(' eq ')[1].strip("'") for part in where.split(' or ')}
                return [d for d in self.docs if d['number'] in wanted]
        out = StringIO()
        with mock.patch('ls_central.management.commands.fill_ls_central_invoices.LsCentralClient.from_settings',
                        return_value=Lookup([full_invoice()])):
            call_command('fill_ls_central_invoices', stdout=out)
        self.assertIn('1 invoice filled in.', out.getvalue())
        self.assertEqual(LsCentralInvoice.objects.get().header['billToCity'], 'Apia')

    def test_fill_command_adds_missing_lines_without_touching_dispatched_items(self):
        from django.core.management import call_command
        from io import StringIO
        sync_invoices(client=LetterheadClient([full_invoice()]))
        LsCentralInvoice.objects.update(header={}, lines=[])
        Invoice.objects.update(dispatch_status='dispatched')
        items_before = list(Invoice.objects.get().items.values_list('pk', 'quantity'))

        class Lookup(LetterheadClient):
            def sales_invoices_where(self, where):
                wanted = {part.split(' eq ')[1].strip("'") for part in where.split(' or ')}
                return [d for d in self.docs if d['number'] in wanted]
        with mock.patch('ls_central.management.commands.fill_ls_central_invoices.LsCentralClient.from_settings',
                        return_value=Lookup([full_invoice()])):
            call_command('fill_ls_central_invoices', stdout=StringIO())
        record = LsCentralInvoice.objects.get()
        self.assertEqual([line['description'] for line in record.lines], ['Rice 10kg'])
        self.assertEqual(list(record.invoice.items.values_list('pk', 'quantity')), items_before)

    def test_placeholder_phone_and_repeated_po_number_are_left_out(self):
        sync_invoices(client=LetterheadClient([full_invoice(
            phoneNumber='(000) 000-0000', externalDocumentNumber='REF-5', customerPurchaseOrderReference='REF-5')]))
        page = self.client.get(reverse('invoice_detail', args=[Invoice.objects.get().pk])).content.decode()
        self.assertNotIn('Phone No.', page)
        self.assertNotIn('Customer PO No.', page)
        self.assertEqual(page.count('REF-5'), 1)

    def test_remaining_amount_shows_only_for_a_part_payment(self):
        sync_invoices(client=LetterheadClient([full_invoice(remainingAmount=0)]))
        page = self.client.get(reverse('invoice_detail', args=[Invoice.objects.get().pk]))
        self.assertNotContains(page, 'Remaining Amount')     # LS Central reports 0 on open invoices too
