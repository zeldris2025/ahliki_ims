"""CMS — Container Management System for the customs broker.

Containers sitting in yards around Upolu, the shipping lines that own them and
their return deadlines, the history of boxes returned to the wharf, and the
Ah Liki Atlas map of every yard.
"""
import json
from collections import Counter
from datetime import date, datetime, time, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Count, Exists, IntegerField, OuterRef, ProtectedError, Q, Value, When
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.gzip import gzip_page
from django.views.decorators.http import require_POST, require_safe

from . import cms_audit, cms_csv
from .forms import (CmsContainerForm, ContainerReturnForm, ContainerTransferForm, DevanForm, PendingContainerForm,
                    ShippingLineForm)
from .models import CmsAuditLog, CmsContainer, ContainerReturn, Driver, PendingContainer, ShippingLine, Yard
from .views import role_required

CMS_ROLES = ('admin', 'manager', 'custom_broker')
PAGE_SIZE = 50
OWN_OWNER = 'ALW'   # Ah Liki's own containers
IMPORT_SESSION_KEY = 'cms_import_csv'
IMPORT_NAME_KEY = 'cms_import_name'
PENDING_SESSION_KEY = 'cms_pending_csv'
PENDING_NAME_KEY = 'cms_pending_name'
RETURNS_SESSION_KEY = 'cms_returns_csv'
RETURNS_NAME_KEY = 'cms_returns_name'

SORTS = {
    'code': 'code', '-code': '-code',
    'arrival': 'arrival_date', '-arrival': '-arrival_date',
    'yard': 'yard__sort_order', '-yard': '-yard__sort_order',
    'owner': 'owner__name', '-owner': '-owner__name',
    'status': 'status', '-status': '-status',
}


def _staff_name(user):
    return user.get_full_name() or user.username


def _safe_next(request, default):
    nxt = request.POST.get('next') or request.GET.get('next') or ''
    return nxt if nxt.startswith('/') and not nxt.startswith('//') else reverse(default)


def _drivers():
    """Drivers on the list in the admin, and every name used so far: suggestions for Return and Transfer."""
    names = CmsContainer.objects.exclude(driver='').order_by().values_list('driver', flat=True).union(
        ContainerReturn.objects.exclude(driver='').order_by().values_list('driver', flat=True),
        Driver.objects.filter(is_active=True).order_by().values_list('name', flat=True))
    return sorted(names, key=str.lower)


def _share_choices(form, yards, owners):
    """Fill the form's Yard and Owned dropdowns from lists already read, instead of asking again.
    What may be submitted is still checked against the form's own querysets."""
    for name, rows in (('yard', yards), ('owner', owners)):
        field = form.fields[name]
        field.choices = [('', field.empty_label)] + [(row.pk, str(row)) for row in rows]


def _page(request, rows, total=None):
    """The page asked for. `total` is how many rows there are, when that is already known."""
    paginator = Paginator(rows, PAGE_SIZE)
    if total is not None:
        paginator.count = total
    return paginator.get_page(request.GET.get('page'))


def _day_start(day):
    """Midnight at the start of `day`. Comparing times with it can use the index; __date can't."""
    return timezone.make_aware(datetime.combine(day, time.min))


def _due_q(kind, owners=None):
    """Q for containers whose return is overdue ('overdue') or due within 7 days ('week').
    Deadlines are arrival date + the owner's return days, so build one clause per owner.
    `owners`: the shipping lines, if they have been read already."""
    today = timezone.localdate()
    q = Q(pk__in=[])
    if owners is None:
        owners = ShippingLine.objects.filter(return_days__isnull=False)
    for owner in owners:
        if owner.return_days is None:
            continue
        overdue_before = today - timedelta(days=owner.return_days)
        if kind == 'overdue':
            q |= Q(owner=owner, arrival_date__lt=overdue_before)
        else:
            q |= Q(owner=owner, arrival_date__gte=overdue_before,
                   arrival_date__lte=overdue_before + timedelta(days=7))
    return q


# ── Containers home ─────────────────────────────────────────────────────────

ALL_YARDS = 'all'


def _home_yard(params, yards):
    """The yard picked in the dropdown: ?yard=<id>, ?yard=all for every yard, else HQ."""
    picked = params.get('yard', '').strip()
    if picked == ALL_YARDS:
        return None
    if picked.isdigit():
        return next((y for y in yards if y.pk == int(picked)), None)
    return next((y for y in yards if y.code == Yard.HQ), None)


