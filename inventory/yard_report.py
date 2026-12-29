"""The container yard report emailed by the schedules set up on the CMS Reports page (EmailSchedule),
and the sending of every scheduled report.

A short summary first (numbers and key points), then charts: containers per yard, overdue
containers per shipping line and the full / storage / empty mix. Every container is in the attached CSV.
"""
from calendar import monthrange
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from .container_report import active_csv
from .models import CmsContainer, ContainerReturn, EmailSchedule, Yard

TOP_YARDS = 8       # the yard chart shows the biggest yards; the rest are added up as "Other yards"
LIST_MAX = 5        # new and returned containers listed by name; the CSV has them all
# Full / Storage / Empty in the status bar: the first three slots of the validated categorical palette.
STATUS_PARTS = [('full', 'Full', '#257de0'), ('storage', 'Storage', '#f47230'), ('empty', 'Empty', '#00b894')]


BAR_SPAN = 85       # the longest bar takes this % of the row; the rest keeps its number beside the bar end


def _bars(rows):
    """[(label, value)] -> rows with each bar's width as a share of the largest, and the space after it."""
    top = max((v for _, v in rows), default=0)
    out = []
    for label, v in rows:
        width = max(1, round(BAR_SPAN * v / top)) if v else 0
        out.append({'label': label, 'value': v, 'width': width, 'rest': 100 - width})
    return out


def build_context(covers_days=1, now=None, period=None):
    """`period` is (start, end or None for now, wording); without it, the last `covers_days` days."""
    now = now or timezone.localtime()
    since, until, period_label = period or (
        now - timedelta(days=covers_days), None, 'the last 24 hours' if covers_days == 1 else f'the last {covers_days} days')
    active = list(CmsContainer.objects.filter(returned=False).select_related('yard', 'owner')
                  .order_by('arrival_date', 'code'))

    # Containers in each yard (every active yard is listed, even with none).
    yards = {y.pk: {'yard': y.code, 'full': 0, 'storage': 0, 'empty': 0, 'total': 0}
             for y in Yard.objects.filter(is_active=True)}
    for c in active:
        row = yards.setdefault(c.yard_id, {'yard': c.yard.code, 'full': 0, 'storage': 0, 'empty': 0, 'total': 0})
        row[c.status] += 1
        row['total'] += 1
    yard_rows = sorted(yards.values(), key=lambda r: (-r['total'], r['yard']))

    new = list(CmsContainer.objects.filter(created_at__gte=since).select_related('yard', 'owner')
               .order_by('created_at'))
    if until:
        new = [c for c in new if c.created_at < until]
    returned = list(ContainerReturn.objects.filter(
        Q(returned_date__gte=since.date()) | Q(returned_date__isnull=True, created_at__gte=since))
        .select_related('container__owner', 'yard').order_by('returned_date', 'created_at'))
    if until:   # the end is the midnight after the last day
        returned = [r for r in returned if (r.returned_date < until.date() if r.returned_date else r.created_at < until)]
    empties = sorted((c for c in active if c.status == CmsContainer.STATUS_EMPTY),
                     key=lambda c: (c.yard.code, c.arrival_date or now.date(), c.code))

    # Overdue containers, grouped by the shipping line that owns them, worst first.
    by_line = {}
    for c in active:
        if c.is_overdue:
            by_line.setdefault(c.owner.name, []).append(c)
    overdue = [{'line': line, 'containers': sorted(boxes, key=lambda c: (c.days_left, c.code))}
               for line, boxes in sorted(by_line.items(), key=lambda kv: (-len(kv[1]), kv[0]))]

    total = len(active)
    overdue_total = sum(len(g['containers']) for g in overdue)
    status = {key: sum(r[key] for r in yard_rows) for key in ('full', 'storage', 'empty')}

    # Charts (plain HTML bars, so they show in every email program).
    shown = [r for r in yard_rows if r['total']][:TOP_YARDS]
    rest = sum(r['total'] for r in yard_rows[len(shown):])
    yard_chart = _bars([(r['yard'], r['total']) for r in shown] + ([('Other yards', rest)] if rest else []))
    overdue_chart = _bars([(g['line'], len(g['containers'])) for g in overdue])
    mix = [(label, status[key], colour) for key, label, colour in STATUS_PARTS if status[key]]
    status_mix = [{'label': label, 'value': n, 'colour': colour, 'percent': round(100 * n / total)}
                  for label, n, colour in mix] if total else []
    if status_mix:  # the blocks fill the bar exactly
        status_mix[-1]['percent'] = 100 - sum(p['percent'] for p in status_mix[:-1])

    points = []
    if shown:
        top = shown[0]
        points.append(f"{top['yard']} holds the most: {top['total']} of {total} "
                      f"({round(100 * top['total'] / total)}%).")
    if overdue:
        worst = overdue[0]
        points.append(f"{overdue_total} of {total} are past their return date "
                      f"({round(100 * overdue_total / total)}%). {worst['line']} has the most: "
                      f"{len(worst['containers'])}.")
    else:
        points.append('Nothing is overdue.')
    if empties:
        empty_yard = max(((r['yard'], r['empty']) for r in yard_rows), key=lambda t: t[1])
        points.append(f"{len(empties)} empt{'y is' if len(empties) == 1 else 'ies are'} waiting to go back, "
                      f"most at {empty_yard[0]} ({empty_yard[1]}).")

    site = settings.SITE_URL
    return {
        'now': now,
        'since': since,
        'period_label': period_label,
        'yards': yard_rows,
        'yard_chart': yard_chart,
        'overdue_chart': overdue_chart,
        'status_mix': status_mix,
        'points': points,
        'list_max': LIST_MAX,
        'new_more': max(len(new) - LIST_MAX, 0),
        'returned_more': max(len(returned) - LIST_MAX, 0),
        'tiles': [('In yards', total, False), ('New', len(new), False), ('Returned', len(returned), False),
                  ('Empties', len(empties), False), ('Overdue', overdue_total, True)],
        'total': total,
        'new': new,
        'returned': returned,
        'empties': empties,
        'overdue': overdue,
        'overdue_total': overdue_total,
        'active': active,
        'links': {
            'cms': site + reverse('cms_dashboard') + '?yard=all' if site else '',
            'overdue': site + reverse('cms_dashboard') + '?yard=all&due=overdue' if site else '',
        },
    }


