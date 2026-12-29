"""Emails about CMS changes: who is told, what the email says, and that none is lost or sent twice."""
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail import EmailMessage
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ahliki_ims.mail import GraphEmailBackend

from . import cms_notify
from .models import AuditLog, CmsAuditLog, CmsContainer, CmsEmail, CmsEmailSettings, ShippingLine, Yard


@override_settings(SITE_URL='https://ims.example.com')
class NotifyTests(TestCase):
    def setUp(self):
        self.broker = User.objects.create_user('broker', password='pw', first_name='Ana', last_name='B')
        self.broker.profile.role = 'custom_broker'
        self.broker.profile.save()
        self.client.force_login(self.broker)
        self.hq, self.palisi = Yard.objects.get(code=Yard.HQ), Yard.objects.get(code='PALISI')
        self.box = CmsContainer.objects.create(code='SWLU1234567', description='Rice <b>& flour', yard=self.palisi,
                                               owner=ShippingLine.objects.get(name='SWIRE'), status='full')
        self.conf = CmsEmailSettings.objects.create(pk=1, recipients='one@example.com\ntwo@example.com')

    @contextmanager
    def sending(self):
        """Emails go out as soon as the change is saved, without the background thread."""
        with mock.patch.object(cms_notify, '_start', lambda request, batch: cms_notify.send_batch(batch)), \
                self.captureOnCommitCallbacks(execute=True):
            yield

    def _transfer(self):
        return self.client.post(reverse('cms_container_transfer', args=[self.box.pk]), {
            'to_yard': self.hq.pk, 'transferred_date': timezone.localdate().isoformat(), 'driver': 'Sione',
            'staff_name': 'Ana B', 'note': ''})

    def test_a_change_is_saved_even_if_the_email_part_is_broken(self):
        def broken():   # a real database error, as when the tables are missing
            with connection.cursor() as cursor:
                cursor.execute('SELECT * FROM no_such_table')
        with mock.patch.object(CmsEmailSettings, 'load', broken), self.assertLogs('inventory.cms_notify', 'ERROR'):
            self._transfer()
        self.box.refresh_from_db()
        self.assertEqual(self.box.yard, self.hq)
        self.assertEqual(CmsAuditLog.objects.count(), 1)

    def test_a_move_is_emailed_with_who_what_and_when(self):
        with self.sending():
            self._transfer()
        msg, = mail.outbox
        self.assertEqual((msg.from_email, msg.mailbox, msg.to),
                         ('cms@ahliki.com', 'cms@ahliki.com', ['one@example.com', 'two@example.com']))
        self.assertIn('Transferred: SWLU1234567', msg.subject)
        when = timezone.localtime(CmsAuditLog.objects.get().created_at)
        for body in (msg.body, msg.alternatives[0][0]):
            for text in ('SWLU1234567', 'Transferred', 'Ana B', 'broker', 'Sione', 'PALISI', self.hq.code, 'SWIRE',
                         f'{when:%d %b %Y}', f'{when:%I:%M %p}'.lstrip('0'),
                         f'https://ims.example.com/cms/containers/{self.box.pk}/'):
                self.assertIn(text, body)
        self.assertIn('Rice &lt;b&gt;&amp; flour', msg.alternatives[0][0])
        row = CmsEmail.objects.get()
        self.assertIsNotNone(row.sent_at)
        self.assertEqual(row.sent_to, 'one@example.com, two@example.com')
        self.assertFalse(AuditLog.objects.filter(object_type='Cms email').exists())

    def test_a_deleted_container_keeps_its_details(self):
        with self.sending():
            self.client.post(reverse('cms_container_delete', args=[self.box.pk]))
        for text in ('Container deleted', 'Rice', 'PALISI', 'SWIRE'):
            self.assertIn(text, mail.outbox[0].body)

    def test_an_import_is_one_email(self):
        text = ('Container Code,Yard,Status,Owned,Returned\n'
                + ''.join(f'PFLU765432{i},PALISI,EMPTY,PFL,No\n' for i in range(5)))
        self.client.post(reverse('cms_container_import'), {'file': SimpleUploadedFile('week.csv', text.encode())})
        with self.sending():
            self.client.post(reverse('cms_container_import'), {'confirm': '1'})
        self.assertEqual(sum('PFLU7654320' in m.body for m in mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertIn('PFLU7654324', msg.body)
        self.assertEqual(msg.attachments[0][2], 'text/csv')

    def test_whole_import_in_one_batch_with_its_summary(self):
        text = 'Container Code,Yard,Status,Owned\nPFLU7654321,PALISI,EMPTY,PFL\nPFLU7654322,PALISI,EMPTY,PFL\n'
        self.client.post(reverse('cms_container_import'), {'file': SimpleUploadedFile('week.csv', text.encode())})
        self.client.post(reverse('cms_container_import'), {'confirm': '1'})
        batch, = set(CmsEmail.objects.values_list('batch', flat=True))
        self.assertTrue(cms_notify.send_batch(batch))
        self.assertIn('CSV import: 2 container changes by Ana B', mail.outbox[0].subject)
        self.assertIn('Imported week.csv', mail.outbox[0].body)

    def test_nothing_is_sent_when_off_unticked_or_without_recipients(self):
        for change in ({'enabled': False}, {'actions': 'returned'}, {'recipients': ''}):
            with self.subTest(change):
                CmsEmailSettings.objects.filter(pk=1).update(
                    **{'enabled': True, 'actions': 'transferred', 'recipients': 'a@example.com', **change})
                CmsContainer.objects.filter(pk=self.box.pk).update(yard=self.palisi)
                with self.sending():
                    self._transfer()
                self.assertFalse(CmsEmail.objects.exists())
        CmsEmailSettings.objects.all().delete()
        with self.sending():
            self._transfer()
        self.assertEqual(mail.outbox, [])

    def test_a_failed_email_does_not_stop_the_work_and_is_tried_again(self):
        with mock.patch('django.core.mail.EmailMultiAlternatives.send', side_effect=RuntimeError('mailbox missing')), \
                self.assertLogs('inventory.cms_notify', 'WARNING'), self.sending():
            self._transfer()
        self.box.refresh_from_db()
        self.assertEqual(self.box.yard, self.hq)
        row = CmsEmail.objects.get()
        self.assertEqual((row.sent_at, row.attempts, row.error), (None, 1, 'mailbox missing'))
        self.conf.refresh_from_db()
        self.assertIn('mailbox missing', self.conf.last_result)
        CmsEmail.objects.update(created_at=timezone.now() - timedelta(minutes=5))
        cms_notify.send_waiting()                     # too soon to try again
        self.assertEqual(mail.outbox, [])
        CmsEmail.objects.update(next_try_at=timezone.now())
        cms_notify.send_waiting()
        cms_notify.send_waiting()
        self.assertEqual(len(mail.outbox), 1)

    def test_two_processes_send_it_once(self):
        self._transfer()
        batch = CmsEmail.objects.get().batch
        CmsEmail.objects.update(claimed_at=timezone.now())     # another process has it
        self.assertFalse(cms_notify.send_batch(batch))
        CmsEmail.objects.update(claimed_at=timezone.now() - timedelta(minutes=11))   # it was cut off
        self.assertTrue(cms_notify.send_batch(batch))
        self.assertFalse(cms_notify.send_batch(batch))
        self.assertEqual(len(mail.outbox), 1)

    def test_one_background_thread_for_each_click(self):
        request = SimpleNamespace()
        with mock.patch.object(cms_notify.threading, 'Thread') as thread:
            cms_notify._start(request, 'x')
            cms_notify._start(request, 'x')
        thread.assert_called_once()

    def test_admin_settings_test_email_and_sent_list(self):
        self.client.force_login(User.objects.create_superuser('root', 'root@example.com', 'pw'))
        CmsEmailSettings.objects.all().delete()
        url = reverse('admin:inventory_cmsemailsettings_change', args=[1])
        self.assertRedirects(self.client.get(reverse('admin:inventory_cmsemailsettings_changelist')), url)
        page = self.client.get(url)
        self.assertContains(page, 'value="cms@ahliki.com"')
        self.assertContains(page, 'Save and send a test email')
        data = {'enabled': 'on', 'sender': 'cms@ahliki.com', 'recipients': 'a@example.com, b@example.com',
                'actions': ['transferred', 'returned']}
        self.client.post(url, {**data, '_test': '1'})
        conf = CmsEmailSettings.load()
        self.assertEqual((conf.recipient_list(), conf.action_list()),
                         (['a@example.com', 'b@example.com'], ['transferred', 'returned']))
        self.assertTrue(mail.outbox[0].subject.startswith('[TEST]'))
        self.assertEqual(mail.outbox[0].to, ['a@example.com', 'b@example.com'])
        self.assertContains(self.client.post(url, {**data, 'recipients': 'nope'}), 'is not an email address')
        self.assertContains(self.client.get(reverse('admin:inventory_cmsemailsettings_preview')), 'TEST1234567')
        self._transfer()
        batch = CmsEmail.objects.get()
        cms_notify.send_batch(batch.batch)
        sent = reverse('admin:inventory_cmsemail_changelist')
        self.assertContains(self.client.get(sent), 'SWLU1234567')
        self.client.post(sent, {'action': 'send_again', '_selected_action': [batch.pk]})
        self.assertTrue(cms_notify.send_batch(batch.batch))


@override_settings(MS_GRAPH_TENANT_ID='t', MS_GRAPH_CLIENT_ID='c', MS_GRAPH_CLIENT_SECRET='s', MS_GRAPH_SENDER='ims@example.com')
class MailboxTests(SimpleTestCase):
    def _send(self, mailbox=''):
        msg = EmailMessage('s', 'b', from_email='cms@example.com', to=['a@example.com'])
        if mailbox:
            msg.mailbox = mailbox
        with mock.patch('ahliki_ims.mail._post') as post, \
                mock.patch.object(GraphEmailBackend, '_access_token', return_value='x'):
            GraphEmailBackend().send_messages([msg])
        return post.call_args[0][0], post.call_args[0][1].decode()

    def test_goes_through_the_mailbox_named_on_the_message(self):
        url, body = self._send('cms@example.com')
        self.assertTrue(url.endswith('/users/cms%40example.com/sendMail'))
        self.assertNotIn('"from"', body)

    def test_other_mail_still_goes_through_the_usual_mailbox(self):
        url, body = self._send()
        self.assertTrue(url.endswith('/users/ims%40example.com/sendMail'))
        self.assertIn('"from"', body)


@override_settings(EMAIL_BACKEND='ahliki_ims.mail.NotSetUpEmailBackend', MS_GRAPH_TENANT_ID='t', MS_GRAPH_CLIENT_ID='c',
                   MS_GRAPH_CLIENT_SECRET='')
class NotSetUpTests(TestCase):
    def test_the_test_email_says_what_is_missing(self):
        self.client.force_login(User.objects.create_superuser('boss', password='pw'))
        CmsEmailSettings.objects.create(pk=1, recipients='one@example.com')
        page = self.client.post(reverse('admin:inventory_cmsemailsettings_change', args=[1]), {
            'enabled': 'on', 'sender': 'cms@ahliki.com', 'recipients': 'one@example.com', 'actions': ['transferred'],
            '_test': '1'}, follow=True)
        self.assertContains(page, 'Missing settings: MS_GRAPH_CLIENT_SECRET.')
        self.assertNotContains(page, 'a test email was sent')