def _home(request, add_form=None, status=200):
    """The CMS home: the containers in the yard picked (HQ unless another is chosen), each with
    Transfer and Return, and an Add container panel that slides in from the right."""
    # Read once and shared: the filter, the dropdowns and the deadlines all need them.
    yards, owners = list(Yard.objects.all()), list(ShippingLine.objects.all())
    active_yards = [y for y in yards if y.is_active]
    yard = _home_yard(request.GET, yards)
    q = request.GET.get('q', '').strip()
    overdue = request.GET.get('due') == 'overdue'
    qs = CmsContainer.objects.filter(returned=False).select_related('yard', 'owner')
    if yard:
        qs = qs.filter(yard=yard)
    for word in q.split():
        qs = qs.filter(Q(code__icontains=word) | Q(description__icontains=word) | Q(driver__icontains=word))
    if overdue:
        qs = qs.filter(_due_q('overdue', owners))
    # Ah Liki's own (ALW) boxes go to the end of the list.
    own_last = Case(When(owner__name__iexact=OWN_OWNER, then=Value(1)), default=Value(0),
                    output_field=IntegerField())
    by_yard = list(CmsContainer.objects.filter(returned=False).order_by().values('yard').annotate(
        n=Count('pk'), late=Count('pk', filter=_due_q('overdue', owners))))
    counts = {row['yard']: row['n'] for row in by_yard}
    total = sum(counts.values())
    known = None if q or overdue else counts.get(yard.pk, 0) if yard else total
    page = _page(request, qs.order_by(own_last, 'arrival_date', 'code'), known)
    params = request.GET.copy()
    params.pop('page', None)
    if add_form is None:
        add_form = CmsContainerForm(initial={'arrival_date': timezone.localdate(), 'yard': yard.pk if yard else None})
    _share_choices(add_form, active_yards, owners)
    return render(request, 'cms/home.html', {
        'page': page,
        'yard': yard,
        'yards': [(y, counts.get(y.pk, 0)) for y in yards if y.is_active or counts.get(y.pk)],
        'total': total,
        'overdue_total': sum(row['late'] for row in by_yard),
        'q': q,
        'overdue': overdue,
        'query': params.urlencode(),
        'add_form': add_form,
        'active_yards': active_yards,
        'today': timezone.localdate(),
        'staff_name': _staff_name(request.user),
        'drivers': _drivers(),
    }, status=status)


@gzip_page
@login_required
@role_required(*CMS_ROLES)
def dashboard(request):
    return _home(request)


# ── Containers ───────────────────────────────────────────────────────────────

def _filters_text(f):
    """The filters in use, as short text for the audit log."""
    return ', '.join(f'{k}={v}' for k, v in f.items() if v and k != 'sort') or 'no filters'


def _filtered_containers(params):
    qs = CmsContainer.objects.select_related('yard', 'owner')
    f = {k: params.get(k, '').strip() for k in
         ('q', 'yard', 'status', 'owner', 'returned', 'due', 'from', 'to', 'sort')}
    f['returned'] = f['returned'] or 'no'
    if f['q']:
        for word in f['q'].split():
            qs = qs.filter(Q(code__icontains=word) | Q(description__icontains=word) |
                           Q(vessel_voyage__icontains=word) | Q(note__icontains=word) |
                           Q(driver__icontains=word))
    if f['yard'].isdigit():
        qs = qs.filter(yard_id=f['yard'])
    if f['status'] in dict(CmsContainer.STATUS_CHOICES):
        qs = qs.filter(status=f['status'])
    if f['owner'].isdigit():
        qs = qs.filter(owner_id=f['owner'])
    if f['returned'] == 'no':
        qs = qs.filter(returned=False)
    elif f['returned'] == 'yes':
        qs = qs.filter(returned=True)
    if f['due'] in ('overdue', 'week'):
        qs = qs.filter(_due_q(f['due']), returned=False)
    for key, lookup in (('from', 'arrival_date__gte'), ('to', 'arrival_date__lte')):
        try:
            qs = qs.filter(**{lookup: date.fromisoformat(f[key])})
        except ValueError:
            f[key] = ''
    # Ah Liki's own (ALW) boxes always go to the end of the list, whatever the sort.
    own_last = Case(When(owner__name__iexact=OWN_OWNER, then=Value(1)), default=Value(0),
                    output_field=IntegerField())
    qs = qs.order_by(own_last, SORTS.get(f['sort'], 'arrival_date'), 'code')
    return qs, f


@login_required
@role_required(*CMS_ROLES)
def container_list(request):
    """CSV export of the containers (?export=csv); otherwise the old Containers page, now the CMS home."""
    if request.GET.get('export') != 'csv':
        query = request.GET.urlencode()
        return redirect(reverse('cms_dashboard') + (f'?{query}' if query else ''))
    qs, f = _filtered_containers(request.GET)
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="containers_{timezone.localdate():%Y%m%d}.csv"'
    cms_csv.write_containers(response, qs)
    cms_audit.record(request, 'exported', f'Exported {qs.count()} container(s) to CSV',
                     label='Containers list', source=_filters_text(f))
    return response


@login_required
@role_required(*CMS_ROLES)
def container_add(request):
    """Add a container. From the home page's Add panel (`from_panel`), errors show in the panel
    and a saved container takes you back to the list you were on."""
    from_panel = request.method == 'POST' and 'from_panel' in request.POST
    initial = {'arrival_date': timezone.localdate()}
    if request.GET.get('yard', '').isdigit():
        initial['yard'] = request.GET['yard']
    form = CmsContainerForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        container = form.save(commit=False)
        container.created_by = request.user
        container.save()
        form.save_new_names()
        cms_audit.record(request, 'container_added', f'{container.code} added to {container.yard}', container,
                         container.code, {k: ['', v] for k, v in cms_audit.snapshot(container).items()
                                          if v and k != 'Returned'})
        messages.success(request, f'{container.code} added to {container.yard}.')
        if from_panel:
            return redirect(_safe_next(request, 'cms_dashboard'))
        if 'save_another' in request.POST:
            return redirect(f"{reverse('cms_container_add')}?yard={container.yard_id}")
        return redirect('cms_dashboard')
    if from_panel:
        return _home(request, add_form=form)
    return render(request, 'cms/container_form.html', {'form': form, 'container': None, 'drivers': _drivers(),
                                                       'next': ''})