def use_cms_mailbox(msg):
    """Send from the CMS mailbox itself when that is the sender (other senders keep going through the usual one)."""
    from .models import CmsEmailSettings
    if msg.from_email.lower() == CmsEmailSettings.load().sender.lower():
        msg.mailbox = msg.from_email


def build_message(schedule):
    if schedule.report == EmailSchedule.REPORT_MOVEMENTS:
        from . import movements_report
        return movements_report.build_message(schedule)
    ctx = build_context(period=schedule.period())
    ctx['schedule'] = schedule
    subject = (f"{schedule.name} {ctx['now']:%a %d %b %Y}: {ctx['total']} in yards, "
               f"{len(ctx['new'])} new, {len(ctx['returned'])} returned")
    if ctx['overdue_total']:
        subject += f", {ctx['overdue_total']} overdue"
    msg = EmailMultiAlternatives(subject, render_to_string('emails/yard_report.txt', ctx),
                                 from_email=schedule.sender or EmailSchedule.DEFAULT_SENDER,
                                 to=schedule.recipient_list())
    use_cms_mailbox(msg)
    msg.attach_alternative(render_to_string('emails/yard_report.html', ctx), 'text/html')
    msg.attach(f"containers-{ctx['now']:%Y-%m-%d}.csv", active_csv(ctx['active']), 'text/csv')
    return msg


def send(schedule):
    """Send this schedule's report now. Returns a short result line; also kept on the schedule."""
    recipients = schedule.recipient_list()
    if not recipients:
        result = 'Skipped: no recipients'
    else:
        try:
            build_message(schedule).send()
        except Exception as exc:
            schedule.last_result = f'Failed: {exc}'[:255]
            schedule.save(update_fields=['last_result'])
            raise
        result = f'Sent to {", ".join(recipients)}'
        schedule.last_sent_at = timezone.now()
    schedule.last_result = result[:255]
    schedule.save(update_fields=['last_sent_at', 'last_result'])
    return result


def is_due_today(schedule, now=None):
    """Whether today is one of its days and its time has come. A schedule set up after today's
    time starts tomorrow, so saving it doesn't send it straight away."""
    now = now or timezone.localtime()
    if not schedule.enabled:
        return False
    if schedule.frequency == EmailSchedule.MONTHLY:
        if now.day != min(schedule.month_day, monthrange(now.year, now.month)[1]):
            return False
    elif str(now.weekday()) not in schedule.day_list():
        return False
    send_at = now.replace(hour=schedule.send_time.hour, minute=schedule.send_time.minute, second=0, microsecond=0)
    return now >= send_at and timezone.localtime(schedule.created_at) <= send_at
