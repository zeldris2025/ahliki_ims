"""Emails staff about changes in the CMS: what changed on which container, who did it and when.

cms_audit.record() calls queue() for every CMS action. If that action is ticked in the admin (CMS email
notifications) a CmsEmail row is saved in the same database transaction, so an email is only ever sent for a
change that was really saved. A moment later a background thread sends it, so the person's page never waits
for the mail server. The scheduler retries anything left over: a failed send, or a restart in between.
"""
import csv
import io
import logging
import threading
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import connection, transaction
from django.db.models import F, Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from .models import CmsAuditLog, CmsContainer, CmsEmail, CmsEmailSettings, PendingContainer

logger = logging.getLogger(__name__)

WAIT_SECONDS = 2            # lets one click finish everything it saves, so it is all in one email
MAX_ATTEMPTS = 8            # waiting 2, 4, 8… minutes between them: about four hours in all
CLAIM_MINUTES = 10          # a send that has not finished by then was cut off, so another process takes it over
MAX_ROWS = 100              # listed in the email; the attached CSV has them all

GREEN, BLUE, AMBER, RED, GREY = '#1a7f4b', '#1f5fae', '#a15c00', '#b42323', '#4b5563'
COLOURS = {
    'pending_added': GREEN, 'container_added': GREEN, 'shipping_added': GREEN, 'devanned': GREEN,
    'transferred': BLUE, 'returned': BLUE, 'status_changed': AMBER, 'return_undone': AMBER,
    'pending_deleted': RED, 'container_deleted': RED, 'shipping_deleted': RED,
}
# For these the changes are simply the whole record, already shown as its details.
WHOLE_RECORD = {'pending_added', 'container_added', 'devanned', 'pending_deleted', 'container_deleted'}


# ── Queue ────────────────────────────────────────────────────────────────────

def queue(entry, request=None):
    """Line up an email for this audit log entry, if its action is one to email about.
    A problem here is logged and never stops the change itself from being saved."""
    if getattr(request, '_cms_email_failed', False):
        return
    try:
        with transaction.atomic():   # so an error undoes only this part, not the person's change
            _queue(entry, request)
    except Exception:
        logger.exception('CMS email for audit log entry %s could not be queued', entry.pk)
        if request is not None:   # an import makes hundreds of entries: log it once
            request._cms_email_failed = True


def _queue(entry, request):
    conf = getattr(request, '_cms_email_settings', None) or CmsEmailSettings.load()
    batch = getattr(request, '_cms_email_batch', None) or uuid.uuid4()
    if request is not None:   # a CSV import makes hundreds of entries: read the settings once
        request._cms_email_settings, request._cms_email_batch = conf, batch
    if not conf.wants(entry.action):
        return
    CmsEmail.objects.create(entry=entry, batch=batch)
    transaction.on_commit(lambda: _start(request, batch))


def _start(request, batch):
    """Send this batch in the background: one thread per click, however many entries it made."""
    if request is not None:
        if getattr(request, '_cms_email_started', False):
            return
        request._cms_email_started = True
    threading.Thread(target=_send_later, args=(batch,), name='cms-email', daemon=True).start()


def _send_later(batch):
    try:
        time.sleep(WAIT_SECONDS)
        send_batch(batch)
    except Exception:
        logger.exception('CMS email could not be sent; the scheduler will try again')
    finally:
        connection.close()


def send_waiting():
    """Called every minute by the scheduler: send what did not go out straight away."""
    now = timezone.now()
    waiting = CmsEmail.objects.filter(_ready(now), created_at__lt=now - timedelta(minutes=1))
    for batch in list(waiting.order_by().values_list('batch', flat=True).distinct()):
        try:
            send_batch(batch)
        except Exception:   # one bad email must not hold up the others
            logger.exception('CMS email batch %s could not be sent', batch)


def _ready(now):
    return (Q(sent_at__isnull=True, attempts__lt=MAX_ATTEMPTS)
            & (Q(claimed_at__isnull=True) | Q(claimed_at__lt=now - timedelta(minutes=CLAIM_MINUTES)))
            & (Q(next_try_at__isnull=True) | Q(next_try_at__lte=now)))


def send_batch(batch):
    """Send one batch as one email. Returns whether it was sent; a failure is kept and tried again later."""
    now = timezone.now()
    # Claimed in one statement, so two processes can never send the same one.
    if not CmsEmail.objects.filter(_ready(now), batch=batch).update(claimed_at=now, attempts=F('attempts') + 1):
        return False
    claimed = CmsEmail.objects.filter(batch=batch, claimed_at=now, sent_at__isnull=True)
    rows = list(claimed.select_related('entry').order_by('entry_id'))
    conf = CmsEmailSettings.load()
    if not conf.enabled or not conf.recipient_list():
        claimed.update(claimed_at=None, attempts=MAX_ATTEMPTS, error='Not sent: the emails were turned off.')
        return False
    try:
        build_message([r.entry for r in rows], conf).send()
    except Exception as exc:
        attempts = max(r.attempts for r in rows)
        claimed.update(claimed_at=None, error=str(exc)[:500], next_try_at=now + timedelta(minutes=2 ** attempts))
        CmsEmailSettings.objects.filter(pk=conf.pk).update(last_result=f'Failed: {exc}'[:255])
        logger.warning('CMS email failed (attempt %s of %s): %s', attempts, MAX_ATTEMPTS, exc)
        return False
    sent_to = ', '.join(conf.recipient_list())
    claimed.update(claimed_at=None, sent_at=timezone.now(), sent_to=sent_to, error='')
    CmsEmailSettings.objects.filter(pk=conf.pk).update(last_sent_at=timezone.now(), last_result=f'Sent to {sent_to}'[:255])
    return True


# ── The email ────────────────────────────────────────────────────────────────

