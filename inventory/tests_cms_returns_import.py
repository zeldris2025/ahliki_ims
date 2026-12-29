"""CMS Returned page: CSV import with the returned date, return driver and staff name."""
import csv
import io
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import cms_csv
from .models import CmsAuditLog, CmsContainer, ContainerReturn, ShippingLine, Yard

HEAD = ','.join(cms_csv.RETURN_COLUMNS) + '\n'
FULL_ROW = 'PFLU7654321,Reefer,MATAUTU,EMPTY,PFL,Quiros 112,28/09/2026,Tavita,06/11/2026,Sione,Mele,Seal 1\n'


class ReturnsImportTests(TestCase):
    def setUp(self):
        self.broker = User.objects.create_user('broker', password='pw', first_name='Ana', last_name='B')
        self.broker.profile.role = 'custom_broker'
        self.broker.profile.save()
        self.client.login(username='broker', password='pw')
        self.hq = Yard.objects.get(code=Yard.HQ)
        self.swire = ShippingLine.objects.get(name='SWIRE')

    def _box(self, code='SWLU1234567', **extra):
        return CmsContainer.objects.create(code=code, **{
            'yard': self.hq, 'owner': self.swire, 'status': 'full', 'driver': 'Tavita',
            'arrival_date': date(2026, 10, 3), **extra})

    def _upload(self, text):
        return self.client.post(reverse('cms_returns_import'),
                                {'file': SimpleUploadedFile('returned.csv', text.encode('utf-8-sig'))})

    def _import(self, text):
        self._upload(text)
        return self.client.post(reverse('cms_returns_import'), {'confirm': '1'}, follow=True)

    def _errors(self, text):
        rows, errors = cms_csv.parse_returns(text)
        self.assertEqual(rows, [])
        return errors[0][1]

    def test_page_links_and_template(self):
        self.assertContains(self.client.get(reverse('cms_returns')), reverse('cms_returns_import'))
        self.assertContains(self.client.get(reverse('cms_returns_import')), reverse('cms_returns_template'))
        text = self.client.get(reverse('cms_returns_template')).content.decode('utf-8-sig')
        self.assertEqual(next(csv.reader(io.StringIO(text))), cms_csv.RETURN_COLUMNS)

    def test_other_roles_cannot_import(self):
        User.objects.create_user('cashier', password='pw')
        self.client.login(username='cashier', password='pw')
        for name in ('cms_returns_import', 'cms_returns_template'):
            self.assertNotEqual(self.client.get(reverse(name)).status_code, 200)

    def test_container_in_a_yard_needs_only_code_and_date(self):
        box = self._box(note='Seal 9')
        page = self._upload(HEAD + 'SWLU1234567,,,EMPTY,,,,,5/11/2026,Sione,,\n')
        self.assertContains(page, '05 Nov 2026')
        self.assertFalse(ContainerReturn.objects.exists())   # preview saves nothing
        self.client.post(reverse('cms_returns_import'), {'confirm': '1'})
        box.refresh_from_db()
        self.assertEqual((box.returned, box.status, box.driver, box.note, box.arrival_date),
                         (True, 'empty', 'Tavita', 'Seal 9', date(2026, 10, 3)))
        r = ContainerReturn.objects.get()
        self.assertEqual((r.container, r.yard, r.status, r.returned_date, r.driver, r.staff_name),
                         (box, self.hq, 'empty', date(2026, 11, 5), 'Sione', 'Ana B'))
        self.assertTrue(CmsAuditLog.objects.filter(action='returned', object_id=box.pk).exists())

    def test_container_not_in_a_yard_is_added_with_everything(self):
        self.assertContains(self._import(HEAD + FULL_ROW), 'PFLU7654321')
        r = ContainerReturn.objects.get()
        c = r.container
        self.assertEqual((c.code, c.description, c.yard.code, c.status, c.owner.name, c.vessel_voyage, c.arrival_date,
                          c.driver, c.note, c.returned),
                         ('PFLU7654321', 'Reefer', 'MATAUTU', 'empty', 'PFL', 'Quiros 112', date(2026, 9, 28),
                          'Tavita', 'Seal 1', True))
        self.assertEqual((r.returned_date, r.driver, r.staff_name), (date(2026, 11, 6), 'Sione', 'Mele'))

    def test_same_file_twice_changes_nothing(self):
        self._box()
        text = HEAD + FULL_ROW + 'SWLU1234567,,,,,,,,05/11/2026,Sione,,\n'
        self._import(text)
        self.assertContains(self._import(text), '2 already recorded')
        self.assertEqual((ContainerReturn.objects.count(), CmsContainer.objects.count()), (2, 2))

    def test_earlier_visit_is_added_while_the_container_is_in_a_yard(self):
        box = self._box('PFLU7654321', arrival_date=date(2026, 12, 1))
        self._import(HEAD + FULL_ROW)
        box.refresh_from_db()
        self.assertFalse(box.returned)
        self.assertEqual(ContainerReturn.objects.get().container.arrival_date, date(2026, 9, 28))

    def test_two_visits_in_one_file(self):
        self._import(HEAD + FULL_ROW + FULL_ROW.replace('28/09/2026', '10/11/2026').replace('06/11/2026', '20/11/2026'))
        self.assertEqual(ContainerReturn.objects.count(), 2)

    def test_return_recorded_without_a_date_gets_its_date(self):
        box = self._box(returned=True)
        ContainerReturn.objects.create(container=box, yard=self.hq, status='empty', staff_name='CSV import')
        self._import(HEAD + 'SWLU1234567,,,,,,,,05/11/2026,Sione,,\n')
        r = ContainerReturn.objects.get()
        self.assertEqual((r.returned_date, r.driver, r.staff_name), (date(2026, 11, 5), 'Sione', 'CSV import'))

    def test_problems_are_reported(self):
        self._box()
        tomorrow = (timezone.localdate() + timedelta(days=1)).strftime('%d/%m/%Y')
        for row, message in [
            ('SWLU1234567,,,,,,,,,,,', 'Returned Date is blank'),
            ('SWLU1234567,,,,,,,,soon,,,', 'is not a date'),
            (f'SWLU1234567,,,,,,,,{tomorrow},,,', 'in the future'),
            ('SWLU1234567,,,,,,03/10/2026,,01/10/2026,,,', 'before the A/Date'),
            ('SWLU1234567,,MATAUTU,,,,,,05/11/2026,,,', 'not MATAUTU'),
            ('SWLU1234567,,,,,,04/10/2026,,05/11/2026,,,', 'has A/Date 03/10/2026'),
            ('PFLU7654321,,,,,,,,05/11/2026,,,', 'fill in Yard, Status, Owned'),
            (',,,,,,,,05/11/2026,,,', 'Container Code is blank'),
        ]:
            with self.subTest(message):
                self.assertIn(message, self._errors(HEAD + row + '\n'))
        rows, errors = cms_csv.parse_returns(HEAD + 'SWLU1234567,,,,,,,,05/11/2026,,,\n' * 2)
        self.assertEqual((len(rows), len(errors)), (1, 1))
        self.assertContains(self._upload('Container Code,Yard\nSWLU1234567,HQ\n'), 'Returned Date')

    def test_weekly_layout_and_this_pages_export_are_read(self):
        rows, errors = cms_csv.parse_returns(
            'No.,Containers,Descriptions,Owned,Voyage,A/Date,Note,Location,Status,Status,Transfer Yard (leave blank),'
            'Return Date,Driver\n1,PFLU7654321,Reefer,PFL,Q 112,28/09/2026,,MATAUTU,FULL,EMPTY,,06/11/2026,Sione\n')
        self.assertEqual(errors, [])
        self.assertEqual((rows[0]['yard'].code, rows[0]['status'], rows[0]['return_driver']), ('MATAUTU', 'empty', 'Sione'))
        self._import(HEAD + FULL_ROW)
        export = self.client.get(reverse('cms_returns') + '?export=csv').content.decode()
        rows, errors = cms_csv.parse_returns(export)
        self.assertEqual((errors, [r['kind'] for r in rows]), ([], ['skip']))
