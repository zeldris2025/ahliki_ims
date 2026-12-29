"""CMS Pending page: containers not yet at the port, CSV import, and Devan into the container list."""
from datetime import date

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import CmsAuditLog, CmsContainer, PendingContainer, ShippingLine, Yard


class PendingTests(TestCase):
    def setUp(self):
        self.broker = User.objects.create_user('broker', password='pw')
        self.broker.profile.role = 'custom_broker'
        self.broker.profile.save()
        self.client.login(username='broker', password='pw')
        self.wharf = Yard.objects.get(code='WHARF')
        self.hq = Yard.objects.get(code=Yard.HQ)
        self.swire = ShippingLine.objects.get(name='SWIRE')

    def _pending(self, code='SWLU1234567', **extra):
        return PendingContainer.objects.create(code=code, **{'owner': self.swire, **extra})

    def _post(self, item, **extra):
        data = {'code': item.code, 'description': item.description, 'owner': item.owner_id or '',
                'vessel_voyage': item.vessel_voyage, 'eta': '', 'note': item.note, **extra}
        return self.client.post(reverse('cms_pending_detail', args=[item.pk]), data)

    def _devan(self, item, yard=None, **extra):
        return self._post(item, devan='1', yard=(yard or self.wharf).pk,
                          arrival_date=timezone.localdate().isoformat(), **extra)

    def _upload(self, text, name='pending.csv'):
        return self.client.post(reverse('cms_pending_import'),
                                {'file': SimpleUploadedFile(name, text.encode('utf-8-sig'))})

    def test_tab_shows_count_and_list_opens_the_container(self):
        item = self._pending(description='Rice')
        self._pending('PFLU7654321')
        self.assertContains(self.client.get(reverse('cms_dashboard')), '<span class="cms-count-pill">2</span>')
        page = self.client.get(reverse('cms_pending') + '?q=rice')
        self.assertContains(page, reverse('cms_pending_detail', args=[item.pk]))
        self.assertNotContains(page, 'PFLU7654321')
        detail = self.client.get(reverse('cms_pending_detail', args=[item.pk]))
        self.assertContains(detail, 'name="devan"')
        self.assertContains(detail, f'<option value="{self.wharf.pk}" selected>')

    def test_devan_moves_it_to_the_container_list(self):
        item = self._pending(description='Rice', vessel_voyage='SNGT V2614')
        resp = self._devan(item, note='Seal 4488')   # unsaved edits go with it
        self.assertRedirects(resp, f"{reverse('cms_dashboard')}?yard={self.wharf.pk}")
        c = CmsContainer.objects.get()
        self.assertEqual((c.code, c.description, c.owner, c.vessel_voyage, c.yard, c.status, c.arrival_date),
                         ('SWLU1234567', 'Rice', self.swire, 'SNGT V2614', self.wharf, 'full', timezone.localdate()))
        self.assertIn('Seal 4488', c.note)
        self.assertFalse(PendingContainer.objects.exists())
        self.assertTrue(CmsAuditLog.objects.filter(action='devanned', object_id=c.pk).exists())
        self.assertContains(self.client.get(reverse('cms_dashboard') + f'?yard={self.wharf.pk}'), 'SWLU1234567')

    def test_devan_to_another_yard(self):
        self._devan(self._pending(), yard=self.hq)
        c = CmsContainer.objects.get()
        self.assertEqual((c.yard, c.note), (self.hq, ''))

    def test_devan_needs_an_owner_and_a_code_not_in_a_yard(self):
        item = self._pending(owner=None)
        self.assertContains(self._devan(item), 'Pick who owns the container')
        self.assertFalse(CmsContainer.objects.exists())
        CmsContainer.objects.create(code=item.code, yard=self.hq, owner=self.swire)
        self.assertContains(self._devan(item, owner=self.swire.pk), 'already in the container list')
        self.assertEqual((CmsContainer.objects.count(), PendingContainer.objects.count()), (1, 1))
        self.assertContains(self.client.get(reverse('cms_pending')), 'Already in the container list')

    def _add(self, **data):
        return self.client.post(reverse('cms_pending'), {'code': 'SWLU1234567', **data})

    def test_add_by_hand_is_not_in_a_yard_until_devanned(self):
        self.assertContains(self.client.get(reverse('cms_pending')), 'id="addDrawer"')
        self.assertRedirects(self._add(code='swlu 1234567', owner=self.swire.pk, vessel_voyage='New Ship 9',
                                       eta='2026-10-03'), reverse('cms_pending'))
        item = PendingContainer.objects.get()
        self.assertEqual((item.code, item.owner, item.vessel_voyage, item.eta, item.created_by),
                         ('SWLU1234567', self.swire, 'New Ship 9', date(2026, 10, 3), self.broker))
        self.assertTrue(CmsAuditLog.objects.filter(action='pending_added', object_id=item.pk).exists())
        self.assertEqual(self.client.get(reverse('cms_dashboard') + '?yard=all').context['total'], 0)
        self._devan(item, yard=self.hq)
        self.assertEqual(self.client.get(reverse('cms_dashboard')).context['total'], 1)
        self.assertEqual(CmsContainer.objects.get().yard, self.hq)

    def test_add_by_hand_checks_the_code(self):
        CmsContainer.objects.create(code='INYD1111111', yard=self.hq, owner=self.swire)
        self._pending('PFLU7654321')
        for code, error in (('', 'required'), ('RICE', 'not a container number'), ('PFLU7654321', 'already on the pending'),
                            ('INYD1111111', 'already in the container list')):
            page = self._add(code=code)
            self.assertContains(page, error)
            self.assertContains(page, 'cms-drawer open')
        self.assertEqual(PendingContainer.objects.count(), 1)

    def test_edit_and_remove(self):
        item = self._pending()
        self._post(item, eta='2026-10-03')
        item.refresh_from_db()
        self.assertEqual(item.eta, date(2026, 10, 3))
        url = reverse('cms_pending_delete', args=[item.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.post(url)
        self.assertFalse(PendingContainer.objects.exists())

    def test_import_previews_then_confirms(self):
        self._pending('PFLU7654321', description='Keep me', owner=None)
        CmsContainer.objects.create(code='INYD1111111', yard=self.hq, owner=self.swire)
        resp = self._upload('Pending list December\n'
                            'Containers,Descriptions,Owned,Voyage,ETA\n'
                            "SWLU 1234567,1x20'FCL RICE,OWN ALW,SNGT V2614,03/10/2026\n"
                            'PFLU7654321,,PFL,,TBC\n'
                            'INYD1111111,,SWIRE,,\n'
                            'ABCU2222222,,NOBODY,,\n'
                            'SWLU1234567,,SWIRE,,\n'
                            ',No code,,,\n')
        self.assertEqual((resp.context['new_count'], resp.context['update_count'],
                          [line for line, _ in resp.context['errors']]), (1, 1, [5, 6, 7, 8]))
        self.assertEqual(PendingContainer.objects.count(), 1)   # nothing saved yet
        self.assertRedirects(self.client.post(reverse('cms_pending_import'), {'confirm': '1'}), reverse('cms_pending'))
        new = PendingContainer.objects.get(code='SWLU1234567')
        self.assertEqual((new.description, new.owner.name, new.eta), ("1x20'FCL RICE", 'ALW', date(2026, 10, 3)))
        old = PendingContainer.objects.get(code='PFLU7654321')
        self.assertEqual((old.description, old.owner.name, old.eta), ('Keep me', 'PFL', None))

    def test_import_template_imports_cleanly_and_bad_files_are_refused(self):
        template = self.client.get(reverse('cms_pending_template')).content.decode('utf-8-sig')
        resp = self._upload(template)
        self.assertEqual((len(resp.context['rows']), resp.context['errors']), (2, []))
        self.assertContains(self._upload('Name,Qty\nx,1\n'), 'Missing column: Container Code')
        self.assertContains(self._upload(',Containers,Descriptions,Owned,Voyage,A/DATE,,*Location*\n'),
                            'weekly container list')
        self.assertContains(self._upload('x', 'list.xlsx'), 'not a CSV file')

    def test_other_roles_are_kept_out(self):
        self.broker.profile.role = 'cashier'
        self.broker.profile.save()
        item = self._pending()
        self._devan(item)
        self.assertTrue(PendingContainer.objects.filter(pk=item.pk).exists())
        self.assertFalse(CmsContainer.objects.exists())
