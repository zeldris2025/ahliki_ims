"""A GRN is a pallet: receiving goods builds one (possibly mixed) pallet labelled by the GRN number."""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import (GoodsReceivedNote, GRNItem, Invoice, InvoiceItem, Pallet, PalletLocation, Product,
                     ShelfLocation, StockMovement, Supplier)


def _user(role):
    user = User.objects.create_user(f'grn_{role}', password='pw')
    user.profile.role = role
    user.profile.sites = 'HDQ'
    user.profile.save()
    return user


class GRNPalletTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.supplier = Supplier.objects.create(name='Pacific Foods')
        cls.rice = Product.objects.create(sku='RICE', name='Rice 25kg', unit_price=10, supplier=cls.supplier)
        cls.flour = Product.objects.create(sku='FLOUR', name='Flour 10kg', unit_price=8, supplier=cls.supplier)
        cls.shelf, _ = ShelfLocation.objects.get_or_create(code='A1', defaults={'letter': 'A', 'story': 1})

    def setUp(self):
        self.client.force_login(_user('warehouse'))

    def _post_grn(self, lines):
        data = {
            'supplier': self.supplier.pk, 'received_at': '2026-12-02T09:00', 'notes': '',
            'items-TOTAL_FORMS': str(len(lines)), 'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '1', 'items-MAX_NUM_FORMS': '1000',
        }
        for n, (product, qty, expiry) in enumerate(lines):
            data.update({f'items-{n}-product': product.pk, f'items-{n}-quantity_received': qty,
                         f'items-{n}-expiry_date': expiry})
        return self.client.post(reverse('grn_add'), data)

    def test_new_grn_builds_one_mixed_pallet_named_after_the_grn(self):
        resp = self._post_grn([(self.rice, 40, '2027-06-01'), (self.flour, 12, '')])
        grn = GoodsReceivedNote.objects.get()
        pallet = Pallet.objects.get()
        self.assertRedirects(resp, reverse('pallet_label', args=[pallet.pk]))
        self.assertEqual(pallet.lot_number, grn.grn_number)
        self.assertEqual(pallet.grn, grn)
        self.assertTrue(pallet.is_mixed)
        self.assertEqual({(i.product, i.quantity) for i in pallet.items.all()}, {(self.rice, 40), (self.flour, 12)})
        self.assertEqual(pallet.earliest_expiry, date(2027, 6, 1))
        self.assertEqual(StockMovement.objects.filter(reference=grn.grn_number).count(), 2)

        label = self.client.get(reverse('pallet_label', args=[pallet.pk]))
        self.assertContains(label, grn.grn_number)
        self.assertContains(label, 'Rice 25kg')
        self.assertContains(label, 'Flour 10kg')

    def test_grn_needs_at_least_one_product(self):
        resp = self._post_grn([])
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(GoodsReceivedNote.objects.exists())
        self.assertFalse(Pallet.objects.exists())

    def test_scanning_the_grn_checks_the_pallet_in(self):
        self._post_grn([(self.rice, 40, ''), (self.flour, 12, '')])
        grn = GoodsReceivedNote.objects.get()
        self.client.post(reverse('wms_checkin'), {'lot_number': grn.grn_number, 'shelf': self.shelf.pk})
        self.assertEqual(Pallet.objects.get().current_location, self.shelf)

        # Both products on the mixed pallet show up on the shelf and in the pallet list.
        for url in (reverse('shelf_list'), reverse('pallet_list') + '?q=Flour', reverse('grn_detail', args=[grn.pk])):
            resp = self.client.get(url)
            self.assertContains(resp, 'Rice 25kg')
            self.assertContains(resp, 'Flour 10kg')

    def test_picking_ticket_finds_each_product_on_a_mixed_pallet(self):
        self._post_grn([(self.rice, 40, '2027-01-01'), (self.flour, 12, '')])
        pallet = Pallet.objects.get()
        PalletLocation.objects.create(pallet=pallet, shelf=self.shelf)
        invoice = Invoice.objects.create(invoice_number='HDQ-9', site='HDQ')
        InvoiceItem.objects.create(invoice=invoice, product=self.flour, quantity=2, unit_price=8)
        resp = self.client.get(reverse('picking_ticket', args=[invoice.pk]))
        self.assertContains(resp, pallet.lot_number)
        self.assertContains(resp, 'A1')

    def test_legacy_grn_without_a_pallet_can_make_one(self):
        grn = GoodsReceivedNote.objects.create(grn_number='GRN-OLD-1', supplier=self.supplier)
        GRNItem.objects.create(grn=grn, product=self.rice, quantity_received=5)
        self.assertContains(self.client.get(reverse('grn_detail', args=[grn.pk])), 'Make Pallet from this GRN')

        self.client.post(reverse('pallet_create'), {'grn': grn.pk})
        self.client.post(reverse('pallet_create'), {'grn': grn.pk})  # a second click does nothing
        pallet = Pallet.objects.get()
        self.assertEqual(pallet.lot_number, 'GRN-OLD-1')
        self.assertEqual(pallet.total_quantity, 5)

    def test_old_create_pallet_link_goes_to_new_grn(self):
        self.assertRedirects(self.client.get(reverse('pallet_create')), reverse('grn_add'))

    def test_pallet_edit_updates_each_line(self):
        self._post_grn([(self.rice, 40, ''), (self.flour, 12, '')])
        pallet = Pallet.objects.get()
        rice, flour = pallet.items.order_by('pk')
        resp = self.client.post(reverse('pallet_edit', args=[pallet.lot_number]), {
            'notes': 'one bag torn',
            'items-TOTAL_FORMS': '2', 'items-INITIAL_FORMS': '2',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
            'items-0-id': rice.pk, 'items-0-quantity': '39', 'items-0-expiry_date': '',
            'items-1-id': flour.pk, 'items-1-quantity': '12', 'items-1-expiry_date': '2027-03-01',
        })
        self.assertRedirects(resp, reverse('pallet_label', args=[pallet.pk]))
        rice.refresh_from_db()
        flour.refresh_from_db()
        self.assertEqual(rice.quantity, 39)
        self.assertEqual(flour.expiry_date, date(2027, 3, 1))