@gzip_page
@login_required
@role_required(*CMS_ROLES)
def container_edit(request, pk):
    container = get_object_or_404(CmsContainer.objects.select_related('yard', 'owner'), pk=pk)
    before = cms_audit.snapshot(container)
    before_yard = container.yard_id     # validating the form writes to container
    form = CmsContainerForm(request.POST or None, instance=container)
    if request.method == 'POST' and form.is_valid():
        form.save()
        form.save_new_names()
        changes = cms_audit.diff(before, cms_audit.snapshot(container))
        if changes:
            cms_audit.record(request, 'container_edited', f'{container.code} edited: {", ".join(changes)}',
                             container, container.code, changes)
        messages.success(request, f'{container.code} updated.')
        return redirect(_safe_next(request, 'cms_dashboard'))
    history = CmsContainer.objects.filter(code=container.code).exclude(pk=pk) \
        .select_related('yard', 'owner').prefetch_related('returns')
    yards = list(Yard.objects.all())
    active_yards = [y for y in yards if y.is_active]
    _share_choices(form, [y for y in yards if y.is_active or y.pk == before_yard], ShippingLine.objects.all())
    return render(request, 'cms/container_form.html', {
        'form': form,
        'container': container,
        'history': history,
        'returns': container.returns.select_related('yard'),
        'transfers': list(container.transfers.select_related('from_yard', 'to_yard')),
        'active_yards': active_yards,
        'return_form': ContainerReturnForm(initial={'returned_date': timezone.localdate(),
                                                    'staff_name': _staff_name(request.user)}),
        'next': _safe_next(request, 'cms_dashboard') if request.GET.get('next') else '',
        'drivers': _drivers(),
        'today': timezone.localdate(),
        'staff_name': _staff_name(request.user),
    })


def _log_delete(request, container, source=''):
    """Keep the deleted container's details in the log; the record itself is gone afterwards."""
    cms_audit.record(request, 'container_deleted', f'{container.code} deleted from {container.yard}', container,
                     container.code, {k: [v, ''] for k, v in cms_audit.snapshot(container).items() if v}, source)


@login_required
@role_required(*CMS_ROLES)
@require_POST
def container_delete(request, pk):
    container = get_object_or_404(CmsContainer, pk=pk)
    _log_delete(request, container)
    container.delete()
    messages.success(request, f'{container.code} deleted.')
    return redirect(_safe_next(request, 'cms_dashboard'))


@login_required
@role_required(*CMS_ROLES)
@require_POST
def container_transfer(request, pk):
    """Move a container to another yard. Every transfer is recorded, so the whole trail stays visible."""
    container = get_object_or_404(CmsContainer.objects.select_related('yard'), pk=pk)
    form = ContainerTransferForm(request.POST)
    if container.returned:
        messages.warning(request, f'{container.code} has been returned to the wharf and cannot be transferred.')
    elif not form.is_valid():
        messages.error(request, 'Pick the yard to transfer to and the date.')
    elif form.cleaned_data['to_yard'].pk == container.yard_id:
        messages.warning(request, f'{container.code} is already in {container.yard}.')
    else:
        d = form.cleaned_data
        from_yard = container.yard
        cms_csv.transfer(container, d['to_yard'], d['transferred_date'], d['driver'].strip(),
                         d['staff_name'].strip(), d['note'].strip(), request.user, request=request)
        messages.success(request, f'{container.code} transferred from {from_yard} to {d["to_yard"]}.')
    return redirect(_safe_next(request, 'cms_dashboard'))


@login_required
@role_required(*CMS_ROLES)
@require_POST
def container_return(request, pk):
    container = get_object_or_404(CmsContainer, pk=pk)
    form = ContainerReturnForm(request.POST)
    if container.returned:
        messages.warning(request, f'{container.code} has already been returned.')
    elif not form.is_valid():
        messages.error(request, 'Enter the returned date and staff name.')
    else:
        cms_csv.mark_returned(container, form.cleaned_data['returned_date'],
                              form.cleaned_data['staff_name'].strip(), form.cleaned_data['driver'].strip(),
                              request.user, request=request)
        messages.success(request, f'{container.code} returned to the wharf.')
    return redirect(_safe_next(request, 'cms_dashboard'))


