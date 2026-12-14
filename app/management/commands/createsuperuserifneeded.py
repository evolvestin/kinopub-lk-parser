import logging

from django.contrib.auth import get_user_model
from django.conf import settings

from app.telegram_backup_manager import BackupManager
from app.management.base import LoggableBaseCommand


class Command(LoggableBaseCommand):
    help = "Creates a superuser if it doesn't exist, using environment variables."

    def handle(self, *args, **options):
        user_model = get_user_model()
        username = settings.DJANGO_SUPERUSER_USERNAME

        if not user_model.objects.filter(username=username).exists():
            logging.info(f"Superuser '{username}' not found, creating...")
            email = settings.DJANGO_SUPERUSER_EMAIL
            password = settings.DJANGO_SUPERUSER_PASSWORD
            if password:
                user_model.objects.create_superuser(username, email, password)
                logging.info(f"Superuser '{username}' created.")
                BackupManager().schedule_backup()
            else:
                logging.warning('DJANGO_SUPERUSER_PASSWORD not set, skipping superuser creation.')
        else:
            logging.info(f"Superuser '{username}' already exists.")
