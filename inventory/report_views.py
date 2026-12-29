"""CMS Reports page (admins only): open a report for any dates, and set up the ones emailed on a timetable."""
from datetime import date, datetime, time, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.gzip import gzip_page
from django.views.decorators.http import require_POST, require_safe

from . import cms_notify, movements_report, yard_report
from .container_report import active_csv
from .forms import EmailScheduleForm
from .models import CmsEmailSettings, EmailSchedule
from .views import role_required


def _dates(request):
    """(from, to) picked on the page; the last 7 days if missing or not dates."""
    today = timezone.localdate()
    try:
        start, end = (date.fromisoformat(request.GET.get(k, '')) for k in ('from', 'to'))
    except ValueError:
        return today - timedelta(days=6), today
    return (start, end) if start <= end else (end, start)


@gzip_page
@login_required
@role_required('admin')
@require_safe
def reports(request):
    today = timezone.localdate()
    start, end = _dates(request)
    report = request.GET.get('report')
    last_month = today.replace(day=1) - timedelta(days=1)
    params = request.GET.copy()
    params['report'] = report = report if report in dict(EmailSchedule.REPORTS) else EmailSchedule.REPORT_MOVEMENTS
    params['from'], params['to'] = start.isoformat(), end.isoformat()
    return render(request, 'cms/reports.html', {
        'schedules': EmailSchedule.objects.all(), 'reports': EmailSchedule.REPORTS, 'report': report,
        'from': start, 'to': end, 'query': params.urlencode(),
        'ranges': [('Today', today, today), ('Last 7 days', today - timedelta(days=6), today),
                   ('This month', today.replace(day=1), today), ('Last month', last_month.replace(day=1), last_month)],
        'notify': CmsEmailSettings.load(),
    })


@gzip_page
@login_required
@role_required('admin')
@require_safe
@xframe_options_sameorigin
def report_view(request):
    """One report for the dates picked: shown inside the Reports page, or downloaded as CSV."""
    start, end = _dates(request)
    midnight = lambda d: timezone.make_aware(datetime.combine(d, time.min))
    label = f'{start:%d %b %Y}' if start == end else f'{start:%d %b %Y} to {end:%d %b %Y}'
    period = (midnight(start), midnight(end + timedelta(days=1)), label)
    if request.GET.get('report') == EmailSchedule.REPORT_YARD:
        name, template = 'Yard report', 'emails/yard_report.html'
        ctx = yard_report.build_context(period=period)
        ctx['schedule'] = {'name': name}
        content = lambda: active_csv(ctx['active'])
    else:
        name, template = 'Movements report', 'emails/movements_report.html'
        ctx = movements_report.build_context(period, name)
        content = lambda: cms_notify.items_csv(ctx['all_rows'])
    if request.GET.get('export') == 'csv':
        response = HttpResponse(content(), content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{name.lower().replace(" ", "-")}-{start}-to-{end}.csv"'
        return response
    ctx['on_page'] = True
    return HttpResponse(render_to_string(template, ctx))


@login_required
@role_required('admin')
def schedule_edit(request, pk=None):
    schedule = get_object_or_404(EmailSchedule, pk=pk) if pk else None
    initial = {} if schedule else {'sender': CmsEmailSettings.load().sender, 'name': 'Container report'}
    form = EmailScheduleForm(request.POST or None, instance=schedule, initial=initial)
    for name, field in form.fields.items():   # the look of the other CMS forms
        if name not in ('days', 'enabled'):
            field.widget.attrs.setdefault('class', 'cms-input')
            if name in ('name', 'report', 'recipients', 'sender'):
                field.widget.attrs['style'] = 'width:100%'
    if request.method == 'POST' and form.is_valid():
        saved = form.save()
        messages.success(request, f'{saved.name} saved. {saved.get_frequency_display()} at {saved.send_time:%I:%M %p}, '
                                  f'{saved.days_display()}.' + ('' if saved.enabled else ' It is turned off.'))
        return redirect('cms_reports')
    return render(request, 'cms/report_form.html', {'form': form, 'schedule': schedule})


@login_required
@role_required('admin')
@require_safe
def schedule_preview(request, pk):
    """The email as it would be sent now (nothing is sent)."""
    message = yard_report.build_message(get_object_or_404(EmailSchedule, pk=pk))
    return HttpResponse(next(content for content, kind in message.alternatives if kind == 'text/html'))


@login_required
@role_required('admin')
@require_POST
def schedule_send(request, pk):
    schedule = get_object_or_404(EmailSchedule, pk=pk)
    try:
        messages.success(request, f'{schedule}: {yard_report.send(schedule)}')
    except Exception as exc:     # kept on the schedule by send()
        messages.error(request, f'{schedule}: sending failed — {exc}')
    return redirect('cms_reports')


@login_required
@role_required('admin')
@require_POST
def schedule_delete(request, pk):
    schedule = get_object_or_404(EmailSchedule, pk=pk)
    schedule.delete()
    messages.success(request, f'{schedule.name} deleted. It will not be sent again.')
    return redirect('cms_reports')
