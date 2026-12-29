"""Vessel voyages and drivers: kept in the admin, picked from dropdowns in the CMS."""
import importlib

from django.apps import apps
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import CmsContainer, ContainerReturn, Driver, PendingContainer, ShippingLine, VesselVoyage, Yard
from .tests_site_access import staff


class PickListTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', password='pw')
        self.client.force_login(self.boss)
        self.yard = Yard.objects.filter(is_active=True).first()
        self.owner = ShippingLine.objects.create(name='TESTLINE')

    def upload(self, model, text):
        return self.client.post(reverse(f'admin:inventory_{model}_import_csv'),
                                {'csv_file': SimpleUploadedFile('list.csv', text.encode('utf-8-sig'))}, follow=True)

    def options(self, form, field):
        return [value for value, _ in form.fields[field].widget.choices]

    def container(self, **extra):
        return CmsContainer.objects.create(**{'code': 'TEST0000001', 'yard': self.yard, 'owner': self.owner, **extra})

    def details(self, **extra):
        return {'code': 'TEST0000002', 'yard': self.yard.pk, 'status': 'full', 'owner': self.owner.pk,
                'arrival_date': timezone.localdate().isoformat(), **extra}

    def test_imported_names_are_in_the_dropdowns(self):
        self.upload('vesselvoyage', 'Vessel Voyage\nSouthern Lily 2441N\nCapitaine Quiros 112\n')
        self.upload('driver', 'name,is_active\nSione T.,yes\nOld Driver,no\n')
        self.client.force_login(staff('broker', 'custom_broker'))
        page = self.client.get(reverse('cms_dashboard'))
        self.assertEqual(self.options(page.context['add_form'], 'vessel_voyage'),
                         ['', 'Capitaine Quiros 112', 'Southern Lily 2441N'])
        self.assertEqual(self.options(page.context['add_form'], 'driver'), ['', 'Sione T.'])
        self.assertContains(page, '<select name="driver"')
        self.client.post(reverse('cms_container_add'),
                         self.details(vessel_voyage='Southern Lily 2441N', driver='Sione T.'))
        saved = CmsContainer.objects.get(code='TEST0000002')
        self.assertEqual((saved.vessel_voyage, saved.driver), ('Southern Lily 2441N', 'Sione T.'))

    def test_importing_again_adds_no_duplicates(self):
        self.upload('driver', 'Driver\nSione T.\n  sione   t. \n\n')
        self.upload('driver', 'Driver,Active\nSIONE T.,no\n')
        self.assertEqual(list(Driver.objects.values_list('name', 'is_active')), [('Sione T.', False)])

    def test_bad_files_are_explained(self):
        self.assertContains(self.upload('driver', 'Person\nSione\n'), 'Missing required column')
        self.assertContains(self.upload('vesselvoyage', 'Vessel,Voyage\nLily,2441N\n'), 'Keep only one of them')
        self.assertContains(self.upload('driver', f'Driver\n{"x" * 121}\nMele\n'), 'Row 2:')
        self.assertEqual([d.name for d in Driver.objects.all()], ['Mele'])
        self.assertFalse(VesselVoyage.objects.exists())

    def test_admin_refuses_the_same_name_twice(self):
        Driver.objects.create(name='Sione T.')
        response = self.client.post(reverse('admin:inventory_driver_add'), {'name': 'sione  t.', 'is_active': 'on'})
        self.assertContains(response, 'already on the list')

    def test_older_and_one_off_names_are_kept(self):
        box = self.container(driver='Not Listed', vessel_voyage='Old Ship 1')
        url = reverse('cms_container_edit', args=[box.pk])
        page = self.client.get(url)
        self.assertContains(page, '<option value="Not Listed" selected>Not Listed</option>', html=True)
        self.client.post(url, self.details(code=box.code, driver='Another One-off', vessel_voyage='Old Ship 1'))
        box.refresh_from_db()
        self.assertEqual((box.driver, box.vessel_voyage), ('Another One-off', 'Old Ship 1'))
        # A form sent back with an error still shows what was picked.
        page = self.client.post(url, self.details(code='', driver='Third One'))
        self.assertContains(page, '<option value="Third One" selected>Third One</option>', html=True)

    def test_other_names_are_saved_to_the_lists(self):
        Driver.objects.create(name='Hidden', is_active=False)
        self.client.force_login(staff('broker', 'custom_broker'))
        add = reverse('cms_container_add')
        self.client.post(add, self.details(code='', driver='Not Saved'))     # refused: nothing is added
        self.client.post(add, self.details(driver='  New   Driver ', vessel_voyage='New Ship 7'))
        self.client.post(add, self.details(code='TEST0000004', driver='NEW DRIVER', vessel_voyage='new ship 7'))
        self.client.post(add, self.details(code='TEST0000005', driver='hidden'))
        self.assertEqual(list(Driver.objects.values_list('name', 'is_active')), [('Hidden', False), ('New Driver', True)])
        self.assertEqual([v.name for v in VesselVoyage.objects.all()], ['New Ship 7'])
        self.assertEqual(CmsContainer.objects.get(code='TEST0000004').driver, 'New Driver')
        form = self.client.get(reverse('cms_dashboard')).context['add_form']
        self.assertEqual(self.options(form, 'driver'), ['', 'New Driver'])

    def test_editing_something_else_leaves_an_unlisted_name_alone(self):
        box = self.container(driver='Old  Name')
        self.client.post(reverse('cms_container_edit', args=[box.pk]),
                         self.details(code=box.code, driver='Old  Name', description='Rice'))
        box.refresh_from_db()
        self.assertEqual((box.description, box.driver), ('Rice', 'Old  Name'))
        self.assertFalse(Driver.objects.exists())

    def test_pending_container_saves_a_new_vessel(self):
        item = PendingContainer.objects.create(code='TEST0000003')
        self.client.post(reverse('cms_pending_detail', args=[item.pk]), {'code': item.code, 'vessel_voyage': 'New Ship 8'})
        self.assertTrue(VesselVoyage.objects.filter(name='New Ship 8').exists())

    def test_pending_containers_pick_a_vessel(self):
        VesselVoyage.objects.create(name='Southern Lily 2441N')
        item = PendingContainer.objects.create(code='TEST0000003')
        form = self.client.get(reverse('cms_pending_detail', args=[item.pk])).context['form']
        self.assertEqual(self.options(form, 'vessel_voyage'), ['', 'Southern Lily 2441N'])

    def test_return_and_transfer_suggest_listed_drivers(self):
        Driver.objects.create(name='Listed')
        self.container(driver='Used Before')
        self.assertEqual(self.client.get(reverse('cms_dashboard')).context['drivers'], ['Listed', 'Used Before'])

    def test_lists_start_with_the_names_in_use(self):
        box = self.container(driver='Sione T.', vessel_voyage='In Yard 1')
        self.container(code='TEST0000009', driver='sione t. ', vessel_voyage='Long Gone 1', returned=True)
        ContainerReturn.objects.create(container=box, status='empty', driver='Mele')
        PendingContainer.objects.create(code='TEST0000003', vessel_voyage='Coming 2')
        importlib.import_module('inventory.migrations.0029_vessel_driver_lists').seed(apps, None)
        self.assertEqual([d.name.lower().strip() for d in Driver.objects.all()], ['mele', 'sione t.'])
        self.assertEqual([v.name for v in VesselVoyage.objects.all()], ['Coming 2', 'In Yard 1'])
