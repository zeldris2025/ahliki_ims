import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def env_list(name, default=''):
    return [v.strip() for v in os.environ.get(name, default).split(',') if v.strip()]


def env_bool(name, default):
    return os.environ.get(name, str(default)).lower() in ('1', 'true', 'yes')


# Azure gives the app its own address and sets it in the environment: App Service sets WEBSITE_HOSTNAME
# (e.g. ahliki-ims.azurewebsites.net), Container Apps sets the app name + environment DNS suffix.
# Those are trusted automatically, so nothing here names a domain. A custom domain added later just
# goes into DJANGO_ALLOWED_HOSTS (and DJANGO_CSRF_TRUSTED_ORIGINS) in the Azure settings.
AZURE_HOSTS = [h for h in (
    os.environ.get('WEBSITE_HOSTNAME', ''),
    '.'.join(filter(None, (os.environ.get('CONTAINER_APP_NAME'), os.environ.get('CONTAINER_APP_ENV_DNS_SUFFIX'))))
    if os.environ.get('CONTAINER_APP_ENV_DNS_SUFFIX') else '',
) if h]
ON_AZURE = bool(AZURE_HOSTS)

# Docker sets these from .env (see docker-compose.yml); running locally without them keeps the old defaults.
SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', '')
if not SECRET_KEY:
    if ON_AZURE:
        raise ImproperlyConfigured('Set DJANGO_SECRET_KEY in the Azure app settings.')
    SECRET_KEY = 'django-insecure-ahliki-ims-change-in-production-2026'
DEBUG = env_bool('DJANGO_DEBUG', not ON_AZURE)
ALLOWED_HOSTS = env_list('DJANGO_ALLOWED_HOSTS') + AZURE_HOSTS
if not ALLOWED_HOSTS:
    ALLOWED_HOSTS = ['*']
# Full origins the site is opened from, e.g. http://10.10.8.49:8080 — needed for logins/forms behind a port map.
CSRF_TRUSTED_ORIGINS = env_list('DJANGO_CSRF_TRUSTED_ORIGINS') + [f'https://{h}' for h in AZURE_HOSTS]
# Address printed into shelf QR codes, so a scan opens the public site whichever address the labels
# were printed from. Defaults to the Azure address on Azure; blank means "the address in use".
QR_BASE_URL = (os.environ.get('QR_BASE_URL', '')
               or (f'https://{AZURE_HOSTS[0]}' if AZURE_HOSTS else '')).rstrip('/')

# Our own cookie names. When the office install moved from https://<IP> to http://<IP>:8080, browsers
# kept the old HTTPS-only "csrftoken"/"sessionid" cookies (cookies ignore the port) and refused to let
# the http site replace them, so every login failed with "CSRF cookie not set". New names sidestep them.
SESSION_COOKIE_NAME = 'ims_session'
CSRF_COOKIE_NAME = 'ims_csrftoken'

# HTTPS. Azure ends TLS in front of the app and passes the original scheme in X-Forwarded-Proto.
# On by default on Azure; the office Docker install stays on plain http unless DJANGO_HTTPS=true.
if env_bool('DJANGO_HTTPS', ON_AZURE):
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(os.environ.get('DJANGO_HSTS_SECONDS', 3600))
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = 'same-origin'

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'inventory',
    'sda_school',
    'ls_central',
]

MIDDLEWARE = [
    # First, so Azure's health probes get a 200 before host checks or the HTTPS redirect.
    'ahliki_ims.health.HealthCheckMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'inventory.audit.AuditMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'ahliki_ims.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'inventory.context_processors.alerts_count',
                'inventory.context_processors.navigation',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'ahliki_ims.wsgi.application'

# DATABASE_URL (e.g. Azure Database for PostgreSQL) when set, otherwise the SQLite file.
if os.environ.get('DATABASE_URL'):
    import dj_database_url
    DATABASES = {'default': dj_database_url.parse(os.environ['DATABASE_URL'], conn_max_age=600,
                                                  conn_health_checks=True)}
else:
    # SQLite allows one writer at a time. So that a long LS Central import and people using the
    # site don't fail each other with "database is locked":
    # * IMMEDIATE: a write transaction takes the write lock when it starts, so a second writer
    #   waits its turn (up to `timeout` seconds) instead of failing at once on a lock upgrade.
    # * WAL: pages being read never block a write, and a write never blocks them. The database
    #   then has -wal and -shm files beside it; back it up with sqlite3's .backup, not a plain
    #   file copy. Off with SQLITE_WAL=0 (Docker bind mounts and network storage, where WAL's
    #   shared memory file is not safe).
    _sqlite_wal = os.environ.get('SQLITE_WAL', '1').strip().lower() not in ('0', 'false', 'no', 'off')
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': Path(os.environ.get('SQLITE_PATH', BASE_DIR / 'db.sqlite3')),
            'OPTIONS': {
                'timeout': 30,
                'transaction_mode': 'IMMEDIATE',
                'init_command': ('PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL' if _sqlite_wal
                                 else 'PRAGMA journal_mode=DELETE'),
            },
        }
    }