def _recorded(entry, field):
    """A value from the entry itself, for a container that has since been deleted."""
    before, after = (entry.changes.get(field) or ['', ''])[:2]
    return after or before


def items(entries):
    """Everything an email or report shows about each entry."""
    def live(model, name, *related):
        return model.objects.select_related(*related).in_bulk(
            {e.object_id for e in entries if e.object_type == name and e.object_id})
    containers = live(CmsContainer, 'cmscontainer', 'yard', 'owner')
    pending = live(PendingContainer, 'pendingcontainer', 'owner')
    site = settings.SITE_URL
    out = []
    for e in entries:
        c = containers.get(e.object_id) if e.object_type == 'cmscontainer' else None
        p = pending.get(e.object_id) if e.object_type == 'pendingcontainer' else None
        link = ''
        if c:
            link = reverse('cms_container_edit', args=[c.pk])
            details = [('Yard', c.yard.code), ('Status', c.get_status_display()), ('Owned by', c.owner.name),
                       ('Vessel voyage', c.vessel_voyage),
                       ('Arrival date', f'{c.arrival_date:%d %b %Y}' if c.arrival_date else ''),
                       ('Return due', f'{c.return_due:%d %b %Y}' if c.return_due and not c.returned else ''),
                       ('Driver', c.driver), ('Note', c.note)]
        elif p:
            link = reverse('cms_pending_detail', args=[p.pk])
            details = [('List', 'Pending (not in a yard yet)'), ('Owned by', p.owner.name if p.owner else ''),
                       ('Vessel voyage', p.vessel_voyage), ('ETA', f'{p.eta:%d %b %Y}' if p.eta else ''), ('Note', p.note)]
        else:
            details = [(k, _recorded(e, k)) for k in e.changes if k not in ('Code', 'Description', 'Returned')] \
                if e.action in WHOLE_RECORD else []
        when = timezone.localtime(e.created_at)
        out.append({
            'entry': e, 'code': e.object_label or '—',
            'description': (c or p).description if (c or p) else _recorded(e, 'Description'),
            'action': e.get_action_display(), 'colour': COLOURS.get(e.action, GREY), 'summary': e.summary,
            'staff': e.full_name or e.username or 'System', 'username': e.username if e.full_name else '',
            'when': when, 'date': f'{when:%a %d %b %Y}', 'time': f'{when:%I:%M %p}'.lstrip('0'),
            'details': [(k, v) for k, v in details if v],
            'changes': [] if e.action in WHOLE_RECORD else
                       [(k, v[0] or '—', v[1] or '—') for k, v in e.changes.items()],
            'reference': f'CMS-{e.pk}' if e.pk else 'TEST', 'link': site + link if site and link else '',
        })
    return out


def _subject(rows, imported):
    if len(rows) == 1:
        r = rows[0]
        return f"{r['action']}: {r['code']}" + (f" ({r['description'][:60]})" if r['description'] else '')
    by = f"by {rows[0]['staff']}"
    if imported:
        return f'CSV import: {len(rows)} container changes {by}'
    actions = {r['action'] for r in rows}
    return f"{actions.pop() if len(actions) == 1 else 'CMS changes'}: {len(rows)} containers {by}"


def items_csv(rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['Reference', 'Date', 'Time', 'Container number', 'Description', 'Action', 'Details', 'Staff', 'Username',
                'Changes'])
    for r in rows:
        w.writerow([r['reference'], f"{r['when']:%d/%m/%Y}", r['time'], r['code'], r['description'], r['action'],
                    r['summary'], r['staff'], r['entry'].username,
                    '; '.join(f'{k}: {v[0] or "—"} → {v[1] or "—"}' for k, v in r['entry'].changes.items())])
    return out.getvalue().encode('utf-8-sig')   # BOM so Excel reads it as UTF-8


def build_message(entries, conf, test=False):
    """One entry: its full details. Several (an import, a bulk action): a table, with a CSV attached."""
    rows = items(entries)
    imported = next((r for r in rows if r['entry'].action == 'imported'), None)
    if imported and len(rows) > 1:   # the import's own entry is the headline, not another container
        rows.remove(imported)
    else:
        imported = None
    ctx = {'rows': rows[:MAX_ROWS], 'total': len(rows), 'more': max(len(rows) - MAX_ROWS, 0), 'one': rows[0] if len(rows) == 1 else None,
           'first': rows[0], 'imported': imported, 'test': test,
           'cms_link': settings.SITE_URL + reverse('cms_dashboard') if settings.SITE_URL else ''}
    subject = ('[TEST] ' if test else '') + '[Ah Liki CMS] ' + _subject(rows, imported)
    msg = EmailMultiAlternatives(' '.join(subject.split())[:200], render_to_string('emails/cms_notification.txt', ctx),
                                 from_email=conf.sender, to=conf.recipient_list())
    msg.mailbox = conf.sender   # sent from that mailbox itself, so it needs no "Send As" rights
    msg.attach_alternative(render_to_string('emails/cms_notification.html', ctx), 'text/html')
    if len(rows) > 1:
        msg.attach(f'cms-changes-{rows[0]["when"]:%Y-%m-%d-%H%M}.csv', items_csv(rows), 'text/csv')
    return msg


def test_message(conf, user):
    """An example transfer, to check the mailbox and the recipients. Nothing in the CMS is touched."""
    return build_message([CmsAuditLog(
        username=user.get_username(), full_name=user.get_full_name(), action='transferred', object_label='TEST1234567',
        summary='TEST1234567 transferred from PALISI to MATAUTU (an example, not a real container)',
        changes={'Description': ['', "40' dry, rice and flour"], 'Yard': ['PALISI', 'MATAUTU'],
                 'Driver': ['', 'Example Driver']})], conf, test=True)
