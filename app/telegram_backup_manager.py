"""Backup orchestration used by scheduled tasks and management commands."""

import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import time

from django.conf import settings
from django.db.models import Max

from app.models import (
    Code,
    Country,
    Genre,
    Person,
    Show,
    ShowDuration,
    ViewHistory,
    ViewUser,
    ViewUserGroup,
)

from .models import TelegramBackup
from .telegram_backup import (
    TelegramBackupError,
    TelegramBotApi,
    download_backup,
    download_manifest_backup,
    upload_backup,
)


def _pg_dump_command(database_name):
    # Without --file, pg_dump writes the archive to stdout for throttling.
    command = ['pg_dump', '--format=custom', database_name]
    ionice = shutil.which('ionice')
    nice = shutil.which('nice')
    if ionice:
        command = [ionice, '-c', '3', *command]
    if nice:
        command = [nice, '-n', '10', *command]
    return command


def _run_throttled_pg_dump(command, *, env, output_path, max_bytes_per_second):
    """Stream the dump at a capped rate so PostgreSQL gets I/O breathing room."""
    started_at = time.monotonic()
    bytes_written = 0
    with tempfile.TemporaryFile(mode='w+b') as stderr_file:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            env=env,
            bufsize=1024 * 1024,
        )
        try:
            with open(output_path, 'wb') as output_file:
                while chunk := process.stdout.read(1024 * 1024):
                    output_file.write(chunk)
                    bytes_written += len(chunk)
                    target_elapsed = bytes_written / max_bytes_per_second
                    remaining = target_elapsed - (time.monotonic() - started_at)
                    if remaining > 0:
                        time.sleep(remaining)
            return_code = process.wait()
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise
        finally:
            process.stdout.close()

        if return_code:
            stderr_file.seek(0, os.SEEK_END)
            end = stderr_file.tell()
            stderr_file.seek(max(0, end - 500))
            stderr = stderr_file.read().decode('utf-8', errors='replace')
            raise RuntimeError('pg_dump failed: ' + stderr)

    return bytes_written, time.monotonic() - started_at


