import logging
import time

from django.conf import settings

from app.telegram_backup_manager import BackupManager
from app.history_parser import (
    close_driver,
    get_total_pages,
    initialize_driver_session,
    open_url_safe,
    parse_new_episodes_list,
)
from app.management.base import LoggableBaseCommand
from app.models import Show, ShowDuration
from app.services.show_identity import get_show_by_kinopub_id
from app.tasks import enqueue_show_update, notify_new_episode_task
from shared.constants import SHOW_TYPE_MAPPING, SHOW_TYPES_TRACKED_VIA_NEW_EPISODES
from app.services.series_reconciliation import imdb_title_id
from app.management.commands.link_series_tmdb_ids import kp_title_id


def needs_identity_check_for_new_episode(show, duration_exists):
    """Check source identity only when this feed contains an unseen episode."""
    if not show or duration_exists:
        return False
    if show.tmdb_id or imdb_title_id(show.imdb_id) or imdb_title_id(show.imdb_url) or kp_title_id(show.kinopoisk_url):
        return False
    return not show.__class__.objects.filter(
        pk=show.pk, series_tmdb_link__title_verified=True
    ).exists()


class Command(LoggableBaseCommand):
    help = 'Parses new episodes from /media/new-serial-episodes daily.'

    def handle(self, *args, **options):
        logging.info('--- Starting New Episodes Parser (Main Account) ---')

        driver = initialize_driver_session(headless=True, session_type='main')
        if not driver:
            logging.error('Failed to initialize driver. Aborting.')
            return

        total_processed_count = 0

        try:
            for url_type in SHOW_TYPES_TRACKED_VIA_NEW_EPISODES:
                show_type = SHOW_TYPE_MAPPING[url_type]

                logging.info(f'--- Processing category: {show_type} (type={url_type}) ---')
                base_url = f'{settings.SITE_URL}media/new-serial-episodes?type={url_type}'

                driver = open_url_safe(driver, base_url, session_type='main')
                total_pages = get_total_pages(driver)
                logging.info(f'Found {total_pages} pages of new episodes for {show_type}.')

                stop_parsing = False
                consecutive_empty_pages = 0

                for page in range(1, total_pages + 1):
                    if stop_parsing:
                        break

                    page_url = f'{base_url}&page={page}'
                    logging.info(f'Processing {show_type} page {page}/{total_pages}...')

                    if driver.current_url != page_url:
                        driver = open_url_safe(driver, page_url, headless=True, session_type='main')
                        time.sleep(2)

                    items = parse_new_episodes_list(driver)
                    if not items:
                        logging.warning(f'No items found on page {page}.')
                        consecutive_empty_pages += 1
                        if consecutive_empty_pages >= 3:
                            logging.error(
                                'Stopping %s scan after %d consecutive empty pages; '
                                'the page markup or response may have changed.',
                                show_type,
                                consecutive_empty_pages,
                            )
                            stop_parsing = True
                        continue
                    consecutive_empty_pages = 0

                    new_items_on_page = 0

                    for item in items:
                        kinopub_id = item['show_id']
                        season = item['season']
                        episode = item['episode']

                        show_obj = get_show_by_kinopub_id(kinopub_id)
                        show_exists = show_obj is not None
                        show_has_details = show_exists and show_obj.year is not None

                        duration_exists = False
                        if show_exists:
                            duration_exists = ShowDuration.objects.filter(
                                show=show_obj, season_number=season, episode_number=episode
                            ).exists()

                        if show_has_details and duration_exists:
                            continue

                        logging.info(
                            f'Processing update for: {item["title"]} (KinoPub ID: {kinopub_id})'
                        )

                        show = show_obj
                        created = False
                        if show is None:
                            show, created = Show.objects.get_or_create(
                                kinopub_id=kinopub_id,
                                defaults={
                                    'title': item['title'],
                                    'original_title': item['original_title'],
                                    'type': show_type,
                                },
                            )

                        if not created and show.type != show_type:
                            show.type = show_type
                            show.save(update_fields=['type'])

                        check_identity = needs_identity_check_for_new_episode(show, duration_exists)
                        if not show_has_details or not duration_exists:
                            enqueue_show_update(
                                [show.id],
                                details=not show_has_details or check_identity,
                                durations=not duration_exists,
                                ratings=not show_has_details,
                            )

                            notify_new_episode_task.delay(show.id, season, episode)

                            new_items_on_page += 1
                            total_processed_count += 1

                    if new_items_on_page == 0:
                        logging.info(
                            f'Page {page} contains only existing items. '
                            f'Stopping scan for {show_type}.'
                        )
                        stop_parsing = True

                logging.info(f'--- New Episodes Parser Finished ({url_type}) ---')

            if total_processed_count > 0:
                logging.info(
                    f'Added {total_processed_count} tasks to update queue. Scheduling backup.'
                )
                BackupManager().schedule_backup()
            else:
                logging.info('No new data found across all categories.')

        finally:
            close_driver(driver)
            logging.info('--- New Episodes Parser Session Finished ---')
