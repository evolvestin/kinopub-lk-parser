import os
from importlib import import_module

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from django import setup as django_setup
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'kinopub_parser.settings')
django_setup()
load_runtime_settings = import_module('app.runtime_config').load_runtime_settings
load_runtime_settings()
app_routing = import_module('app.routing')

application = ProtocolTypeRouter(
    {
        'http': get_asgi_application(),
        'websocket': AuthMiddlewareStack(URLRouter(app_routing.websocket_urlpatterns)),
    }
)
