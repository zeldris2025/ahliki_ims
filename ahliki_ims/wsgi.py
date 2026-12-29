"""
WSGI config for ahliki_ims project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/wsgi/
"""

import os
import sys

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ahliki_ims.settings')

application = get_wsgi_application()

# Not under runserver: a developer runs migrate when they want to.
from inventory.auto_refresh import is_serving_process  # noqa: E402  (needs Django set up first)

if 'runserver' not in sys.argv and is_serving_process():
    from ahliki_ims import auto_migrate
    auto_migrate.run()