@login_required
@role_required(*CMS_ROLES)
@require_POST
def container_bulk(request):
    ids = [i for i in request.POST.getlist('ids') if i.isdigit()]
    action = request.POST.get('action')
    containers = CmsContainer.objects.filter(pk__in=ids)
    nxt = _safe_next(request, 'cms_dashboard')
    if not ids:
        messages.warning(request, 'Tick at least one container first.')
        return redirect(nxt)

    if action == 'move':
        yard = Yard.objects.filter(pk=request.POST.get('yard') or 0).first()
        if not yard:
            messages.error(request, 'Pick a yard to move the containers to.')
        else:
            moving = [c for c in containers.filter(returned=False).select_related('yard') if c.yard_id != yard.pk]
            with transaction.atomic():
                for c in moving:   # logged as transfers, like the Transfer button
                    cms_csv.transfer(c, yard, timezone.localdate(), '', _staff_name(request.user),
                                     'Bulk move', request.user, request=request, source='Bulk action')
            messages.success(request, f'Moved {len(moving)} container(s) to {yard}.')
    elif action == 'status':
        status = request.POST.get('status')
        if status not in dict(CmsContainer.STATUS_CHOICES):
            messages.error(request, 'Pick a status.')
        else:
            label = dict(CmsContainer.STATUS_CHOICES)[status]
            with transaction.atomic():
                for c in containers.filter(returned=False).exclude(status=status):
                    cms_audit.record(request, 'status_changed', f'{c.code} set to {label}', c, c.code,
                                     {'Status': [c.get_status_display(), label]}, 'Bulk action')
                n = containers.filter(returned=False).update(status=status, updated_at=timezone.now())
            messages.success(request, f'Set {n} container(s) to {dict(CmsContainer.STATUS_CHOICES)[status]}.')
    elif action == 'return':
        form = ContainerReturnForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Enter the returned date and staff name.')
        else:
            with transaction.atomic():
                todo = list(containers.filter(returned=False).select_related('yard'))
                for c in todo:
                    cms_csv.mark_returned(c, form.cleaned_data['returned_date'],
                                          form.cleaned_data['staff_name'].strip(),
                                          form.cleaned_data['driver'].strip(), request.user,
                                          request=request, source='Bulk action')
            messages.success(request, f'Returned {len(todo)} container(s) to the wharf.')
    elif action == 'delete':
        with transaction.atomic():
            doomed = list(containers.select_related('yard', 'owner'))
            for c in doomed:
                _log_delete(request, c, 'Bulk action')
            n = len(doomed)
            containers.delete()
        messages.success(request, f'Deleted {n} container(s).')
    else:
        messages.error(request, 'Unknown action.')
    return redirect(nxt)


# ── CSV import ───────────────────────────────────────────────────────────────

def _read_upload(upload):
    if not upload:
        raise cms_csv.ImportError_('Choose a CSV file to upload.')
    if not upload.name.lower().endswith(('.csv', '.txt')):
        raise cms_csv.ImportError_('That is not a CSV file. In Excel use File → Save As → "CSV UTF-8".')
    return cms_csv.decode(upload.read())


def _template_csv(filename, columns, sample_rows):
    import csv
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response.write('\ufeff')   # BOM: Excel then reads the file as UTF-8 (the import strips it)
    writer = csv.writer(response)
    writer.writerow(columns)
    writer.writerows(sample_rows)
    return response


@login_required
@role_required(*CMS_ROLES)
def container_import(request):
    if request.method == 'POST' and request.POST.get('confirm'):
        text = request.session.get(IMPORT_SESSION_KEY)
        if not text:
            messages.error(request, 'The upload expired — choose the file again.')
            return redirect('cms_container_import')
        rows, errors = cms_csv.parse(text)
        if not rows:
            messages.error(request, 'Nothing to import.')
            return redirect('cms_container_import')
        filename = request.session.get(IMPORT_NAME_KEY, '')
        counts = cms_csv.apply(rows, request.user, request=request, filename=filename)
        del request.session[IMPORT_SESSION_KEY]
        cms_audit.record(request, 'imported',
                         f"Imported {filename or 'CSV file'}: {counts['created']} added, {counts['updated']} updated, "
                         f"{counts['transferred']} transferred, "
                         f"{counts['returned']} returned, {counts['skipped']} skipped, {len(errors)} with errors",
                         label=filename, changes={k.capitalize(): ['', str(v)] for k, v in counts.items()},
                         source='CSV import')
        parts = [f"{counts['created']} added", f"{counts['updated']} updated"]
        if counts['transferred']:
            parts.append(f"{counts['transferred']} transferred")
        if counts['returned']:
            parts.append(f"{counts['returned']} marked returned")
        if counts['skipped']:
            parts.append(f"{counts['skipped']} already in returned history")
        if errors:
            parts.append(f'{len(errors)} row(s) with errors skipped')
        messages.success(request, 'Import complete — ' + ', '.join(parts) + '.')
        return redirect('cms_dashboard')

    context = {'columns': cms_csv.COLUMNS, 'yards': Yard.objects.filter(is_active=True),
               'owners': ShippingLine.objects.all()}
    if request.method == 'POST':
        upload = request.FILES.get('file')
        try:
            text = _read_upload(upload)
            rows, errors = cms_csv.parse(text)
        except cms_csv.ImportError_ as e:
            context['file_error'] = str(e)
        else:
            request.session[IMPORT_SESSION_KEY] = text
            request.session[IMPORT_NAME_KEY] = upload.name[:120]
            context.update({
                'filename': upload.name,
                'rows': rows,
                'errors': errors,
                'new_count': sum(1 for r in rows if not r['existing_id']),
                'update_count': sum(1 for r in rows if r['existing_id']),
                'returned_count': sum(1 for r in rows if r['returned']),
                'transfer_count': sum(1 for r in rows if r['transfer_to_id']),
            })
    return render(request, 'cms/import.html', context)


