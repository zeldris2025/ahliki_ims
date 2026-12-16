from django.conf import settings
from django.core.paginator import Paginator
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Max
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from inventory.views import role_required

from .client import LsCentralClient, LsCentralError, missing_settings
from .models import LsCentralInvoice, LsCentralSync
from .sync import in_background, sync_invoices

DISPATCH_ROLES = ('admin', 'warehouse', 'wms_dispatcher')
SYNCS_PER_PAGE = 15
SYNC_NOW_WAIT = 15      # seconds Sync now waits for the result before leaving it to run on


def is_ls_admin(user):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)   # a missing profile raises AttributeError → None
    return getattr(profile, 'role', '') == 'admin'


def _back(request, default='ls_central:status'):
    nxt = request.POST.get('next') or request.GET.get('next')
    if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}, request.is_secure()):
        return redirect(nxt)
    return redirect(default)


@login_required
@role_required('admin')
def status(request):
    """Connection settings (never the secret), recent syncs and imported invoices."""
    secret = settings.LS_CENTRAL_CLIENT_SECRET
    rows = [
        ('Tenant ID', settings.LS_CENTRAL_TENANT_ID),
        ('Client ID', settings.LS_CENTRAL_CLIENT_ID),
        ('Client secret', f'set ({len(secret)} characters, hidden)' if secret else ''),
        ('Environment', settings.LS_CENTRAL_ENVIRONMENT),
        ('Company', settings.LS_CENTRAL_COMPANY or '(only company)'),
        ('API address', f'{settings.LS_CENTRAL_API_URL}/…/{settings.LS_CENTRAL_API_PATH}'),
        ('Invoices imported', 'All posted invoices, paid or unpaid (not drafts or cancelled): '
                              'back-office and store (POS) sales'),
        ('Store (POS) sales', (f"today's sales from the tills, every sync; posted statements (the next "
                               f'working morning) checked every {settings.LS_CENTRAL_POS_MINUTES:g} minutes')
                              if settings.LS_CENTRAL_IMPORT_POS else 'off'),
        ('Looks back', (f'{settings.LS_CENTRAL_SYNC_DAYS} days' if settings.LS_CENTRAL_SYNC_DAYS else 'Today only')
                       + ', plus any newer invoice number whatever its date'),
        ('Automatic sync', f'every {settings.LS_CENTRAL_SYNC_MINUTES:g} minutes'
                           if settings.LS_CENTRAL_SYNC_MINUTES else 'off'),
    ]
    keep = request.GET.copy()
    keep.pop('sync_page', None)
    return render(request, 'ls_central/status.html', {
        'rows': rows,
        'missing': missing_settings(),
        'syncs': Paginator(LsCentralSync.objects.select_related('triggered_by'), SYNCS_PER_PAGE)
                 .get_page(request.GET.get('sync_page')),
        'sync_pager': {'param': 'sync_page', 'query': keep.urlencode()},
        'imported': LsCentralInvoice.objects.select_related('invoice')[:25],
    })


@login_required
@role_required(*DISPATCH_ROLES)
@require_POST
def sync_now(request):
    # Everything for today in one go (invoices, drafts, till receipts), not the automatic sync's batch.
    # Runs beside the page: a whole day can take a minute or two, and the page shouldn't wait.
    state, run = in_background(sync_invoices, wait=SYNC_NOW_WAIT, user=request.user, force_pos=True,
                               everything=True)
    if state == 'busy':
        messages.info(request, 'LS Central: a sync is already running. New invoices appear here when it '
                               'finishes. Refresh the page in a minute.')
    elif state == 'running':
        messages.info(request, 'LS Central: importing in the background (the store sales take a minute). '
                               'Refresh the page shortly to see the new invoices.')
    else:
        (messages.success if run.ok else messages.error)(request, f'LS Central: {run.message}')
    return _back(request)


@login_required
@role_required('admin')
@require_POST
def test_connection(request):
    try:
        client = LsCentralClient.from_settings()
        names = [c.get('name', '') for c in client.companies()]
        company_id = client.company_id()
    except LsCentralError as exc:
        messages.error(request, f'Connection failed: {exc}')
    else:
        messages.success(request, f'Connected to LS Central. Companies: {", ".join(names)}. '
                                  f'Using company id {company_id}.')
    return redirect('ls_central:status')


@login_required
@role_required(*DISPATCH_ROLES)
def latest(request):
    """The newest imported invoice, so an open dispatch page can reload itself when a sync brings more."""
    return JsonResponse({'latest': latest_import()})


def latest_import():
    return LsCentralInvoice.objects.aggregate(n=Max('pk'))['n'] or 0
