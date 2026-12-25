import logging
import re
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.utils import timezone

from app.telegram_backup_manager import BackupManager
from app.history_parser import (
    close_driver,
    get_total_pages,
    initialize_driver_session,
    is_fatal_selenium_error,
    open_url_safe,
)
from app.management.base import LoggableBaseCommand
from app.models import LogEntry, Show, ShowDuration
from app.services.show_identity import (
    find_exact_movie_match,
    get_show_by_kinopub_id,
    normalize_movie_title,
    normalize_show_type,
    record_kinopub_source,
)
from app.utils import enqueue_show_update
from shared.constants import SERIES_TYPES, SHOW_TYPE_MAPPING, SHOW_TYPES_TRACKED_VIA_NEW_EPISODES


def parse_and_save_catalog_page(driver, mode):
    script = """
    const results = [];
    const blocks = document.querySelectorAll(
        "#items > div[class*='col-'], #items > a.kp-poster"
    );

    blocks.forEach(block => {
        const isKpPoster = block.matches('.kp-poster');
        const linkElement = isKpPoster ? block : block.querySelector('.item-poster a');
        if (!linkElement) return;

        const titleElement = block.querySelector(
            isKpPoster ? '.kp-poster-title' : '.item-title a'
        );
        const originalTitleElement = block.querySelector(
            isKpPoster ? '.kp-poster-sub' : '.item-author a'
        );
        const kinopoiskLink = block.querySelector(".bottomcenter-2x a[href*='kinopoisk.ru']");
        const imdbLink = block.querySelector(".bottomcenter-2x a[href*='imdb.com']");
        const ratingPills = Array.from(block.querySelectorAll('.kp-rating-pill'));
        const kinopoiskRating = isKpPoster
            ? ratingPills.find(pill => !/IMDb/i.test(pill.textContent))
            : kinopoiskLink;
        const imdbRating = isKpPoster
            ? ratingPills.find(pill => /IMDb/i.test(pill.textContent))
            : imdbLink;

        results.push({
            href: linkElement.getAttribute('href'),
            title: titleElement ? titleElement.textContent.trim() : '',
            original_title: originalTitleElement ? originalTitleElement.textContent.trim() : '',
            kinopoisk_url: kinopoiskLink ? kinopoiskLink.getAttribute('href') : null,
            kinopoisk_rating: kinopoiskRating ? kinopoiskRating.textContent.trim() : null,
            imdb_url: imdbLink ? imdbLink.getAttribute('href') : null,
            imdb_rating: imdbRating
                ? imdbRating.textContent.trim().replace(/^IMDb\\s*/i, '')
                : null
        });
    });
    return results;
    """

    try:
        items_data = driver.execute_script(script)
    except Exception as e:
        logging.error('Error executing JS parser: %s', e)
        return 0

    if not items_data:
        return 0

    shows_on_page = []

    for item in items_data:
        try:
            match = re.search(r'/item/view/(\d+)', item['href'])
            if not match:
                continue

            kinopub_id = int(match.group(1))
            title = item['title']
            original_title = item['original_title'] if item['original_title'] else title

            extracted_imdb_id = None
            if item['imdb_url']:
                imdb_match = re.search(r'(tt\d+)', item['imdb_url'])
                if imdb_match:
                    extracted_imdb_id = imdb_match.group(1)

            stored_type, is_3d = normalize_show_type(mode)
            if is_3d:
                title = normalize_movie_title(title)
                original_title = normalize_movie_title(original_title)
            show_data = {
                'kinopub_id': kinopub_id,
                'title': title,
                'original_title': original_title,
                'type': stored_type or SHOW_TYPE_MAPPING.get(mode, mode.capitalize()),
                'is_3d': is_3d,
                'kinopoisk_url': None,
                'kinopoisk_rating': None,
                'imdb_url': None,
                'imdb_rating': None,
                'imdb_id': extracted_imdb_id,
            }

            if item['kinopoisk_url']:
                url = item['kinopoisk_url']
                if '/film/' in url and not url.endswith('/film/'):
                    show_data['kinopoisk_url'] = url
                    if item['kinopoisk_rating']:
                        try:
                            show_data['kinopoisk_rating'] = float(item['kinopoisk_rating'])
                        except ValueError:
                            pass

            if item['imdb_url']:
                url = item['imdb_url']
                if '/title/tt' in url:
                    show_data['imdb_url'] = url
                    if item['imdb_rating']:
                        try:
                            show_data['imdb_rating'] = float(item['imdb_rating'])
                        except ValueError:
                            pass

            shows_on_page.append(show_data)

        except Exception as e:
            logging.error('Error processing item data: %s', e)

    if not shows_on_page:
        return 0

    new_created_count = 0
    for data in shows_on_page:
        k_id = data['kinopub_id']
        i_id = data.get('imdb_id')

        existing_show = get_show_by_kinopub_id(k_id)
        if not existing_show and i_id:
            existing_show = Show.objects.filter(imdb_id=i_id).first()
        if not existing_show and data['type'] == 'Movie':
            existing_show = find_exact_movie_match(
                data['title'],
                data['original_title'],
                include_3d=True,
            )

        if existing_show:
            was_3d = existing_show.is_3d
            had_kinopub_id = bool(existing_show.kinopub_id)
            if not existing_show.kinopub_id and not Show.objects.filter(kinopub_id=k_id).exists():
                if not Show.objects.filter(kinopub_id=k_id).exclude(id=existing_show.id).exists():
                    existing_show.kinopub_id = k_id
            if data['title']:
                existing_show.title = data['title']
            if data['original_title']:
                existing_show.original_title = data['original_title']
            if data['kinopoisk_url']:
                existing_show.kinopoisk_url = data['kinopoisk_url']
            if data['kinopoisk_rating']:
                existing_show.kinopoisk_rating = data['kinopoisk_rating']
            if data['imdb_url']:
                existing_show.imdb_url = data['imdb_url']
            if data['imdb_rating']:
                existing_show.imdb_rating = data['imdb_rating']
            if i_id and not existing_show.imdb_id:
                if not Show.objects.filter(imdb_id=i_id).exclude(id=existing_show.id).exists():
                    existing_show.imdb_id = i_id

            existing_show.save()
            if existing_show.type in SERIES_TYPES and data.get('imdb_url'):
                from app.services.series_reconciliation import reconcile_series_imdb

                existing_show = reconcile_series_imdb(existing_show, i_id or data['imdb_url'])
            # Existing TMDB/IMDb rows can acquire a KinoPub ID during a full
            # scan. They need the same deferred details/duration processing as
            # a newly created row; historically only new rows were enqueued.
            details_needed = (
                not had_kinopub_id
                or existing_show.year is None
                or not existing_show.plot
                or (
                    existing_show.type in SERIES_TYPES
                    and not existing_show.status
                )
            )
            durations_needed = not ShowDuration.objects.filter(show_id=existing_show.id).exists()
            if details_needed or durations_needed:
                enqueue_show_update(
                    [existing_show.id],
                    details=details_needed,
                    durations=durations_needed,
                    ratings=False,
                )
            if data.get('is_3d') and not was_3d:
                existing_show.is_3d = True
                existing_show.save(update_fields=['is_3d', 'updated_at'])
                enqueue_show_update([existing_show.id], details=True, durations=False, ratings=True)
            record_kinopub_source(existing_show, k_id, is_3d=data.get('is_3d', False))
        else:
            if data.get('imdb_id') and Show.objects.filter(imdb_id=data['imdb_id']).exists():
                data['imdb_id'] = None
            created_show = Show.objects.create(**data)
            record_kinopub_source(created_show, k_id, is_3d=data.get('is_3d', False))
            new_created_count += 1
            enqueue_show_update([created_show.id], details=True, durations=True, ratings=True)

    return new_created_count