@login_required
@role_required(*CMS_ROLES)
def container_import_template(request):
    return _template_csv('containers_template.csv', cms_csv.COLUMNS, cms_csv.SAMPLE_ROWS)


# ── Pending: containers that have not reached the port ───────────────────────

@gzip_page
@login_required
@role_required(*CMS_ROLES)
def pending_list(request):
    """Containers on their way. The Add panel puts one on this list: it joins a yard only when devanned."""
    form = PendingContainerForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        item = form.save(commit=False)
        item.created_by = request.user
        with transaction.atomic():
            item.save()
            form.save_new_names()
            cms_audit.record(request, 'pending_added', f'{item.code} added to the pending list', item, item.code,
                             {k: ['', v] for k, v in cms_audit.snapshot(item, cms_audit.PENDING_FIELDS).items() if v},
                             'Pending')
        messages.success(request, f'{item.code} added to Pending. Open it to devan it into a yard.')
        return redirect('cms_pending')
    q = request.GET.get('q', '').strip()
    qs = PendingContainer.objects.select_related('owner').annotate(
        in_list=Exists(CmsContainer.objects.filter(code=OuterRef('code'), returned=False)))
    for word in q.split():
        qs = qs.filter(Q(code__icontains=word) | Q(description__icontains=word) |
                       Q(vessel_voyage__icontains=word) | Q(owner__name__icontains=word))
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'cms/pending.html', {
        'page': Paginator(qs, PAGE_SIZE).get_page(request.GET.get('page')), 'q': q, 'query': params.urlencode(),
        'add_form': form})


@login_required
@role_required(*CMS_ROLES)
def pending_detail(request, pk):
    """Open a pending container: correct its details, or Devan it into the container list."""
    item = get_object_or_404(PendingContainer, pk=pk)
    code = item.code   # validating the form writes to item
    before = cms_audit.snapshot(item, cms_audit.PENDING_FIELDS)
    devanning = request.method == 'POST' and 'devan' in request.POST
    form = PendingContainerForm(request.POST or None, instance=item)
    wharf = Yard.objects.filter(code=Yard.WHARF).first()
    devan_form = DevanForm(request.POST if devanning else None,
                           initial={'yard': wharf, 'arrival_date': timezone.localdate()})
    if request.method == 'POST' and form.is_valid() and (not devanning or devan_form.is_valid()):
        clash = CmsContainer.objects.filter(code=item.code, returned=False).select_related('yard').first()
        if devanning and not item.owner_id:
            form.add_error('owner', 'Pick who owns the container before you devan it.')
        elif devanning and clash:
            form.add_error('code', f'{item.code} is already in the container list, in {clash.yard}. '
                                   f'Remove it from Pending instead.')
        else:
            with transaction.atomic():
                changes = cms_audit.diff(before, cms_audit.snapshot(item, cms_audit.PENDING_FIELDS))
                if changes:
                    form.save()
                    form.save_new_names()
                    cms_audit.record(request, 'pending_edited', f'{item.code} edited: {", ".join(changes)}', item,
                                     item.code, changes, 'Pending')
                if devanning:
                    d = devan_form.cleaned_data
                    container = cms_csv.devan(item, d['yard'], d['arrival_date'], request.user, request=request)
            if devanning:
                messages.success(request, f'{container.code} devanned. It is now in the container list, '
                                          f'in {container.yard}.')
                return redirect(f"{reverse('cms_dashboard')}?yard={container.yard_id}")
            messages.success(request, f'{item.code} updated.')
            return redirect('cms_pending')
    return render(request, 'cms/pending_detail.html', {'item': item, 'code': code, 'form': form,
                                                       'devan_form': devan_form})


@login_required
@role_required(*CMS_ROLES)
@require_POST
def pending_delete(request, pk):
    item = get_object_or_404(PendingContainer, pk=pk)
    with transaction.atomic():
        cms_audit.record(request, 'pending_deleted', f'{item.code} removed from the pending list', item, item.code,
                         {k: [v, ''] for k, v in cms_audit.snapshot(item, cms_audit.PENDING_FIELDS).items() if v})
        item.delete()
    messages.success(request, f'{item.code} removed from Pending.')
    return redirect('cms_pending')


@login_required
@role_required(*CMS_ROLES)
def pending_import(request):
    """Upload the pending list as CSV: check it first, then confirm."""
    if request.method == 'POST' and request.POST.get('confirm'):
        text = request.session.get(PENDING_SESSION_KEY)
        if not text:
            messages.error(request, 'The upload expired — choose the file again.')
            return redirect('cms_pending_import')
        rows, errors = cms_csv.parse_pending(text)
        if not rows:
            messages.error(request, 'Nothing to import.')
            return redirect('cms_pending_import')
        filename = request.session.get(PENDING_NAME_KEY, '')
        counts = cms_csv.apply_pending(rows, request.user, request=request, filename=filename)
        del request.session[PENDING_SESSION_KEY]
        result = f"{counts['created']} added, {counts['updated']} updated"
        if errors:
            result += f', {len(errors)} row(s) with errors skipped'
        cms_audit.record(request, 'imported', f"Imported {filename or 'CSV file'} to Pending: {result}",
                         label=filename, changes={k.capitalize(): ['', str(v)] for k, v in counts.items()},
                         source='CSV import')
        messages.success(request, f'Import complete — {result}.')
        return redirect('cms_pending')

    context = {'columns': cms_csv.PENDING_COLUMNS, 'owners': ShippingLine.objects.all()}
    if request.method == 'POST':
        upload = request.FILES.get('file')
        try:
            text = _read_upload(upload)
            rows, errors = cms_csv.parse_pending(text)
        except cms_csv.ImportError_ as e:
            context['file_error'] = str(e)
        else:
            request.session[PENDING_SESSION_KEY] = text
            request.session[PENDING_NAME_KEY] = upload.name[:120]
            context.update({'filename': upload.name, 'rows': rows, 'errors': errors,
                            'new_count': sum(1 for r in rows if not r['exists']),
                            'update_count': sum(1 for r in rows if r['exists'])})
    return render(request, 'cms/pending_import.html', context)


