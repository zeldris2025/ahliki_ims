"""The CMS pages stay light: few database trips however many containers there are, and compressed."""
from datetime import datetime, timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import CmsAuditLog, CmsContainer, ContainerReturn, ShippingLine, Yard
from .tests_site_access import staff


class CmsSpeedTests(TestCase):
    def setUp(self):
        self.client.force_login(staff('broker', 'custom_broker'))
        self.today = timezone.localdate()
        self.yard = Yard.objects.filter(is_active=True).first()
        self.line = ShippingLine.objects.create(name='TESTLINE', return_days=10)

    def add(self, count, days_ago=0, **extra):
        first = CmsContainer.objects.count()
        for i in range(first, first + count):
            CmsContainer.objects.create(**{'code': f'TEST{i:07}', 'yard': self.yard, 'owner': self.line,
                                           'arrival_date': self.today - timedelta(days=days_ago), **extra})

    def test_pages_make_few_queries(self):
        self.add(30, driver='Sione')
        pk = CmsContainer.objects.first().pk
        for name, args, most in (('cms_dashboard', [], 15), ('cms_container_edit', [pk], 17), ('cms_shipping', [], 12),
                                 ('cms_returns', [], 13), ('cms_audit_log', [], 14), ('cms_pending', [], 14),
                                 ('cms_atlas', [], 12)):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200)
            self.assertLessEqual(len(queries), most, name)

    def test_pages_are_compressed(self):
        response = self.client.get(reverse('cms_dashboard'), headers={'accept-encoding': 'gzip'})
        self.assertEqual(response['Content-Encoding'], 'gzip')

    def test_totals_and_deadlines(self):
        self.add(2, days_ago=11)    # overdue
        self.add(3, days_ago=10)    # due today
        self.add(1, days_ago=2)     # due in 8 days
        self.add(1, days_ago=50, returned=True)
        home = self.client.get(reverse('cms_dashboard') + '?yard=all').context
        self.assertEqual((home['total'], home['overdue_total'], home['page'].paginator.count), (6, 2, 6))
        line = next(sl for sl in self.client.get(reverse('cms_shipping')).context['lines'] if sl.pk == self.line.pk)
        self.assertEqual((line.active, line.total, line.overdue, line.due_week), (6, 7, 2, 3))

    def test_no_line_has_a_deadline(self):
        ShippingLine.objects.update(return_days=None)
        self.add(2, days_ago=90)
        self.assertEqual(self.client.get(reverse('cms_dashboard')).context['overdue_total'], 0)
        self.assertEqual(self.client.get(reverse('cms_shipping')).status_code, 200)

    def test_returned_totals(self):
        self.add(1, returned=True)
        for days in (0, 6, 7, 400):
            ContainerReturn.objects.create(container=CmsContainer.objects.get(), status='empty',
                                           returned_date=self.today - timedelta(days=days))
        page = self.client.get(reverse('cms_returns')).context
        self.assertEqual((page['count_total'], page['count_week'], page['page'].paginator.count), (4, 2, 4))

    def test_audit_log_days_are_whole_apia_days(self):
        def log(day, *at):
            when = timezone.make_aware(datetime(day.year, day.month, day.day, *at))
            CmsAuditLog.objects.create(action='exported', summary=f'{day} {at}', created_at=when)
        day = self.today - timedelta(days=1)
        log(day - timedelta(days=1), 23, 59, 59)
        log(day, 0, 0, 0)
        log(day, 23, 59, 59)
        log(self.today, 0, 0, 0)
        url = reverse('cms_audit_log')
        page = self.client.get(f'{url}?from={day}&to={day}').context['page']
        self.assertEqual(page.paginator.count, 2)
        page = self.client.get(url).context
        self.assertEqual((page['count_today'], page['count_total']), (1, 4))

    def test_inactive_yard_is_only_offered_to_its_own_container(self):
        self.add(1)
        Yard.objects.filter(pk=self.yard.pk).update(is_active=False)
        option = f'<option value="{self.yard.pk}" selected>{self.yard.code}</option>'
        pk = CmsContainer.objects.get().pk
        self.assertContains(self.client.get(reverse('cms_container_edit', args=[pk])), option, html=True)
        choices = self.client.get(reverse('cms_dashboard')).context['add_form'].fields['yard'].choices
        self.assertNotIn(self.yard.pk, [value for value, _ in choices])