def run_full_scan_session(headless=True, target_type=None, process_all_pages=False):
    logging.info('--- Starting Full Catalog Scan Session ---')
    driver = None
    total_added = 0

    start_mode = None
    start_page = 1
    resume_window = timezone.now() - timedelta(hours=settings.FULL_SCAN_RESUME_WINDOW_HOURS)

    last_processing_log = (
        LogEntry.objects.filter(
            module='runfullscan',
            level='INFO',
            message__contains='Processing',
            created_at__gte=resume_window,
        )
        .order_by('-created_at')
        .first()
    )

    last_success_log = (
        LogEntry.objects.filter(
            module='runfullscan',
            level='INFO',
            message__contains='Full catalog scan session finished successfully',
            created_at__gte=resume_window,
        )
        .order_by('-created_at')
        .first()
    )

    should_resume = False
    if last_processing_log:
        if not last_success_log or last_processing_log.created_at > last_success_log.created_at:
            should_resume = True
        else:
            logging.info('Previous session finished successfully. Starting fresh scan.')

    if should_resume and last_processing_log:
        match = re.search(r"Processing '(\w+)' page (\d+)", last_processing_log.message)
        if match:
            found_mode = match.group(1)
            found_page = int(match.group(2))

            if target_type:
                if found_mode == target_type:
                    start_mode = found_mode
                    start_page = found_page + 1
                    logging.info(
                        'Resuming scan for specific type %s from page %d.',
                        start_mode,
                        start_page,
                    )
            else:
                start_mode = found_mode
                start_page = found_page + 1
                logging.info(
                    'Resuming scan from %s, page %d based on recent logs.',
                    start_mode,
                    start_page,
                )

    try:
        driver = initialize_driver_session(headless=headless, session_type='aux')
        backup_manager = BackupManager()

        mode_found = not bool(start_mode)

        for mode in SHOW_TYPE_MAPPING:
            if target_type and mode != target_type:
                continue

            if not target_type and mode in SHOW_TYPES_TRACKED_VIA_NEW_EPISODES:
                logging.info(f"Skipping '{mode}' mode by default. Use --type={mode} to force scan.")
                continue

            if not mode_found and mode == start_mode:
                mode_found = True
            if not mode_found:
                logging.info("Skipping mode '%s' to resume.", mode)
                continue

            if driver and driver.current_url:
                current_base_url = driver.current_url.rstrip('/')
                if current_base_url.endswith('/user/login'):
                    current_base_url = settings.SITE_AUX_URL.rstrip('/')
            else:
                current_base_url = settings.SITE_AUX_URL.rstrip('/')

            base_url = f'{current_base_url}/{mode}'

            if driver is None:
                driver = initialize_driver_session(headless=headless, session_type='aux')
                if not driver:
                    logging.error(f'Could not initialize driver for mode {mode}. Skipping.')
                    continue

            driver = open_url_safe(driver, base_url, session_type='aux')
            total_pages = get_total_pages(driver)
            logging.info("Found %d pages for mode '%s'.", total_pages, mode)

            current_page = start_page if mode == start_mode else 1
            start_page = 1

            for page in range(current_page, total_pages + 1):
                if driver is None:
                    logging.info('Restarting Selenium driver...')
                    driver = initialize_driver_session(headless=headless, session_type='aux')
                    if not driver:
                        raise CommandError('Failed to restart driver. Aborting scan.')

                page_url = f'{base_url}?page={page}&per-page=50'

                try:
                    try:
                        _ = driver.current_url
                    except Exception as e:
                        raise Exception(f'Driver unresponsive: {e}') from e

                    driver = open_url_safe(driver, page_url, session_type='aux')
                    added_count = parse_and_save_catalog_page(driver, mode)
                    total_added += added_count

                    logging.info(
                        "Processing '%s' page %d of %d. Saved %d records.",
                        mode,
                        page,
                        total_pages,
                        added_count,
                    )

                    if added_count == 0 and not process_all_pages:
                        logging.info(
                            "No new items found on page %d. Stopping scan for mode '%s'.",
                            page,
                            mode,
                        )
                        break

                    time.sleep(settings.FULL_SCAN_PAGE_DELAY_SECONDS)
                except Exception as e:
                    if is_fatal_selenium_error(e):
                        logging.error('Selenium driver is dead. Restarting session...')
                        close_driver(driver)
                        driver = None
                        continue
                    else:
                        logging.error(f'Error processing page {page} in mode {mode}: {e}')
                        continue

            backup_manager.schedule_backup()

        logging.info(
            '--- Full catalog scan session finished successfully. Total new: %d ---', total_added
        )
        return total_added

    finally:
        close_driver(driver)


class Command(LoggableBaseCommand):
    help = 'Runs a full scan of the site catalog to populate the Show database.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--type',
            type=str,
            dest='type',
            help='Filter shows by type (e.g. serial, movie).',
        )
        parser.add_argument(
            '--all-pages',
            action='store_true',
            dest='all_pages',
            help='Force scanning of all pages even if no new items are found.',
        )

    def handle(self, *args, **options):
        target_type = options.get('type')
        process_all_pages = options.get('all_pages', False)

        if target_type and target_type not in SHOW_TYPE_MAPPING:
            for key, val in SHOW_TYPE_MAPPING.items():
                if val == target_type:
                    target_type = key
                    break

        if target_type and target_type not in SHOW_TYPE_MAPPING:
            raise CommandError(
                f'Invalid type: {target_type}. Choices: {", ".join(SHOW_TYPE_MAPPING.keys())}'
            )
        return str(
            run_full_scan_session(target_type=target_type, process_all_pages=process_all_pages)
        )
