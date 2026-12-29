"""CMS Reports page (admins only): reports for any dates, and schedules sent daily, weekly or monthly."""
from datetime import datetime, time

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import CmsAuditLog, CmsContainer, EmailSchedule, ShippingLine, Yard
from .yard_report import is_due_today, send


def at(*parts):
    return timezone.make_aware(datetime(*parts))


class ReportTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('boss', password='pw')
        self.admin.profile.role = 'admin'
        self.admin.profile.save()
        self.client.force_login(self.admin)

    def _data(self, **extra):
        return {'name': 'Moves', 'report': 'movements', 'recipients': 'a@example.com, b@example.com',
                'sender': 'cms@ahliki.com', 'frequency': 'weekly', 'send_time': '07:30', 'days': ['0', '1'],
                'covers_days': '1', 'weekday': '4', 'month_day': '1', 'enabled': 'on', **extra}

    def _schedule(self, **extra):
        s = EmailSchedule.objects.create(**{'name': 'R', 'recipients': 'a@example.com', 'send_time': time(7), **extra})
        s.created_at = at(2026, 1, 1)
        return s

    def _entry(self, code, action='transferred', when=None, name='Ana B'):
        return CmsAuditLog.objects.create(object_label=code, action=action, summary=f'{code} moved', username='ana',
                                          full_name=name, created_at=when or timezone.now())

    def test_admins_only(self):
        s = self._schedule()
        urls = [reverse(n) for n in ('cms_reports', 'cms_report_view', 'cms_report_add')] + \
               [reverse('cms_report_edit', args=[s.pk]), reverse('cms_report_preview', args=[s.pk])]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertContains(self.client.get(reverse('cms_dashboard')), reverse('cms_reports'))
        for role in ('manager', 'custom_broker'):
            user = User.objects.create_user(role, password='pw')
            user.profile.role = role
            user.profile.save()
            self.client.force_login(user)
            self.assertNotContains(self.client.get(reverse('cms_dashboard')), reverse('cms_reports'))
            for url in urls:
                self.assertEqual(self.client.get(url).status_code, 302, url)
            for name in ('cms_report_send', 'cms_report_delete'):
                self.assertEqual(self.client.post(reverse(name, args=[s.pk])).status_code, 302)
        self.assertTrue(EmailSchedule.objects.filter(pk=s.pk).exists())
        self.assertEqual(mail.outbox, [])

    def test_add_edit_send_and_delete_a_schedule(self):
        self.client.post(reverse('cms_report_add'), self._data())
        s = EmailSchedule.objects.get()
        self.assertEqual((s.frequency, s.days, s.days_display(), s.recipient_list(), s.sender),
                         ('weekly', '4', 'Every Fri', ['a@example.com', 'b@example.com'], 'cms@ahliki.com'))
        self.assertContains(self.client.get(reverse('cms_reports')), 'Every Fri')
        self.client.post(reverse('cms_report_edit', args=[s.pk]), self._data(frequency='monthly', month_day='31'))
        s.refresh_from_db()
        self.assertEqual(s.days_display(), 'Day 31 of each month')
        self.client.post(reverse('cms_report_send', args=[s.pk]))
        self.assertEqual((mail.outbox[0].to, mail.outbox[0].from_email), (['a@example.com', 'b@example.com'], 'cms@ahliki.com'))
        self.client.post(reverse('cms_report_delete', args=[s.pk]))
        self.assertFalse(EmailSchedule.objects.exists())

    def test_form_problems(self):
        for extra, message in (({'recipients': ''}, 'required'), ({'recipients': 'x'}, 'is not an email address'),
                               ({'frequency': 'daily', 'days': []}, 'Tick at least one day'), ({'month_day': '32'}, '31')):
            with self.subTest(message):
                self.assertContains(self.client.post(reverse('cms_report_add'), self._data(**extra)), message)
        self.assertFalse(EmailSchedule.objects.exists())

    def test_weekly_and_monthly_days(self):
        weekly = self._schedule(frequency='weekly', days='4')
        self.assertTrue(is_due_today(weekly, at(2026, 12, 18, 7, 1)))      # a Friday
        self.assertFalse(is_due_today(weekly, at(2026, 12, 18, 6, 59)))
        self.assertFalse(is_due_today(weekly, at(2026, 12, 17, 8)))
        monthly = self._schedule(frequency='monthly', month_day=31, days='4')
        for day, due in ((at(2026, 12, 31, 8), True), (at(2026, 12, 30, 8), False), (at(2026, 2, 28, 8), True),
                         (at(2026, 2, 27, 8), False), (at(2026, 11, 30, 8), True)):
            self.assertEqual(is_due_today(monthly, day), due, day)

    def test_periods_covered(self):
        now = at(2027, 1, 1, 7)
        self.assertEqual(self._schedule(frequency='monthly').period(now), (at(2026, 12, 1), at(2027, 1, 1), 'December 2026'))
        self.assertEqual(self._schedule(frequency='weekly').period(now)[:2], (at(2026, 12, 25), at(2027, 1, 1)))
        self.assertEqual(self._schedule().period(now)[:2], (at(2026, 12, 31, 7), None))

    def test_movements_report_covers_only_its_dates(self):
        self._entry('AAAU1111111', when=at(2026, 11, 30, 23, 59))
        self._entry('BBBU2222222', when=at(2026, 12, 1))
        self._entry('CCCU3333333', 'returned', at(2026, 12, 31, 23, 59), name='')
        self._entry('DDDU4444444', when=at(2027, 1, 1))
        self._entry('week.csv', 'imported', at(2026, 12, 5))
        dates = {'report': 'movements', 'from': '2026-12-01', 'to': '2026-12-31'}
        page = self.client.get(reverse('cms_report_view'), dates)
        csv = self.client.get(reverse('cms_report_view'), {**dates, 'export': 'csv'}).content.decode('utf-8-sig')
        self.assertEqual(page['X-Frame-Options'], 'SAMEORIGIN')
        for text in (page.content.decode(), csv):
            for code, shown in (('AAAU1111111', False), ('BBBU2222222', True), ('CCCU3333333', True),
                                ('DDDU4444444', False), ('week.csv', False)):
                self.assertEqual(code in text, shown, code)
        self.assertContains(page, 'Ana B')

    def test_yard_report_for_past_dates(self):
        box = CmsContainer.objects.create(code='SWLU1234567', yard=Yard.objects.get(code='PALISI'), status='full',
                                          owner=ShippingLine.objects.get(name='SWIRE'))
        CmsContainer.objects.filter(pk=box.pk).update(created_at=at(2026, 11, 10))
        new = '<b>New:</b> SWLU1234567'
        for month, shown in (('10', False), ('11', True)):
            page = self.client.get(reverse('cms_report_view'),
                                   {'report': 'yard', 'from': f'2026-{month}-01', 'to': f'2026-{month}-30'})
            self.assertEqual(new in page.content.decode(), shown)
        self.assertContains(self.client.get(reverse('cms_report_view') + '?report=yard&export=csv'), 'SWLU1234567')

    def test_movements_email(self):
        self._entry('BBBU2222222')
        self.assertEqual(send(self._schedule(name='Daily moves', report='movements')), 'Sent to a@example.com')
        msg = mail.outbox[0]
        self.assertIn('Daily moves, the last 24 hours: 0 arrived, 1 transferred, 0 returned', msg.subject)
        self.assertIn(b'BBBU2222222', msg.attachments[0][1] if isinstance(msg.attachments[0][1], bytes)
                      else msg.attachments[0][1].encode())
