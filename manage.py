#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""

import os
import sys
from importlib import import_module


def main():
    """Run administrative tasks."""
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'kinopub_parser.settings')
    try:
        import django
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            'available on your PYTHONPATH environment variable? Did you '
            'forget to activate a virtual environment?'
        ) from exc

    django.setup()
    if len(sys.argv) > 1 and sys.argv[1] not in {'test', 'makemigrations'}:
        import_module('app.runtime_config').load_runtime_settings()
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
