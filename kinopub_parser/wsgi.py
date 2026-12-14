import os

from app.runtime_config import load_runtime_settings
from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'kinopub_parser.settings')

application = get_wsgi_application()
load_runtime_settings()