AUTH_PASSWORD_VALIDATORS = []
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Pacific/Apia'
USE_I18N = True
USE_TZ = True
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
MEDIA_URL = '/media/'
MEDIA_ROOT = Path(os.environ.get('MEDIA_ROOT', BASE_DIR / 'media'))

# WhiteNoise serves /static/ under gunicorn (always installed in Docker). Optional for runserver.
try:
    import whitenoise  # noqa: F401
except ImportError:
    pass
else:
    MIDDLEWARE.insert(MIDDLEWARE.index('django.middleware.security.SecurityMiddleware') + 1,
                      'whitenoise.middleware.WhiteNoiseMiddleware')
    STORAGES = {
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage'},
    }
    # LIVE_RELOAD (docker-compose.dev.yml): serve static/ as it is on disk, so CSS/JS edits show on refresh.
    WHITENOISE_USE_FINDERS = WHITENOISE_AUTOREFRESH = env_bool('LIVE_RELOAD', DEBUG)
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/login/'

# Terminal49 container tracking (Track Containers + Ah Liki Atlas).
# Set the key via the TERMINAL49_API_KEY environment variable or in
# ahliki_ims/local_settings.py (git-ignored) — never commit it.
TERMINAL49_API_KEY = os.environ.get('TERMINAL49_API_KEY', '')
# Re-sync tracked B/Ls still on the water this often (hours); 0 turns the background refresher off.
TRACKING_AUTO_REFRESH_HOURS = float(os.environ.get('TRACKING_AUTO_REFRESH_HOURS', 4))

# Email through Office 365 (Microsoft Graph, OAuth client credentials — see AZURE.md, "Email (Office 365)").
# Until the tenant/client ID and secret are set, sending fails with a message saying so (with DEBUG on, emails
# are printed to the console).
MS_GRAPH_TENANT_ID = os.environ.get('MS_GRAPH_TENANT_ID', '')
MS_GRAPH_CLIENT_ID = os.environ.get('MS_GRAPH_CLIENT_ID', '')
MS_GRAPH_CLIENT_SECRET = os.environ.get('MS_GRAPH_CLIENT_SECRET', '')
# The Office 365 mailbox that sends, e.g. ims@ahliki.ws. Defaults to the address in DEFAULT_FROM_EMAIL.
MS_GRAPH_SENDER = os.environ.get('MS_GRAPH_SENDER', '')
MS_GRAPH_SAVE_TO_SENT = env_bool('MS_GRAPH_SAVE_TO_SENT', True)
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL', MS_GRAPH_SENDER or 'webmaster@localhost')
SERVER_EMAIL = os.environ.get('SERVER_EMAIL', DEFAULT_FROM_EMAIL)
EMAIL_TIMEOUT = int(os.environ.get('EMAIL_TIMEOUT', 30))
EMAIL_BACKEND = os.environ.get('EMAIL_BACKEND') or (
    'ahliki_ims.mail.GraphEmailBackend'
    if MS_GRAPH_TENANT_ID and MS_GRAPH_CLIENT_ID and MS_GRAPH_CLIENT_SECRET
    else 'django.core.mail.backends.console.EmailBackend' if DEBUG
    else 'ahliki_ims.mail.NotSetUpEmailBackend')

# Public address of the site, used for links in emails. Defaults to the QR address (the Azure address).
SITE_URL = (os.environ.get('SITE_URL', '') or QR_BASE_URL).rstrip('/')