@login_required
@role_required(*CMS_ROLES)
def pending_import_template(request):
    return _template_csv('pending_containers_template.csv', cms_csv.PENDING_COLUMNS, cms_csv.PENDING_SAMPLE_ROWS)


# ── Shipping lines ───────────────────────────────────────────────────────────

@gzip_page
@login_required
@role_required(*CMS_ROLES)
def shipping(request, pk=None):
    line = get_object_or_404(ShippingLine, pk=pk) if pk else None
    before = cms_audit.snapshot(line, cms_audit.SHIPPING_FIELDS) if line else {}
    form = ShippingLineForm(request.POST or None, instance=line)
    if request.method == 'POST' and form.is_valid():
        saved = form.save()
        changes = cms_audit.diff(before, cms_audit.snapshot(saved, cms_audit.SHIPPING_FIELDS))
        if changes or not line:
            cms_audit.record(request, 'shipping_edited' if line else 'shipping_added',
                             f'Shipping line {saved.name} {"edited" if line else "added"}', saved, saved.name, changes)
        messages.success(request, f'{saved.name} {"updated" if line else "added"}.')
        return redirect('cms_shipping')

    lines = ShippingLine.objects.annotate(
        active=Count('containers', filter=Q(containers__returned=False)),
        total=Count('containers'),
    )
    late = {row['owner']: row for row in CmsContainer.objects.filter(returned=False).order_by().values('owner').annotate(
        overdue=Count('pk', filter=_due_q('overdue', lines)), week=Count('pk', filter=_due_q('week', lines)))}
    for sl in lines:
        row = late.get(sl.pk, {})
        sl.overdue, sl.due_week = row.get('overdue', 0), row.get('week', 0)
    return render(request, 'cms/shipping.html', {'form': form, 'editing': line, 'lines': lines})


@login_required
@role_required(*CMS_ROLES)
@require_POST
def shipping_delete(request, pk):
    line = get_object_or_404(ShippingLine, pk=pk)
    try:
        with transaction.atomic():
            line_pk = line.pk
            line.delete()
            line.pk = line_pk   # delete() clears it; the log keeps the old id
            cms_audit.record(request, 'shipping_deleted', f'Shipping line {line.name} deleted', line, line.name,
                             {k: [v, ''] for k, v in cms_audit.snapshot(line, cms_audit.SHIPPING_FIELDS).items() if v})
        messages.success(request, f'{line.name} deleted.')
    except ProtectedError:
        messages.error(request, f'{line.name} still owns containers — it cannot be deleted.')
    return redirect('cms_shipping')


# ── Returned containers ──────────────────────────────────────────────────────

@gzip_page
@login_required
@role_required(*CMS_ROLES)
def returns(request):
    qs = ContainerReturn.objects.select_related('container', 'yard', 'recorded_by')
    f = {k: request.GET.get(k, '').strip() for k in ('q', 'yard', 'status', 'from', 'to')}
    if f['q']:
        for word in f['q'].split():
            qs = qs.filter(Q(container__code__icontains=word) | Q(description__icontains=word) |
                           Q(staff_name__icontains=word) | Q(driver__icontains=word))
    if f['yard'].isdigit():
        qs = qs.filter(yard_id=f['yard'])
    if f['status'] in dict(CmsContainer.STATUS_CHOICES):
        qs = qs.filter(status=f['status'])
    for key, lookup in (('from', 'returned_date__gte'), ('to', 'returned_date__lte')):
        try:
            qs = qs.filter(**{lookup: date.fromisoformat(f[key])})
        except ValueError:
            f[key] = ''

    if request.GET.get('export') == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="returned_{timezone.localdate():%Y%m%d}.csv"'
        cms_csv.write_returns(response, qs)
        cms_audit.record(request, 'exported', f'Exported {qs.count()} returned container(s) to CSV',
                         label='Returned containers', source=_filters_text(f))
        return response

    params = request.GET.copy()
    params.pop('page', None)
    today = timezone.localdate()
    counts = ContainerReturn.objects.aggregate(
        total=Count('pk'), month=Count('pk', filter=Q(returned_date__gte=today.replace(day=1))),
        week=Count('pk', filter=Q(returned_date__gte=today - timedelta(days=6))))
    return render(request, 'cms/returns.html', {
        'page': _page(request, qs, None if any(f.values()) else counts['total']),
        'f': f,
        'query': params.urlencode(),
        'yards': Yard.objects.all(),
        'status_choices': CmsContainer.STATUS_CHOICES,
        'count_total': counts['total'],
        'count_month': counts['month'],
        'count_week': counts['week'],
    })


