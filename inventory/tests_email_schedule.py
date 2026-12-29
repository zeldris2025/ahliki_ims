from datetime import datetime, time, timedelta

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import scheduler
from .models import CmsContainer, ContainerReturn, EmailSchedule, ScheduledRun, ShippingLine, Yard
from .yard_report import build_context, is_due_today, send


@override_settings(SITE_URL='https://ims.example.com', EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class EmailScheduleTests(TestCase):
    def setUp(self):
        self.swire = ShippingLine.objects.get(name='SWIRE')
        self.swire.return_days = 10
        self.swire.save()
        self.pfl = ShippingLine.objects.get(name='PFL')
        self.pfl.return_days = 14
        self.pfl.save()
        self.hq = Yard.objects.get(code='HQ-ALW-VAI')
        self.palisi = Yard.objects.get(code='PALISI')
        today = timezone.localdate()
        self.late = CmsContainer.objects.create(code='LATE1234567', yard=self.hq, status='full', owner=self.swire,
                                                arrival_date=today - timedelta(days=15))
        CmsContainer.objects.create(code='PFLL1234567', yard=self.palisi, status='empty', owner=self.pfl,
                                    arrival_date=today - timedelta(days=20))
        CmsContainer.objects.create(code='EMPT1234567', yard=self.hq, status='empty', owner=self.swire,
                                    arrival_date=today - timedelta(days=2))
        old = CmsContainer.objects.create(code='GONE1234567', yard=self.palisi, status='empty', owner=self.swire,
                                          arrival_date=today - timedelta(days=9), returned=True)
        ContainerReturn.objects.create(container=old, yard=self.palisi, status='empty', returned_date=today,
                                       driver='Tavita')
        # Added long ago: not "new".
        CmsContainer.objects.filter(code='PFLL1234567').update(created_at=timezone.now() - timedelta(days=20))
        self.schedule = EmailSchedule.objects.create(recipients='boss@example.com, broker@example.com')

    def test_report_has_every_section(self):
        ctx = build_context(1)
        yards = {r['yard']: r for r in ctx['yards']}
        self.assertEqual((yards['HQ-ALW-VAI']['total'], yards['HQ-ALW-VAI']['empty']), (2, 1))
        self.assertEqual(yards['PALISI']['total'], 1)
        self.assertEqual(ctx['total'], 3)
        self.assertEqual(sorted(c.code for c in ctx['new']), ['EMPT1234567', 'GONE1234567', 'LATE1234567'])
        self.assertEqual([r.container.code for r in ctx['returned']], ['GONE1234567'])
        self.assertEqual(sorted(c.code for c in ctx['empties']), ['EMPT1234567', 'PFLL1234567'])
        self.assertEqual([(g['line'], [c.code for c in g['containers']]) for g in ctx['overdue']],
                         [('PFL', ['PFLL1234567']), ('SWIRE', ['LATE1234567'])])

    def test_summary_and_charts(self):
        ctx = build_context(1)
        self.assertEqual([t[:2] for t in ctx['tiles']],
                         [('In yards', 3), ('New', 3), ('Returned', 1), ('Empties', 2), ('Overdue', 2)])
        self.assertEqual([(b['label'], b['value'], b['width']) for b in ctx['yard_chart']],
                         [('HQ-ALW-VAI', 2, 85), ('PALISI', 1, 42)])
        self.assertEqual([(b['label'], b['value']) for b in ctx['overdue_chart']], [('PFL', 1), ('SWIRE', 1)])
        self.assertEqual([(p['label'], p['value'], p['percent']) for p in ctx['status_mix']],
                         [('Full', 1, 33), ('Empty', 2, 67)])
        self.assertIn('2 of 3 are past their return date (67%). PFL has the most: 1.', ctx['points'])

    def test_sent_from_the_cms_mailbox_with_csv(self):
        self.assertEqual(send(self.schedule), 'Sent to boss@example.com, broker@example.com')
        msg = mail.outbox[0]
        self.assertEqual((msg.from_email, msg.mailbox), ('cms@ahliki.com', 'cms@ahliki.com'))
        self.assertEqual(msg.to, ['boss@example.com', 'broker@example.com'])
        self.assertIn('2 overdue', msg.subject)
        html = msg.alternatives[0][0]
        for text in ('At a glance', 'Containers per yard', 'Overdue by shipping line', "What's in the yards",
                     '<b>Returned:</b> GONE1234567', 'https://ims.example.com/cms/'):
            self.assertIn(text, html)
        self.assertNotIn('PFLL1234567', html)      # a summary: single containers are only in the CSV
        self.assertEqual(msg.attachments[0][2], 'text/csv')
        self.schedule.refresh_from_db()
        self.assertIsNotNone(self.schedule.last_sent_at)

    def test_sends_on_its_days_after_its_time(self):
        s = self.schedule
        s.send_time = time(7, 0)
        s.created_at = timezone.make_aware(datetime(2026, 1, 1))
        monday_8am = timezone.make_aware(datetime(2026, 12, 14, 8, 0))
        self.assertTrue(is_due_today(s, monday_8am))
        self.assertFalse(is_due_today(s, monday_8am.replace(hour=6)))
        s.days = '1,2,3,4,5'    # not Monday
        self.assertFalse(is_due_today(s, monday_8am))
        s.days = '0'
        s.enabled = False
        self.assertFalse(is_due_today(s, monday_8am))

    def test_a_schedule_set_up_after_its_time_starts_tomorrow(self):
        s = self.schedule
        s.send_time = time(7, 0)
        s.created_at = timezone.make_aware(datetime(2026, 12, 14, 9, 30))
        self.assertFalse(is_due_today(s, timezone.make_aware(datetime(2026, 12, 14, 10, 0))))
        self.assertTrue(is_due_today(s, timezone.make_aware(datetime(2026, 12, 15, 7, 1))))

    def test_scheduler_sends_once_a_day(self):
        EmailSchedule.objects.filter(pk=self.schedule.pk).update(
            send_time=time(0, 0), created_at=timezone.now() - timedelta(days=2))
        scheduler.check()
        scheduler.check()
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(ScheduledRun.objects.get(job=f'email_schedule:{self.schedule.pk}').result.startswith('Sent'))

    def test_admin_add_preview_and_send_now(self):
        admin = User.objects.create_superuser('root', 'root@example.com', 'pw')
        self.client.force_login(admin)
        resp = self.client.post(reverse('admin:inventory_emailschedule_add'), {
            'name': 'Morning yard report', 'enabled': 'on', 'recipients': 'a@example.com\nb@example.com',
            'sender': 'agent@ahliki.com', 'send_time': '06:30', 'days': ['0', '1', '2', '3', '4'],
            'covers_days': '1', 'report': 'yard', 'frequency': 'daily', 'month_day': '1'})
        self.assertEqual(resp.status_code, 302)
        s = EmailSchedule.objects.get(name='Morning yard report')
        self.assertEqual((s.days, s.days_display(), s.recipient_list()),
                         ('0,1,2,3,4', 'Mon, Tue, Wed, Thu, Fri', ['a@example.com', 'b@example.com']))
        bad = self.client.post(reverse('admin:inventory_emailschedule_add'), {
            'name': 'x', 'recipients': 'not-an-address', 'sender': 'agent@ahliki.com', 'send_time': '06:30',
            'days': ['0'], 'covers_days': '1', 'report': 'yard', 'frequency': 'daily', 'month_day': '1'})
        self.assertContains(bad, 'is not an email address')
        self.assertContains(self.client.get(reverse('admin:inventory_emailschedule_preview', args=[s.pk])),
                            'Morning yard report')
        send_url = reverse('admin:inventory_emailschedule_send', args=[s.pk])
        self.assertContains(self.client.get(send_url), 'Yes, send it now')
        self.assertEqual(len(mail.outbox), 0)       # asking first sends nothing
        self.client.post(send_url)
        self.assertEqual(mail.outbox[0].to, ['a@example.com', 'b@example.com'])
