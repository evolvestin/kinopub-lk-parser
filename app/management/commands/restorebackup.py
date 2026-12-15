import os
import subprocess
import tarfile
import tempfile
from urllib.parse import urlparse

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from app.management.base import LoggableBaseCommand
from app.models import TelegramBackup
from app.telegram_backup import (
    TelegramBackupError,
    download_backup,
    download_manifest_artifact,
    download_manifest_backup,
    get_backup_command_file_id,
)
from app.runtime_bootstrap import (
    export_runtime_bootstrap_files,
    import_runtime_settings_snapshot,
)


class Command(LoggableBaseCommand):
    help = 'Restore PostgreSQL from a Telegram backup. Destructive.'

    def add_arguments(self, parser):
        parser.add_argument('--confirm', action='store_true')
        parser.add_argument(
            '--if-empty', action='store_true',
            help='Restore the /backup manifest only when there are no Django users and no runtime settings.',
        )
        parser.add_argument(
            '--manifest-file-id',
            help='Telegram file_id of the JSON manifest; local DB metadata is not required',
        )
        parser.add_argument(
            'reference',
            nargs='?',
            help='Manifest file_id, message id, private-channel URL, or omitted for latest indexed backup',
        )

    def handle(self, *args, **options):
        if options.get('if_empty'):
            from django.contrib.auth import get_user_model
            from app.models import RuntimeSetting

            if get_user_model().objects.exists() or RuntimeSetting.objects.exists():
                self.stdout.write('Database is not empty; automatic restore skipped.')
                return
            if options.get('reference') or options.get('manifest_file_id'):
                raise CommandError('--if-empty always uses the file_id saved in /backup')
        elif not options.get('confirm', False):
            raise CommandError('Refusing restore: pass --confirm')
        if not settings.TELEGRAM_BACKUP_ENABLED and not (
            settings.BACKUP_BOT_TOKEN or settings.BOT_TOKEN
        ):
            raise CommandError('Telegram backup is disabled')

        manifest_file_id = options['manifest_file_id']
        reference = options['reference']
        backup_token = settings.BACKUP_BOT_TOKEN or settings.BOT_TOKEN
        if manifest_file_id and reference:
            raise CommandError('Use either --manifest-file-id or a reference, not both')
        if options.get('if_empty'):
            try:
                manifest_file_id = get_backup_command_file_id(token=backup_token)
            except TelegramBackupError as error:
                raise CommandError(f'Could not read /backup manifest: {error}') from error
        elif reference and not self._is_message_reference(reference):
            manifest_file_id = reference.strip()

        fd, path = tempfile.mkstemp(suffix='.dump')
        os.close(fd)
        image_archive_path = None
        try:
            try:
                if manifest_file_id:
                    download_manifest_backup(manifest_file_id, path, token=backup_token)
                else:
                    try:
                        backup = self._select_backup(reference)
                    except CommandError:
                        if reference:
                            raise
                        download_manifest_backup(
                            get_backup_command_file_id(token=backup_token), path, token=backup_token
                        )
                    else:
                        if backup.manifest_file_id:
                            manifest_file_id = backup.manifest_file_id
                            download_manifest_backup(
                                backup.manifest_file_id, path, token=backup_token
                            )
                        elif reference:
                            download_backup(backup, path, token=backup_token)
                        else:
                            try:
                                manifest_file_id = get_backup_command_file_id(token=backup_token)
                                download_manifest_backup(
                                    manifest_file_id,
                                    path,
                                    token=backup_token,
                                )
                            except TelegramBackupError:
                                download_backup(backup, path, token=backup_token)
            except TelegramBackupError as error:
                raise CommandError(f'Telegram restore download failed: {error}') from error

            db_conf = settings.DATABASES['default']
            env = {
                **os.environ,
                'PGPASSWORD': db_conf.get('PASSWORD', ''),
                'PGHOST': db_conf.get('HOST', ''),
                'PGPORT': str(db_conf.get('PORT', '5432')),
                'PGUSER': db_conf.get('USER', ''),
            }
            result = subprocess.run(
                [
                    'pg_restore',
                    '--clean',
                    '--if-exists',
                    '--no-owner',
                    '--dbname',
                    db_conf['NAME'],
                    path,
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            if result.returncode:
                raise CommandError('pg_restore failed: ' + result.stderr[-500:])
            if manifest_file_id:
                image_fd, image_archive_path = tempfile.mkstemp(suffix='.images.tar')
                os.close(image_fd)
                download_manifest_artifact(
                    manifest_file_id, 'images', image_archive_path, token=backup_token
                )
                if os.path.getsize(image_archive_path):
                    self._restore_images(image_archive_path)
            restored_settings = import_runtime_settings_snapshot(settings.ENVIRONMENT)
            export_runtime_bootstrap_files(settings.ENVIRONMENT)
            self.stdout.write(f'Restored {restored_settings} local runtime setting(s)')
            self.stdout.write(self.style.SUCCESS('Restore complete'))
        finally:
            if os.path.exists(path):
                os.unlink(path)
            if image_archive_path and os.path.exists(image_archive_path):
                os.unlink(image_archive_path)

    @staticmethod
    def _restore_images(archive_path):
        destination = os.path.realpath(settings.PUBLIC_ARTICLE_MEDIA_ROOT)
        os.makedirs(destination, exist_ok=True)
        with tarfile.open(archive_path, 'r:') as archive:
            for member in archive.getmembers():
                if not (member.isfile() or member.isdir()):
                    raise CommandError('Image backup contains an unsupported file type')
                target = os.path.realpath(os.path.join(destination, member.name))
                if os.path.commonpath((destination, target)) != destination:
                    raise CommandError('Image backup contains an unsafe path')
                if member.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise CommandError('Image backup contains an unreadable file')
                with source, open(target, 'wb') as output:
                    while chunk := source.read(1024 * 1024):
                        output.write(chunk)

    @staticmethod
    def _is_message_reference(reference):
        value = reference.strip()
        if value.isdigit():
            return True
        parsed = urlparse(value)
        return parsed.scheme in ('http', 'https') and parsed.netloc in (
            't.me',
            'www.t.me',
            'telegram.me',
            'www.telegram.me',
        )

    @staticmethod
    def _parse_message_reference(reference):
        reference = reference.strip()
        if reference.isdigit():
            return int(reference)
        parsed = urlparse(reference)
        if parsed.scheme not in ('http', 'https') or parsed.netloc not in (
            't.me',
            'www.t.me',
            'telegram.me',
            'www.telegram.me',
        ):
            raise CommandError('Reference must be a Telegram message id or t.me URL')
        parts = [part for part in parsed.path.split('/') if part]
        if len(parts) != 3 or parts[0] != 'c' or not parts[1].isdigit() or not parts[2].isdigit():
            raise CommandError('Only private-channel URLs like https://t.me/c/4321355963/10 are supported')
        if str(settings.TELEGRAM_BACKUP_CHAT_ID) != f'-100{parts[1]}':
            raise CommandError('Telegram URL points to a different channel')
        return int(parts[2])

    def _select_backup(self, reference):
        if not reference:
            backup = TelegramBackup.objects.filter(
                status=TelegramBackup.Status.UPLOADED
            ).first()
            if backup is None:
                raise CommandError('No uploaded Telegram backup was found in the database')
            return backup

        message_id = self._parse_message_reference(reference)
        backup = (
            TelegramBackup.objects.filter(status=TelegramBackup.Status.UPLOADED)
            .filter(Q(parts__message_id=message_id) | Q(manifest_message_id=message_id))
            .distinct()
            .first()
        )
        if backup is None:
            raise CommandError(
                f'Telegram message {message_id} is not indexed in this database; '
                'use the manifest file_id for a portable restore'
            )
        return backup