@login_required
@role_required(*CMS_ROLES)
def returns_import(request):
    """Upload returned containers as CSV, with the returned date and drivers: check it first, then confirm."""
    if request.method == 'POST' and request.POST.get('confirm'):
        text = request.session.get(RETURNS_SESSION_KEY)
        if not text:
            messages.error(request, 'The upload expired — choose the file again.')
            return redirect('cms_returns_import')
        rows, errors = cms_csv.parse_returns(text)
        if not rows:
            messages.error(request, 'Nothing to import.')
            return redirect('cms_returns_import')
        filename = request.session.get(RETURNS_NAME_KEY, '')
        counts = cms_csv.apply_returns(rows, request.user, request=request, filename=filename)
        del request.session[RETURNS_SESSION_KEY]
        parts = [f"{counts['returned']} returned from a yard", f"{counts['added']} added to the returned list"]
        if counts['dated']:
            parts.append(f"{counts['dated']} returned date(s) filled in")
        if counts['skipped']:
            parts.append(f"{counts['skipped']} already recorded")
        if errors:
            parts.append(f'{len(errors)} row(s) with errors skipped')
        result = ', '.join(parts)
        cms_audit.record(request, 'imported', f"Imported {filename or 'CSV file'} to Returned: {result}",
                         label=filename, changes={k.capitalize(): ['', str(v)] for k, v in counts.items()},
                         source='CSV import')
        messages.success(request, f'Import complete — {result}.')
        return redirect('cms_returns')

    context = {'columns': cms_csv.RETURN_COLUMNS, 'yards': Yard.objects.filter(is_active=True),
               'owners': ShippingLine.objects.all()}
    if request.method == 'POST':
        upload = request.FILES.get('file')
        try:
            text = _read_upload(upload)
            rows, errors = cms_csv.parse_returns(text)
        except cms_csv.ImportError_ as e:
            context['file_error'] = str(e)
        else:
            request.session[RETURNS_SESSION_KEY] = text
            request.session[RETURNS_NAME_KEY] = upload.name[:120]
            kinds = Counter(r['kind'] for r in rows)
            context.update({'filename': upload.name, 'rows': rows, 'errors': errors,
                            'yard_count': kinds['yard'], 'history_count': kinds['history'],
                            'undated_count': kinds['undated'], 'skip_count': kinds['skip'],
                            'staff_name': _staff_name(request.user)})
    return render(request, 'cms/returns_import.html', context)


@login_required
@role_required(*CMS_ROLES)
def returns_import_template(request):
    return _template_csv('returned_containers_template.csv', cms_csv.RETURN_COLUMNS, cms_csv.RETURN_SAMPLE_ROWS)


@login_required
@role_required(*CMS_ROLES)
@require_POST
def return_undo(request, pk):
    record = get_object_or_404(ContainerReturn.objects.select_related('container'), pk=pk)
    container = record.container
    if CmsContainer.objects.filter(code=container.code, returned=False).exclude(pk=container.pk).exists():
        messages.error(request, f'{container.code} is already back in a yard on a later voyage — '
                                f'this return cannot be undone.')
        return redirect(_safe_next(request, 'cms_returns'))
    with transaction.atomic():
        record.delete()
        if not container.returns.exists():
            container.returned = False
            container.save(update_fields=['returned', 'updated_at'])
        returned_on = record.returned_date.strftime('%d/%m/%Y') if record.returned_date else ''
        cms_audit.record(request, 'return_undone', f'Return of {container.code} undone, back in {container.yard}',
                         container, container.code, {'Returned date': [returned_on, ''],
                                                     'Returned': ['Yes', 'Yes' if container.returned else 'No']})
    messages.success(request, f'Return of {container.code} undone — it is back in {container.yard}.')
    return redirect(_safe_next(request, 'cms_returns'))


# ── Ah Liki Atlas ────────────────────────────────────────────────────────────

def _atlas_payload():
    yards = {y.pk: {
        'id': y.pk, 'code': y.code, 'description': y.description, 'lat': y.latitude, 'lng': y.longitude,
        'total': 0, 'full': 0, 'storage': 0, 'empty': 0, 'overdue': 0, 'due_week': 0,
        'owners': Counter(), 'containers': [],
        'list_url': f"{reverse('cms_dashboard')}?yard={y.pk}",
        'add_url': f"{reverse('cms_container_add')}?yard={y.pk}",
        'move_url': reverse('cms_yard_move', args=[y.pk]),
    } for y in Yard.objects.all()}
    for c in CmsContainer.objects.filter(returned=False).select_related('owner').order_by('arrival_date', 'code'):
        y = yards[c.yard_id]
        y['total'] += 1
        y[c.status] += 1
        y['owners'][c.owner.name] += 1
        days_left = c.days_left
        if days_left is not None and days_left < 0:
            y['overdue'] += 1
        elif days_left is not None and days_left <= 7:
            y['due_week'] += 1
        y['containers'].append({
            'id': c.pk, 'code': c.code, 'description': c.description, 'status': c.status,
            'status_label': c.get_status_display(), 'owner': c.owner.name, 'vessel': c.vessel_voyage,
            'arrival': c.arrival_date.strftime('%d %b %Y') if c.arrival_date else '',
            'days_left': days_left, 'driver': c.driver, 'edit_url': reverse('cms_container_edit', args=[c.pk]),
        })
    out = []
    for y in yards.values():
        y['owners'] = y['owners'].most_common()
        out.append(y)
    return out


