"""The movements report: everything done in the CMS over a period, by action, by person and by day,
taken from the CMS audit log. Emailed by a schedule (EmailSchedule) or opened on the CMS Reports page."""
from collections import Counter

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from .cms_notify import items, items_csv
from .models import CmsAuditLog
from .yard_report import _bars, use_cms_mailbox

MAX_ROWS = 60       # listed in the report; the CSV has every one
TOP_STAFF = 10
LEFT_OUT = ('exported', 'imported')   # an import's containers each have their own entry


def build_context(period, name='Movements report'):
    start, end, label = period
    entries = CmsAuditLog.objects.filter(created_at__gte=start).exclude(action__in=LEFT_OUT)
    if end:
        entries = entries.filter(created_at__lt=end)
    rows = items(list(entries.order_by('created_at', 'pk')))
    actions = Counter(r['entry'].action for r in rows)
    staff = Counter(r['staff'] for r in rows).most_common()
    others = sum(n for _, n in staff[TOP_STAFF:])
    days = {}
    for r in rows:
        days[r['when'].date()] = days.get(r['when'].date(), 0) + 1
    labels = dict(CmsAuditLog.ACTION_CHOICES)
    busiest = max(days.items(), key=lambda d: d[1]) if days else None
    points = []
    if rows:
        points.append(f"{len(rows)} change{'s' if len(rows) != 1 else ''} to "
                      f"{len({r['code'] for r in rows})} records, by {len(staff)} "
                      f"{'person' if len(staff) == 1 else 'people'}.")
        if len(days) > 1:
            points.append(f'Busiest day: {busiest[0]:%A %d %B}, with {busiest[1]}.')
    return {
        'name': name, 'period_label': label, 'now': timezone.localtime(), 'points': points,
        'tiles': [('Arrived', actions['container_added'] + actions['devanned']), ('Transferred', actions['transferred']),
                  ('Returned', actions['returned']), ('Deleted', actions['container_deleted']), ('All changes', len(rows))],
        'charts': [('By action', _bars([(labels.get(a, a), n) for a, n in actions.most_common()])),
                   ('By staff', _bars(staff[:TOP_STAFF] + ([('Others', others)] if others else [])))],
        'rows': rows[::-1][:MAX_ROWS], 'all_rows': rows, 'more': max(len(rows) - MAX_ROWS, 0),
        'cms_link': settings.SITE_URL + reverse('cms_audit_log') if settings.SITE_URL else '',
    }


def build_message(schedule):
    ctx = build_context(schedule.period(), schedule.name)
    counts = dict(ctx['tiles'])
    subject = (f"{schedule.name}, {ctx['period_label']}: {counts['Arrived']} arrived, "
               f"{counts['Transferred']} transferred, {counts['Returned']} returned")
    msg = EmailMultiAlternatives(' '.join(subject.split()), render_to_string('emails/movements_report.txt', ctx),
                                 from_email=schedule.sender or schedule.DEFAULT_SENDER, to=schedule.recipient_list())
    use_cms_mailbox(msg)
    msg.attach_alternative(render_to_string('emails/movements_report.html', ctx), 'text/html')
    msg.attach(f"movements-{ctx['now']:%Y-%m-%d}.csv", items_csv(ctx['all_rows']), 'text/csv')
    return msg