# Daily container report email (inventory/scheduler.py). Time is Apia time, 24-hour; blank turns it off.
CONTAINER_REPORT_TIME = os.environ.get('CONTAINER_REPORT_TIME', '07:00').strip()
CONTAINER_REPORT_RECIPIENTS = env_list('CONTAINER_REPORT_RECIPIENTS')

# Errors and warnings go to the console, which is what Azure's log stream shows.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {'console': {'class': 'logging.StreamHandler'}},
    'root': {'handlers': ['console'], 'level': os.environ.get('DJANGO_LOG_LEVEL', 'INFO')},
}

# LS Central (Dynamics 365 Business Central) — posted sales invoices are imported into Warehouse
# Dispatch for the WMS dispatchers to clear. Put the keys in ahliki_ims/ls_central_config.py
# (git-ignored; copy ls_central_config.example.py), or as LS_CENTRAL_* environment variables on
# Azure / in .env for Docker. Values filled in the file win over environment variables.
LS_CENTRAL_TENANT_ID = os.environ.get('LS_CENTRAL_TENANT_ID', '')
LS_CENTRAL_CLIENT_ID = os.environ.get('LS_CENTRAL_CLIENT_ID', '')
LS_CENTRAL_CLIENT_SECRET = os.environ.get('LS_CENTRAL_CLIENT_SECRET', '')
LS_CENTRAL_ENVIRONMENT = os.environ.get('LS_CENTRAL_ENVIRONMENT', 'Production')
LS_CENTRAL_COMPANY = os.environ.get('LS_CENTRAL_COMPANY', '')
LS_CENTRAL_API_URL = os.environ.get('LS_CENTRAL_API_URL', 'https://api.businesscentral.dynamics.com/v2.0')
LS_CENTRAL_API_PATH = os.environ.get('LS_CENTRAL_API_PATH', 'api/v2.0')
# Back-office invoices dated today only (0), plus any newer invoice number whatever its date.
LS_CENTRAL_SYNC_DAYS = int(os.environ.get('LS_CENTRAL_SYNC_DAYS', 0))
LS_CENTRAL_SYNC_MINUTES = float(os.environ.get('LS_CENTRAL_SYNC_MINUTES', 10))
# Till sales are also watched live: every LS_CENTRAL_WATCH_SECONDS one tiny query asks LS Central for
# transactions it received since the last check, and new sales are imported at once. 0 turns it off.
LS_CENTRAL_WATCH_SECONDS = float(os.environ.get('LS_CENTRAL_WATCH_SECONDS', 10))
# Each sync imports at most this many new invoices from each source (back office, tills, posted store
# batch), newest first; the older ones follow on the next sync. 0 = no limit.
LS_CENTRAL_IMPORT_BATCH = int(os.environ.get('LS_CENTRAL_IMPORT_BATCH', 50))
# Each sync imports today's store (POS) sales straight from the tills, and also the posted batch from the ledgers: the newest day the
# stores have posted (they post the next working morning). Checked at most every
# LS_CENTRAL_POS_MINUTES (Sync now always checks). LS_CENTRAL_IMPORT_POS=0 turns it off.
# Older days: python manage.py import_pos_invoices (past 5 days at most).
LS_CENTRAL_IMPORT_POS = os.environ.get('LS_CENTRAL_IMPORT_POS', '1').strip().lower() in ('1', 'true', 'yes', 'on')
LS_CENTRAL_POS_MINUTES = float(os.environ.get('LS_CENTRAL_POS_MINUTES', 30))

# Temporary, for testing: dispatchers may tick off and dispatch items the system shows no stock for
# (e.g. products just added from LS Central). Stock goes negative until it is received.
# Set DISPATCH_ALLOW_NO_STOCK=0 (or change the default to '0') once product stock is up to date.
DISPATCH_ALLOW_NO_STOCK = os.environ.get('DISPATCH_ALLOW_NO_STOCK', '1').strip().lower() in ('1', 'true', 'yes', 'on')

try:
    from . import ls_central_config as _ls_config
except ImportError:
    pass
else:
    for _name in dir(_ls_config):
        _value = getattr(_ls_config, _name)
        if _name.startswith('LS_CENTRAL_') and _value not in ('', None, []):
            globals()[_name] = _value

try:
    from .local_settings import *  # noqa: F401,F403
except ImportError:
    pass