class BackupManager:
    """Store PostgreSQL dumps and separate image archives in Telegram."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def schedule_backup(self):
        if settings.LOCAL_RUN or settings.DEBUG or settings.ENVIRONMENT != 'PROD':
            logging.info('Backup scheduling is disabled outside production.')
            return
        logging.info('Database backup requested; the next scheduled backup window will check it.')

    @staticmethod
    def _database_changed_since(last_backup_timestamp):
        check_models = [
            Code,
            Country,
            Genre,
            Person,
            Show,
            ShowDuration,
            ViewHistory,
            ViewUser,
            ViewUserGroup,
        ]
        max_updated_at = None
        for model in check_models:
            timestamp = model.objects.aggregate(max_ts=Max('updated_at')).get('max_ts')
            if timestamp and (max_updated_at is None or timestamp > max_updated_at):
                max_updated_at = timestamp
        return max_updated_at, bool(
            max_updated_at and max_updated_at.timestamp() > last_backup_timestamp
        )

    @staticmethod
    def _latest_image_timestamp():
        image_root = settings.PUBLIC_ARTICLE_MEDIA_ROOT
        latest = 0.0
        if not os.path.isdir(image_root):
            return latest
        for root, _directories, filenames in os.walk(image_root):
            for filename in filenames:
                try:
                    latest = max(latest, os.stat(os.path.join(root, filename)).st_mtime)
                except OSError:
                    logging.warning('Could not stat an image backup file; backup may be stale.')
        return latest

    def perform_backup(self, *, force=False):
        data_dir = settings.TELEGRAM_BACKUP_SHARED_DIR
        os.makedirs(data_dir, exist_ok=True)
        last_timestamp_file = os.path.join(data_dir, 'last_db_backup_ts')
        last_backup_timestamp = 0.0
        if os.path.exists(last_timestamp_file):
            try:
                with open(last_timestamp_file, encoding='utf-8') as timestamp_file:
                    last_backup_timestamp = float(timestamp_file.read().strip())
            except (TypeError, ValueError, OSError):
                pass

        max_updated_at, changed = self._database_changed_since(last_backup_timestamp)
        latest_image_timestamp = self._latest_image_timestamp()
        images_changed = latest_image_timestamp > last_backup_timestamp
        latest_change_timestamp = max(
            max_updated_at.timestamp() if max_updated_at else 0.0,
            latest_image_timestamp,
        )
        if not force and not (changed or images_changed):
            logging.info('Database has not changed since last backup. Skipping.')
            return None

        logging.info('Starting PostgreSQL backup for Telegram.')
        TelegramBotApi()
        db_conf = settings.DATABASES['default']
        dump_dir = data_dir if settings.TELEGRAM_BACKUP_LOCAL_FILE_MODE else None
        fd, backup_file_path = tempfile.mkstemp(suffix='.dump', dir=dump_dir)
        os.close(fd)
        if settings.TELEGRAM_BACKUP_LOCAL_FILE_MODE:
            os.chmod(backup_file_path, 0o644)

        try:
            dump_bytes, dump_seconds = _run_throttled_pg_dump(
                _pg_dump_command(db_conf['NAME']),
                env={
                    **os.environ,
                    'PGPASSWORD': db_conf.get('PASSWORD', ''),
                    'PGHOST': db_conf.get('HOST', ''),
                    'PGPORT': str(db_conf.get('PORT', '5432')),
                    'PGUSER': db_conf.get('USER', ''),
                },
                output_path=backup_file_path,
                max_bytes_per_second=settings.TELEGRAM_BACKUP_DUMP_MAX_MBPS * 1024 * 1024,
            )
            if not os.path.exists(backup_file_path) or os.path.getsize(backup_file_path) == 0:
                raise RuntimeError('pg_dump produced no backup file')
            logging.info(
                'PostgreSQL backup dump complete: bytes=%d seconds=%.1f max_mbps=%d',
                dump_bytes,
                dump_seconds,
                settings.TELEGRAM_BACKUP_DUMP_MAX_MBPS,
            )

            image_root = settings.PUBLIC_ARTICLE_MEDIA_ROOT
            os.makedirs(image_root, exist_ok=True)
            image_fd, image_archive_path = tempfile.mkstemp(suffix='.tar', dir=data_dir)
            os.close(image_fd)
            try:
                with tarfile.open(image_archive_path, 'w') as archive:
                    for root, directories, filenames in os.walk(image_root):
                        directories.sort()
                        filenames.sort()
                        for filename in filenames:
                            file_path = os.path.join(root, filename)
                            archive.add(
                                file_path,
                                arcname=os.path.relpath(file_path, image_root),
                                recursive=False,
                            )
                extra_artifacts = [('images', 'public-article-images.tar', image_archive_path)]
            except BaseException:
                os.unlink(image_archive_path)
                raise

            upload_started_at = time.monotonic()
            try:
                backup = upload_backup(
                    backup_file_path,
                    source_filename=settings.TELEGRAM_BACKUP_SOURCE_FILENAME,
                    extra_artifacts=extra_artifacts,
                )
            except TelegramBackupError as error:
                raise RuntimeError(f'Telegram backup failed: {error}') from error

            if latest_change_timestamp:
                with open(last_timestamp_file, 'w', encoding='utf-8', newline='\n') as timestamp_file:
                    timestamp_file.write(str(latest_change_timestamp))
            logging.info(
                'Telegram backup uploaded: backup=%s parts=%d bytes=%d',
                backup.id,
                backup.part_count,
                backup.size_bytes,
            )
            logging.info(
                'Telegram backup upload complete: seconds=%.1f',
                time.monotonic() - upload_started_at,
            )
            return backup
        finally:
            if os.path.exists(backup_file_path):
                os.unlink(backup_file_path)
            if 'image_archive_path' in locals() and image_archive_path and os.path.exists(image_archive_path):
                os.unlink(image_archive_path)

    def restore_from_backup(self, reference=None):
        """Download a verified dump, without invoking destructive pg_restore."""
        if reference and not reference.strip().isdigit() and not reference.strip().startswith(('http://', 'https://')):
            fd, path = tempfile.mkstemp(suffix='.dump')
            os.close(fd)
            try:
                download_manifest_backup(reference.strip(), path)
                return path
            except Exception:
                if os.path.exists(path):
                    os.unlink(path)
                raise

        backup = self._select_indexed_backup(reference)
        fd, path = tempfile.mkstemp(suffix='.dump')
        os.close(fd)
        try:
            download_backup(backup, path)
            return path
        except Exception:
            if os.path.exists(path):
                os.unlink(path)
            raise

    @staticmethod
    def _select_indexed_backup(reference=None):
        if not reference:
            backup = TelegramBackup.objects.filter(status=TelegramBackup.Status.UPLOADED).first()
            if backup is None:
                raise TelegramBackupError('No uploaded Telegram backup was found in the database')
            return backup

        value = reference.strip()
        if value.isdigit():
            message_id = int(value)
        else:
            from urllib.parse import urlparse

            parsed = urlparse(value)
            path_parts = [part for part in parsed.path.split('/') if part]
            if (
                parsed.scheme not in ('http', 'https')
                or parsed.netloc not in ('t.me', 'www.t.me', 'telegram.me', 'www.telegram.me')
                or len(path_parts) != 3
                or path_parts[0] != 'c'
                or not path_parts[1].isdigit()
                or not path_parts[2].isdigit()
                or str(settings.TELEGRAM_BACKUP_CHAT_ID) != f'-100{path_parts[1]}'
            ):
                raise TelegramBackupError('Reference must be a message id or a URL for the backup channel')
            message_id = int(path_parts[2])

        backup = (
            TelegramBackup.objects.filter(status=TelegramBackup.Status.UPLOADED)
            .filter(parts__message_id=message_id)
            .first()
        )
        if backup is None:
            backup = TelegramBackup.objects.filter(
                status=TelegramBackup.Status.UPLOADED,
                manifest_message_id=message_id,
            ).first()
        if backup is None:
            raise TelegramBackupError(f'Telegram message {message_id} is not indexed in this database')
        return backup
