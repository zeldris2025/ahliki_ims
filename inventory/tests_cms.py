from datetime import timedelta

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import CmsContainer, ContainerReturn, ShippingLine, Yard


class CmsTests(TestCase):
    def setUp(self):
        self.broker = User.objects.create_user('broker', password='pw', first_name='Mele', last_name='Broker')
        self.broker.profile.role = 'custom_broker'
        self.broker.profile.save()
        self.client.login(username='broker', password='pw')
        self.hq = Yard.objects.get(code='HQ-ALW-VAI')
        self.palisi = Yard.objects.get(code='PALISI')
        self.swire = ShippingLine.objects.get(name='SWIRE')
        self.swire.return_days = 10
        self.swire.save()
        self.today = timezone.localdate()

    def _container(self, code='SWLU1234567', days_ago=3, **extra):
        values = dict(code=code, yard=self.hq, status='full', owner=self.swire,
                      arrival_date=self.today - timedelta(days=days_ago))
        values.update(extra)
        return CmsContainer.objects.create(**values)

    def test_seeded_yards_and_owners(self):
        self.assertEqual(Yard.objects.count(), 13)
        self.assertEqual(set(ShippingLine.objects.values_list('name', flat=True)),
                         {'ALW', 'SWIRE', 'PFL', 'BBE/MSA', 'TSL'})

    def test_broker_lands_on_cms_and_old_pages_are_closed(self):
        self.assertRedirects(self.client.get('/'), reverse('cms_dashboard'))
        # The old list forwards to Warehouse → Containers, which sends the broker back to the CMS.
        self.assertRedirects(self.client.get(reverse('container_list'), follow=True), reverse('cms_dashboard'))

    def test_every_page_renders(self):
        c = self._container(driver='Sione')
        for name, args in [('cms_dashboard', []), ('cms_container_add', []),
                           ('cms_container_edit', [c.pk]), ('cms_shipping', []), ('cms_returns', []),
                           ('cms_atlas', []), ('cms_container_import', [])]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)
        self.assertContains(self.client.get(reverse('cms_dashboard') + '?q=sione'), 'SWLU1234567')
        # The old Containers page now opens the CMS home, keeping its filters.
        self.assertRedirects(self.client.get(reverse('cms_containers') + '?yard=2'), reverse('cms_dashboard') + '?yard=2',
                             fetch_redirect_response=False)

    def test_each_container_row_opens_its_edit_page(self):
        c = self._container()
        resp = self.client.get(reverse('cms_dashboard'))
        self.assertContains(resp, f'class="cms-row-link" data-href="{reverse("cms_container_edit", args=[c.pk])}?next=')

    def test_add_container_and_reject_duplicate_in_yard(self):
        data = {'code': ' swlu 1234567 ', 'yard': self.hq.pk, 'status': 'full', 'owner': self.swire.pk,
                'arrival_date': self.today.isoformat(), 'driver': 'Sione'}
        self.client.post(reverse('cms_container_add'), data)
        c = CmsContainer.objects.get()
        self.assertEqual((c.code, c.driver, c.created_by), ('SWLU1234567', 'Sione', self.broker))
        resp = self.client.post(reverse('cms_container_add'), data)
        self.assertContains(resp, 'already in a yard')

    def test_deadlines(self):
        overdue = self._container('AAAU0000001', days_ago=12)
        soon = self._container('AAAU0000002', days_ago=5)
        no_deadline = self._container('AAAU0000003', owner=ShippingLine.objects.get(name='ALW'))
        self.assertEqual((overdue.days_left, overdue.days_overdue), (-2, 2))
        self.assertEqual(soon.days_left, 5)
        self.assertIsNone(no_deadline.days_left)
        resp = self.client.get(reverse('cms_dashboard') + '?yard=all&due=overdue')
        self.assertEqual([c.code for c in resp.context['page']], ['AAAU0000001'])

    def test_return_with_driver_then_undo(self):
        c = self._container()
        self.client.post(reverse('cms_container_return', args=[c.pk]),
                         {'returned_date': self.today.isoformat(), 'staff_name': 'Mele', 'driver': 'Tavita'})
        c.refresh_from_db()
        r = ContainerReturn.objects.get()
        self.assertTrue(c.returned)
        self.assertEqual((r.location, r.staff_name, r.driver, r.yard), ('Wharf', 'Mele', 'Tavita', self.hq))
        # Same box can come back on a later voyage.
        self._container()
        self.client.post(reverse('cms_return_undo', args=[r.pk]))
        self.assertTrue(ContainerReturn.objects.exists())   # blocked: a later visit is in a yard
        CmsContainer.objects.filter(returned=False).delete()
        self.client.post(reverse('cms_return_undo', args=[r.pk]))
        c.refresh_from_db()
        self.assertFalse(c.returned)

    def test_bulk_move_and_return(self):
        a, b = self._container('AAAU0000001'), self._container('AAAU0000002')
        url = reverse('cms_container_bulk')
        self.client.post(url, {'ids': [a.pk, b.pk], 'action': 'move', 'yard': self.palisi.pk})
        self.assertEqual(CmsContainer.objects.filter(yard=self.palisi).count(), 2)
        self.client.post(url, {'ids': [a.pk, b.pk], 'action': 'return', 'returned_date': self.today.isoformat(),
                               'staff_name': 'Mele', 'driver': 'Tavita'})
        self.assertEqual(ContainerReturn.objects.filter(driver='Tavita', yard=self.palisi).count(), 2)

    def test_home_cards_count_every_yard(self):
        self._container()
        self._container('PFLU7654321', days_ago=30, yard=self.palisi)   # SWIRE allows 10 days
        self._container('PFLU1111111', days_ago=30, returned=True)
        resp = self.client.get(reverse('cms_dashboard'))   # opens on HQ, the cards cover all yards
        self.assertEqual((resp.context['total'], resp.context['overdue_total']), (2, 1))
        overdue = self.client.get(reverse('cms_dashboard') + '?yard=all&due=overdue')
        self.assertEqual([c.code for c in overdue.context['page']], ['PFLU7654321'])

    def test_home_links_to_import_and_template_imports_cleanly(self):
        resp = self.client.get(reverse('cms_dashboard'))
        self.assertContains(resp, f'href="{reverse("cms_container_import")}"')
        self.assertNotContains(resp, reverse('cms_import_template'))   # the template is on the import page
        self.assertContains(self.client.get(reverse('cms_container_import')), reverse('cms_import_template'))

        template = self.client.get(reverse('cms_import_template'))
        self.assertEqual(template['Content-Type'], 'text/csv')
        self.assertTrue(template.content.startswith('\ufeff'.encode('utf-8')))   # opens right in Excel
        upload = SimpleUploadedFile('containers_template.csv', template.content, content_type='text/csv')
        resp = self.client.post(reverse('cms_container_import'), {'file': upload})
        self.assertEqual(resp.context['errors'], [])
        self.assertEqual(len(resp.context['rows']), 2)

    def test_csv_import_transfer_to_records_a_transfer(self):
        from .models import ContainerTransfer
        self._container('SWLU1234567')                       # sitting in HQ
        csv = ('Container Code,Yard,Status,Owned,Driver,Transfer To,Transfer Date\n'
               'SWLU1234567,HQ-ALW-VAI,FULL,SWIRE,Tavita,PALISI,05/10/2026\n'   # existing: HQ → PALISI
               'PFLU7654321,MATAUTU,EMPTY,PFL,,palisi,\n'                       # new: added in MATAUTU, then moved
               'TSLU0000001,PALISI,FULL,TSL,,PALISI,\n'                         # already there: no move
               'BADU0000001,PALISI,FULL,TSL,,NOWHERE,\n'
               'BADU0000002,PALISI,FULL,TSL,,MATAUTU,31/02/2026\n'
               'BADU0000003,PALISI,FULL,TSL,,,01/10/2026\n')
        upload = SimpleUploadedFile('t.csv', csv.encode(), content_type='text/csv')
        resp = self.client.post(reverse('cms_container_import'), {'file': upload})
        self.assertEqual(resp.context['transfer_count'], 2)
        self.assertEqual([line for line, _ in resp.context['errors']], [5, 6, 7])
        self.assertContains(resp, 'HQ-ALW-VAI</span> → <span class="cms-yard">PALISI')
        self.assertFalse(ContainerTransfer.objects.exists())   # nothing written yet

        self.client.post(reverse('cms_container_import'), {'confirm': '1'})
        moves = {t.container.code: t for t in ContainerTransfer.objects.select_related('container', 'from_yard', 'to_yard')}
        self.assertEqual(set(moves), {'SWLU1234567', 'PFLU7654321'})
        swlu = moves['SWLU1234567']
        self.assertEqual((swlu.from_yard, swlu.to_yard, swlu.transferred_date.isoformat(), swlu.driver),
                         (self.hq, self.palisi, '2026-10-05', 'Tavita'))
        self.assertEqual(moves['PFLU7654321'].from_yard.code, 'MATAUTU')
        self.assertEqual(moves['PFLU7654321'].transferred_date, self.today)
        self.assertEqual(set(CmsContainer.objects.values_list('yard__code', flat=True)), {'PALISI'})

    def test_weekly_container_list_imports_as_kept_in_excel(self):
        """The 'Full Container List Wk …' sheet: yard sections, two header rows, Start/End status,
        TRANSFER YARD / DATE, and an 'EMPTIES RETURNED' block on the right of the HQ section."""
        from .models import ContainerTransfer
        pad = lambda *cells: ','.join(cells + ('',) * (26 - len(cells)))
        sheet = '\n'.join([
            pad('CONTAINER LIST UPDATE SATURDAY 12DEC- 19DEC 2026'),
            pad(' ', 'HQ ALW VAITELE', '', 'Shipping', 'Vessels', 'Vessel', '', '', '', 'Start', 'End ', 'TRANSFER',
                'RETURN', 'DRIVER', '', '', 'EMPTIES RETURNED 07 - 11 Dec (2026)'),
            pad(' ', 'Containers', 'Descriptions', 'Owned', 'Voyage', 'A/DATE', '', '', '*Location*', '*Status*',
                '*Status*', 'YARD', 'DATE'),
            pad('', 'PLLU2705902', "1x20'FCL TOOLS STORAGE", 'OWN ALW', '', '', '', '', 'HQ ALW VAI', 'STORAGE', '',
                '', '', '', '1', 'SEGU9233023', "1x40'FCL RFR FRIES", 'TSL', 'CTAS V2632', '16-Sep-26', 'HQ ALW VAI',
                'FULL', 'EMPTY'),
            pad('3', 'SEKU9394399', "1x20'FCL RFR LAMB FLAP", 'PFL', 'CTAS V2635', '5-Oct-26', 'Need', '',
                'HQ ALW VAI', 'FULL', 'FULL', '', '', '', '60', 'DFSU7314075', "1x40'FCL FRITO SNACKS", 'SWIRE',
                'SNGT V2614', '1-Dec-26', 'NOT YET RELEASED', 'FULL', 'FULL', 'HQ VAI', '8/12/2026'),
            pad('', '', '', '', '', '', '', '', '', '', '', '', '', '', '', 'PicNic Ham', "Don't bring in much"),
            pad(' ', 'Palisi Yard', '', 'Shipping', 'Vessels', 'Vessel', '', '', '', '', 'End ', 'TRANSFER', 'RETURN',
                'DRIVER'),
            pad(' ', 'Containers', 'Descriptions', 'Owned', 'Voyage', 'A/DATE', '', '', '*Location*', '*Status*',
                '*Status*', 'YARD', 'DATE'),
            pad('1', 'PFLU6052399', "1x20'FCL TYRES STORAGE", 'OWN ALW', 'SL V448', 'OWN ALW', '', '', 'PALISI YARD',
                'STORAGE'),
            pad('2', 'MATU2102429', "1x20'FCL ANCHOR MILK", 'MSA/BBE', 'OLO V186', '8-Nov-26', '', '', 'PALISI YARD',
                'FULL', 'EMPTY', 'MATAUTU-UTA', '10/12/2026'),
            pad('3', 'SEGU9486654', "1x20'FCL RFR FOR EXPORTS"),
        ]) + '\n'
        upload = SimpleUploadedFile('Full Container List Wk 3 DECEMBER.csv', sheet.encode(), content_type='text/csv')
        resp = self.client.post(reverse('cms_container_import'), {'file': upload})
        rows = {r['code']: r for r in resp.context['rows']}
        self.assertEqual(set(rows), {'PLLU2705902', 'SEGU9233023', 'SEKU9394399', 'DFSU7314075', 'PFLU6052399',
                                     'MATU2102429'})
        (line, msg), = resp.context['errors']               # the export box with no location, status or owner
        self.assertIn('Yard is blank', msg)
        self.assertEqual((rows['PLLU2705902']['owner'], rows['PLLU2705902']['status']), ('ALW', 'storage'))
        self.assertEqual(rows['SEKU9394399']['note'], 'Need')
        self.assertEqual(rows['PFLU6052399']['arrival_date'], '')   # "OWN ALW" in the date cell is ignored
        self.assertEqual(rows['MATU2102429']['owner'], 'BBE/MSA')
        self.assertTrue(rows['SEGU9233023']['returned'])            # ended EMPTY in the empties-returned block

        self.client.post(reverse('cms_container_import'), {'confirm': '1'})
        self.assertTrue(CmsContainer.objects.get(code='SEGU9233023').returned)
        dfsu = ContainerTransfer.objects.get(container__code='DFSU7314075')
        self.assertEqual((dfsu.from_yard.code, dfsu.to_yard.code, dfsu.transferred_date.isoformat()),
                         ('WHARF', 'HQ-ALW-VAI', '2026-12-08'))
        matu = ContainerTransfer.objects.get(container__code='MATU2102429')
        self.assertEqual((matu.from_yard.code, matu.to_yard.code), ('PALISI', 'MATAUTU'))
        self.assertEqual(CmsContainer.objects.get(code='MATU2102429').status, 'empty')

    def test_csv_import_preview_then_confirm(self):
        self._container('SWLU1234567', note='old')
        csv = ('Container Code,Description,Yard,Status,Owned,Vessel Voyage,A/Date,Driver,Note,Returned\n'
               'swlu1234567,Rice,palisi,STORAGE,swire,Lily 1,03/10/2026,Sione,new,No\n'
               'PFLU7654321,,MATAUTU,EMPTY,MSA,,2026-09-28,,,yes\n'
               'BADU0000001,,NOWHERE,FULL,SWIRE,,31/02/2026,,,maybe\n')
        upload = SimpleUploadedFile('c.csv', csv.encode('utf-8-sig'), content_type='text/csv')
        resp = self.client.post(reverse('cms_container_import'), {'file': upload})
        self.assertEqual(len(resp.context['rows']), 2)
        self.assertEqual(resp.context['update_count'], 1)
        (line, msg), = resp.context['errors']
        self.assertEqual(line, 4)
        for bit in ('NOWHERE', 'not a date', 'Yes or No'):
            self.assertIn(bit, msg)
        self.assertEqual(CmsContainer.objects.count(), 1)   # nothing written yet

        self.client.post(reverse('cms_container_import'), {'confirm': '1'})
        updated = CmsContainer.objects.get(code='SWLU1234567')
        self.assertEqual((updated.yard, updated.status, updated.note, updated.driver),
                         (self.palisi, 'storage', 'new', 'Sione'))
        returned = CmsContainer.objects.get(code='PFLU7654321')
        self.assertTrue(returned.returned)
        self.assertEqual(returned.owner.name, 'BBE/MSA')
        self.assertEqual(ContainerReturn.objects.get().container, returned)

    def test_shipping_line_crud(self):
        self.client.post(reverse('cms_shipping'), {'name': 'matson', 'return_days': 21})
        line = ShippingLine.objects.get(name='MATSON')
        self.assertEqual(line.return_days, 21)
        self._container(owner=line)
        self.client.post(reverse('cms_shipping_delete', args=[line.pk]))
        self.assertTrue(ShippingLine.objects.filter(pk=line.pk).exists())   # still owns a container

    def test_atlas_pin_move_stays_on_upolu(self):
        url = reverse('cms_yard_move', args=[self.hq.pk])
        self.assertEqual(self.client.post(url, {'lat': -13.84, 'lng': -171.80}).json()['ok'], True)
        self.assertEqual(self.client.post(url, {'lat': 51.5, 'lng': -0.1}).status_code, 400)
        self.hq.refresh_from_db()
        self.assertEqual((self.hq.latitude, self.hq.longitude), (-13.84, -171.8))

    def test_wharf_yard_adds_not_yet_released_note(self):
        wharf = Yard.objects.get(code='WHARF')
        self.client.post(reverse('cms_container_add'), {
            'code': 'AAAU0000001', 'yard': wharf.pk, 'status': 'full', 'owner': self.swire.pk, 'note': 'Seal 12'})
        self.assertEqual(CmsContainer.objects.get(code='AAAU0000001').note, 'NOT YET RELEASED\nSeal 12')

        moved = self._container('AAAU0000002')
        self.client.post(reverse('cms_container_bulk'), {'ids': [moved.pk], 'action': 'move', 'yard': wharf.pk})
        moved.refresh_from_db()
        self.assertEqual((moved.yard, moved.note), (wharf, 'NOT YET RELEASED'))
        moved.save()   # never added twice
        self.assertEqual(moved.note, 'NOT YET RELEASED')

        csv = 'Container Code,Yard,Status,Owned\nAAAU0000003,wharf,FULL,SWIRE\n'
        upload = SimpleUploadedFile('c.csv', csv.encode(), content_type='text/csv')
        self.client.post(reverse('cms_container_import'), {'file': upload})
        self.client.post(reverse('cms_container_import'), {'confirm': '1'})
        self.assertEqual(CmsContainer.objects.get(code='AAAU0000003').note, 'NOT YET RELEASED')

    def test_home_lists_hq_first_with_a_yard_dropdown(self):
        self._container('AAAU0000001')
        self._container('AAAU0000002', yard=self.palisi)
        self._container('AAAU0000003', returned=True)
        url = reverse('cms_dashboard')
        resp = self.client.get(url)
        self.assertEqual(resp.context['yard'], self.hq)
        self.assertEqual([c.code for c in resp.context['page']], ['AAAU0000001'])     # not the returned one
        self.assertContains(resp, f'<option value="{self.hq.pk}" selected>HQ-ALW-VAI (1)</option>', html=True)
        self.assertContains(resp, '<option value="all">All yards (2)</option>', html=True)
        palisi = self.client.get(f'{url}?yard={self.palisi.pk}')
        self.assertEqual([c.code for c in palisi.context['page']], ['AAAU0000002'])
        every = self.client.get(f'{url}?yard=all')
        self.assertEqual(sorted(c.code for c in every.context['page']), ['AAAU0000001', 'AAAU0000002'])

    def test_each_row_has_transfer_and_return(self):
        c = self._container()
        resp = self.client.get(reverse('cms_dashboard'))
        self.assertContains(resp, reverse('cms_container_transfer', args=[c.pk]))
        self.assertContains(resp, reverse('cms_container_return', args=[c.pk]))

    def test_add_panel_saves_and_returns_to_the_list(self):
        data = {'code': 'SWLU7654321', 'yard': self.palisi.pk, 'status': 'full', 'owner': self.swire.pk,
                'arrival_date': self.today.isoformat(), 'from_panel': '1',
                'next': f"{reverse('cms_dashboard')}?yard={self.palisi.pk}"}
        resp = self.client.post(reverse('cms_container_add'), data)
        self.assertRedirects(resp, data['next'], fetch_redirect_response=False)
        self.assertEqual(CmsContainer.objects.get().yard, self.palisi)
        # A mistake keeps the panel open with the error, on the list.
        resp = self.client.post(reverse('cms_container_add'), data)
        self.assertTemplateUsed(resp, 'cms/home.html')
        self.assertContains(resp, 'already in a yard')
        self.assertContains(resp, 'class="cms-drawer open"')
        # The panel starts on the yard being viewed.
        home = self.client.get(f"{reverse('cms_dashboard')}?yard={self.palisi.pk}")
        self.assertEqual(home.context['add_form'].initial['yard'], self.palisi.pk)

    def test_transfer_keeps_every_move(self):
        c = self._container()
        url = reverse('cms_container_transfer', args=[c.pk])
        kalua = Yard.objects.get(code='MATAUTU')
        for to, driver in ((self.palisi, 'Sione'), (kalua, 'Tavita'), (self.hq, '')):
            self.client.post(url, {'to_yard': to.pk, 'transferred_date': self.today.isoformat(),
                                   'driver': driver, 'staff_name': 'Mele', 'note': ''})
        c.refresh_from_db()
        self.assertEqual(c.yard, self.hq)
        trail = [(t.from_yard.code, t.to_yard.code, t.driver) for t in c.transfers.order_by('pk')]
        self.assertEqual(trail, [('HQ-ALW-VAI', 'PALISI', 'Sione'), ('PALISI', 'MATAUTU', 'Tavita'),
                                 ('MATAUTU', 'HQ-ALW-VAI', '')])
        # All three moves are visible on the container page.
        page = self.client.get(reverse('cms_container_edit', args=[c.pk]))
        self.assertContains(page, 'Moved 3 times')
        # Same yard is refused; bulk move is logged as a transfer too.
        self.client.post(url, {'to_yard': self.hq.pk, 'transferred_date': self.today.isoformat()})
        self.client.post(reverse('cms_container_bulk'), {'ids': [c.pk], 'action': 'move', 'yard': self.palisi.pk})
        self.assertEqual(c.transfers.count(), 4)
        self.assertEqual(c.transfers.first().note, 'Bulk move')

    def test_alw_containers_listed_last(self):
        alw = ShippingLine.objects.get(name='ALW')
        self._container('AAAU0000001', owner=alw, days_ago=30)     # oldest, but ALW
        self._container('ZZZU0000002', days_ago=1)
        self._container('MMMU0000003', days_ago=5)
        codes = [c.code for c in self.client.get(reverse('cms_dashboard')).context['page']]
        self.assertEqual(codes, ['MMMU0000003', 'ZZZU0000002', 'AAAU0000001'])
