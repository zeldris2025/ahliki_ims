from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import DispatchReturn, Invoice, InvoiceItem, Product, StockMovement
from .tests_site_access import staff


@override_settings(LS_CENTRAL_TENANT_ID='')     # never call LS Central from a test
class DispatchReturnTests(TestCase):
    def setUp(self):
        self.product = Product.objects.create(sku='RICE', name='Rice', unit_price=5)
        StockMovement.objects.create(product=self.product, movement_type='in', quantity=10)
        self.invoice = Invoice.objects.create(invoice_number='INV-1', site='HDQ', total_amount=23,
                                              dispatch_status='dispatched', dispatched_at=timezone.now())
        self.item = InvoiceItem.objects.create(invoice=self.invoice, product=self.product, quantity=4, unit_price=5)
        StockMovement.objects.create(product=self.product, movement_type='out', quantity=-4, reference='INV-1')
        self.user = staff('dispatcher', 'wms_dispatcher', 'HDQ')
        self.client.force_login(self.user)
        self.page = reverse('warehouse_dispatch_detail', args=[self.invoice.pk])
        self.url = reverse('warehouse_dispatch_return', args=[self.invoice.pk, self.item.pk])

    def send(self, **data):
        return self.client.post(self.url, {'quantity': 1, 'reason': 'not_wanted', 'restock': '1', **data}, follow=True)

    def test_return_goes_back_into_stock(self):
        self.assertContains(self.client.get(self.page), self.url)
        response = self.send(quantity=3, note='Shop closed')
        self.assertContains(response, 'Returned 3 of 4')
        self.assertContains(response, 'Shop closed')
        self.assertEqual(self.product.current_stock, 9)
        move = StockMovement.objects.get(movement_type='return')
        self.assertEqual((move.quantity, move.reference, move.performed_by), (3, 'INV-1', self.user))
        self.item.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual((self.item.quantity, self.invoice.total_amount), (4, 23))

    def test_not_more_than_was_dispatched(self):
        self.send(quantity=3)
        self.assertContains(self.send(quantity=2), 'Only 1 each of Rice can still be returned')
        self.assertEqual(self.product.current_stock, 9)
        self.assertNotContains(self.send(quantity=1), self.url)     # all back: nothing left to return
        self.assertEqual(self.product.current_stock, 10)

    def test_damaged_goods_can_stay_out_of_stock(self):
        self.client.post(self.url, {'quantity': 2, 'reason': 'damaged'})
        self.assertFalse(DispatchReturn.objects.get().restocked)
        self.assertEqual(self.product.current_stock, 6)

    def test_bad_input_changes_nothing(self):
        for data in ({'quantity': 0}, {'quantity': -2}, {'quantity': 'x'}, {'reason': ''}, {'reason': 'nope'}):
            self.send(**data)
        self.client.get(self.url)
        self.assertFalse(DispatchReturn.objects.exists())

    def test_pending_order_has_no_return(self):
        Invoice.objects.update(dispatch_status='pending')
        self.assertNotContains(self.client.get(self.page), self.url)
        self.send()
        self.assertFalse(DispatchReturn.objects.exists())

    def test_item_must_belong_to_the_order(self):
        other = Invoice.objects.create(invoice_number='INV-2', site='HDQ', dispatch_status='dispatched')
        url = reverse('warehouse_dispatch_return', args=[other.pk, self.item.pk])
        self.assertEqual(self.client.post(url, {'quantity': 1, 'reason': 'other'}).status_code, 404)

    def test_only_dispatch_staff_of_the_site(self):
        self.client.force_login(staff('elsewhere', 'wms_dispatcher', 'SAV'))
        self.assertEqual(self.client.post(self.url, {'quantity': 1, 'reason': 'other'}).status_code, 404)
        self.client.force_login(staff('till', 'cashier', 'HDQ'))
        self.client.post(self.url, {'quantity': 1, 'reason': 'other'})
        self.assertFalse(DispatchReturn.objects.exists())

    def test_dispatch_log_marks_orders_with_returns(self):
        url = reverse('warehouse_dispatch_list') + '?tab=log'
        self.assertNotContains(self.client.get(url), '>Returns</span>')
        self.send()
        self.assertContains(self.client.get(url), '>Returns</span>')