@gzip_page
@login_required
@role_required(*CMS_ROLES)
def atlas(request):
    payload = {'yards': _atlas_payload()}
    return render(request, 'cms/atlas.html', {
        # Rendered inside <script>; escape '<' so user text cannot close the tag.
        'atlas_json': json.dumps(payload).replace('<', '\\u003c'),
        'focus': request.GET.get('yard', ''),
    })


@login_required
@role_required(*CMS_ROLES)
@require_POST
def yard_move(request, pk):
    """Save a yard pin dragged to its true position on the Atlas."""
    yard = get_object_or_404(Yard, pk=pk)
    try:
        lat, lng = float(request.POST['lat']), float(request.POST['lng'])
    except (KeyError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Bad position'}, status=400)
    # Keep pins on (or just off) Upolu.
    if not (-14.15 <= lat <= -13.70 and -172.15 <= lng <= -171.35):
        return JsonResponse({'ok': False, 'error': 'That is outside Upolu'}, status=400)
    old = f'{yard.latitude:.6f}, {yard.longitude:.6f}'
    yard.latitude, yard.longitude = round(lat, 6), round(lng, 6)
    yard.save(update_fields=['latitude', 'longitude'])
    cms_audit.record(request, 'yard_moved', f'Yard {yard.code} pin moved on the Atlas', yard, yard.code,
                     {'Position': [old, f'{yard.latitude:.6f}, {yard.longitude:.6f}']})
    return JsonResponse({'ok': True, 'lat': yard.latitude, 'lng': yard.longitude})


# ── Audit log (read-only) ────────────────────────────────────────────────────

@gzip_page
@login_required
@role_required(*CMS_ROLES)
@require_safe
def audit_log(request):
    """Everything done in the CMS: who, when, what changed. There is no way to edit or delete entries."""
    qs = CmsAuditLog.objects.all()
    f = {k: request.GET.get(k, '').strip() for k in ('q', 'action', 'user', 'from', 'to')}
    if f['q']:
        for word in f['q'].split():
            qs = qs.filter(Q(object_label__icontains=word) | Q(summary__icontains=word) |
                           Q(username__icontains=word) | Q(full_name__icontains=word) | Q(source__icontains=word))
    if f['action'] in dict(CmsAuditLog.ACTION_CHOICES):
        qs = qs.filter(action=f['action'])
    if f['user']:
        qs = qs.filter(username=f['user'])
    # 'to' includes that whole day: everything before the next midnight.
    for key, lookup, extra in (('from', 'created_at__gte', 0), ('to', 'created_at__lt', 1)):
        try:
            qs = qs.filter(**{lookup: _day_start(date.fromisoformat(f[key]) + timedelta(days=extra))})
        except (ValueError, OverflowError):
            f[key] = ''

    if request.GET.get('export') == 'csv':
        import csv
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="cms_audit_log_{timezone.localdate():%Y%m%d}.csv"'
        writer = csv.writer(response)
        writer.writerow(['When', 'User', 'Name', 'Action', 'Record', 'Summary', 'Changes', 'Source', 'IP address'])
        for e in qs:
            writer.writerow([timezone.localtime(e.created_at).strftime('%d/%m/%Y %I:%M:%S %p'), e.username, e.full_name,
                             e.get_action_display(), e.object_label, e.summary,
                             '; '.join(f'{k}: {b or "—"} → {a or "—"}' for k, (b, a) in e.changes.items()),
                             e.source, e.ip_address or ''])
        cms_audit.record(request, 'exported', f'Exported {qs.count()} audit log entries to CSV',
                         label='Audit log', source=_filters_text(f))
        return response

    today = timezone.localdate()
    counts = CmsAuditLog.objects.aggregate(
        total=Count('pk'), week=Count('pk', filter=Q(created_at__gte=_day_start(today - timedelta(days=6)))),
        today=Count('pk', filter=Q(created_at__gte=_day_start(today),
                                   created_at__lt=_day_start(today + timedelta(days=1)))))
    page = _page(request, qs, None if any(f.values()) else counts['total'])
    # Link each entry to its container while that record still exists.
    live = set(CmsContainer.objects.filter(
        pk__in=[e.object_id for e in page.object_list if e.object_type == 'cmscontainer']).values_list('pk', flat=True))
    for e in page.object_list:
        e.link = reverse('cms_container_edit', args=[e.object_id]) \
            if e.object_type == 'cmscontainer' and e.object_id in live else ''
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'cms/audit_log.html', {
        'page': page,
        'f': f,
        'query': params.urlencode(),
        'actions': CmsAuditLog.ACTION_CHOICES,
        'users': CmsAuditLog.objects.exclude(username='').order_by('username')
                     .values_list('username', flat=True).distinct(),
        'count_today': counts['today'],
        'count_week': counts['week'],
        'count_total': counts['total'],
    })
