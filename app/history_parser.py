import base64
import json
import logging
import re
import shutil
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings
from django.db.models import Max, Q
from django.utils import timezone
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions
from selenium.webdriver.support.ui import WebDriverWait

from app.telegram_backup_manager import BackupManager
from app.kinopub_http import (
    KinopubHttpDriver,
    KinopubHttpError,
    _is_authentication_failure,
    _distributed_profile_lock,
    notify_browser_fallback_once,
)
from app.models import (
    Code,
    Country,
    Genre,
    Person,
    Show,
    ShowCrew,
    ShowDuration,
    ShowPoster,
    ViewHistory,
)
from app.remote_browser import RemoteBrowserDriver, RemoteBrowserError
from app.services.person_matching import find_person_for_kinopub
from app.services.show_duration import upsert_show_duration
from app.services.show_identity import (
    find_exact_movie_match,
    get_show_by_kinopub_id,
    normalize_movie_title,
    normalize_show_type,
    record_kinopub_source,
)
from app.services.show_merge import merge_show_records
from app.signals import view_history_created
from app.utils import enqueue_show_update, normalize_country_name
from shared.constants import (
    DATE_FORMAT,
    MONTHS_MAP,
    SERIES_TYPES,
    SHOW_STATUS_MAPPING,
    SHOW_TYPE_MAPPING,
    ParserSessionType,
    ShowType,
)
from shared.formatters import format_se


DETAIL_REFRESH_INTERVAL = timedelta(days=14)
RUSSIAN_GENITIVE_MONTHS = {
    'января': '01',
    'февраля': '02',
    'марта': '03',
    'апреля': '04',
    'мая': '05',
    'июня': '06',
    'июля': '07',
    'августа': '08',
    'сентября': '09',
    'октября': '10',
    'ноября': '11',
    'декабря': '12',
}


def _month_number(month_name):
    normalized = str(month_name).strip().lower()
    return (
        MONTHS_MAP.get(month_name)
        or MONTHS_MAP.get(normalized.capitalize())
        or RUSSIAN_GENITIVE_MONTHS.get(normalized)
    )


def _get_stale_history_detail_ids(show_ids, now=None):
    """Return history shows whose KinoPub description should be refreshed."""
    if not show_ids:
        return []

    cutoff = (now or timezone.now()) - DETAIL_REFRESH_INTERVAL
    return list(
        Show.objects.filter(id__in=show_ids)
        .filter(Q(plot__isnull=True) | Q(plot='') | Q(updated_at__lt=cutoff))
        .values_list('id', flat=True)
    )


def is_cloudflare_page(driver):
    """Проверяет, является ли текущая страница заглушкой Cloudflare."""
    try:
        title = driver.title
        page_source = driver.page_source
        return (
            'Один момент' in title
            or 'Just a moment' in title
            or 'challenges.cloudflare.com' in page_source
            or '/cdn-cgi/challenge-platform/' in page_source
        )
    except Exception:
        return False


def is_empty_browser_page(driver):
    """Detect the tiny empty document returned by a failed remote navigation."""
    try:
        source = re.sub(r'\s+', '', driver.page_source or '').lower()
    except Exception:
        return False
    return source.startswith('<html') and '<body></body>' in source and len(source) <= 128


def _wait_for_browser_document(driver, timeout=20):
    """Wait for a transient empty remote document to finish loading."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_empty_browser_page(driver):
            return True
        time.sleep(0.5)
    return not is_empty_browser_page(driver)


def navigate_with_empty_page_recovery(driver, url):
    """Retry one navigation when Chromium returns an empty document."""
    driver.get(url)
    if _wait_for_browser_document(driver):
        return driver

    logging.warning(
        'AssetHub returned an empty document for %s. Waiting ended; reloading page once.', url
    )
    try:
        driver.refresh()
    except Exception as exc:
        logging.warning('Reload failed for empty document %s: %s', url, exc)
    if _wait_for_browser_document(driver):
        return driver

    logging.warning('Page reload did not recover %s. Restarting browser once.', url)
    driver.restart()
    time.sleep(1)
    driver.get(url)
    if not _wait_for_browser_document(driver):
        raise RemoteBrowserError(f'AssetHub returned an empty document for {url}')
    return driver


def is_fatal_selenium_error(e):
    """Определяет, является ли ошибка критической для сессии драйвера."""
    err_str = str(e).lower()
    return (
        'driver unresponsive' in err_str
        or 'connection refused' in err_str
        or 'max retries exceeded' in err_str
        or 'invalid session' in err_str
        or 'session was replaced by a newer session' in err_str
        or 'browser session is not available in this worker' in err_str
        or 'remote end closed connection' in err_str
        or 'remotedisconnected' in err_str
        or 'protocolerror' in err_str
        or 'err_name_not_resolved' in err_str
    )


def is_recovery_stale_element_error(e):
    """Возвращает True, если WebElement устарел из-за восстановления браузера."""
    return (
        isinstance(e, StaleElementReferenceException)
        or 'browser element reference was invalidated by session recovery' in str(e).lower()
    )


def close_driver(driver):
    if driver:
        logging.info('Closing browser session.')
        try:
            driver.quit()
        except Exception:
            pass

    def do_nothing():
        pass

    if driver:
        driver.quit = do_nothing


def _extract_int_from_string(text):
    if not text:
        return None
    digits = ''.join(c for c in text if c.isdigit())
    if not digits:
        return None
    return int(digits)


def _update_related_objects_from_details(elements_data, model, relation, kinopub_id, label):
    if not elements_data:
        return

    related_objects = []
    elements = elements_data.find_elements(By.TAG_NAME, 'a')
    for el in elements:
        name = el.get_attribute('textContent').strip()
        if name:
            if model is Country:
                name = normalize_country_name(name)
            obj, _ = model.objects.update_or_create(name=name)
            related_objects.append(obj)

    if related_objects:
        relation.set(related_objects)
    else:
        # An empty result can mean that the KinoPub markup was not parsed,
        # not that the show has no countries/genres. Never destroy values
        # populated by another source on a failed or changed page layout.
        logging.warning(
            'Could not parse %s links for KinoPub show %s; preserving existing relations.',
            label,
            kinopub_id,
        )


def _update_show_details_once(
    driver,
    kinopub_id,
    force=False,
    session_type=ParserSessionType.MAIN,
):
    target_path = f'item/view/{kinopub_id}'
    base_url = (
        settings.SITE_URL if session_type == ParserSessionType.MAIN else settings.SITE_AUX_URL
    )

    try:
        driver = open_url_safe(
            driver, f'{base_url.rstrip("/")}/{target_path}', session_type=session_type
        )
        time.sleep(2)
    except StaleElementReferenceException:
        raise
    except Exception as e:
        logging.error(f'Error navigating to show page {kinopub_id}: {e}')
        return

    current_url = driver.current_url
    if (
        'chrome-error://' in current_url
        or 'ERR_NAME_NOT_RESOLVED' in current_url
        or 'ERR_NAME_NOT_RESOLVED' in driver.page_source
    ):
        logging.error(
            f'Failed to fetch show {kinopub_id}: Network/DNS error (ERR_NAME_NOT_RESOLVED).'
        )
        return

    if '/user/login' in current_url:
        logging.error(f'Failed to fetch show {kinopub_id}: Stuck on login page.')
        return

    page_title = driver.title.strip()
    if page_title == 'Not Found (#404)':
        logging.warning(f'Show {kinopub_id} returned 404 (Not Found).')
        return

    try:
        wait = WebDriverWait(driver, 10)
        try:
            info_table = wait.until(
                expected_conditions.presence_of_element_located(
                    (By.CSS_SELECTOR, 'table.table-striped, dl.kp-dl')
                )
            )
        except TimeoutException:
            page_text = driver.find_element(By.TAG_NAME, 'body').text
            if 'Запрошенная страница не найдена' in page_text:
                logging.warning(f'Show {kinopub_id} returned 404 content.')
                return

            logging.warning(f'Info table not found for show {kinopub_id}. Metadata update aborted.')
            return

        try:
            # KinoPub currently renders the item title as h1.iv-title-ru.
            # Keep h3/h1 fallbacks for older or alternate page layouts.
            title_elem = None
            for selector in ('h1.iv-title-ru', 'h3', 'h1'):
                elements = driver.find_elements(By.CSS_SELECTOR, selector)
                if elements:
                    title_elem = elements[0]
                    break

            if title_elem is None:
                raise NoSuchElementException('Item title element not found')

            title_text = driver.execute_script(
                'return Array.from(arguments[0].childNodes)'
                '.filter(n => n.nodeType === Node.TEXT_NODE)'
                ".map(n => n.textContent).join('').trim();",
                title_elem,
            )
            if not title_text:
                full_title_text = title_elem.text
                try:
                    small_text = title_elem.find_element(By.TAG_NAME, 'small').text
                    title_text = full_title_text.replace(small_text, '').strip()
                except NoSuchElementException:
                    title_text = full_title_text.split('\n')[0].strip()
        except NoSuchElementException:
            title_text = ''
            title_elem = None

        forbidden_titles = {
            'Авторизация',
            'Browser',
            '404 Not Found',
            'Not Found (#404)',
            'Error',
            'Cloudflare',
            'Один момент',
            'Just a moment',
        }
        if not title_text or title_text in forbidden_titles:
            logging.error(
                f'Detected invalid header '
                f'"{title_text}" for KinoPub ID {kinopub_id}. Aborting save.'
            )
            return

        show = get_show_by_kinopub_id(kinopub_id)
        show_was_new = show is None
        if show:
            if not force:
                three_months_ago = timezone.now() - timedelta(days=90)
                if show.year is not None and show.updated_at >= three_months_ago:
                    return
        else:
            show = Show(
                kinopub_id=kinopub_id,
                type='Unknown',
                title=title_text,
                original_title=title_text,
            )

        source_is_3d = False
        logging.info(f'Fetching extended details for show kinopub_id={kinopub_id}')

        if title_text:
            show.title = title_text

        try:
            small_elem = title_elem.find_element(By.TAG_NAME, 'small')
            raw_orig = small_elem.text
        except NoSuchElementException:
            original_title_elements = driver.find_elements(By.CSS_SELECTOR, '.iv-title-orig')
            if not original_title_elements:
                original_title_elements = driver.find_elements(
                    By.CSS_SELECTOR, '.kp-head-orig'
                )
            raw_orig = original_title_elements[0].text if original_title_elements else ''

        try:
            clean_orig = re.sub(
                r'\+?\s*(?:HD|4K|UHD|3D|AC3|5\.1|7\.1)\b', '', raw_orig, flags=re.IGNORECASE
            )
            clean_orig = ' '.join(clean_orig.split()).strip()
            if clean_orig:
                show.original_title = clean_orig
        except Exception:
            pass

        try:
            plot_elem = driver.find_element(By.ID, 'plot')
            p_text = plot_elem.text.strip()
            if p_text:
                show.plot = p_text
        except NoSuchElementException:
            try:
                plot_elem = driver.find_element(By.ID, 'kpPlot')
                p_text = plot_elem.text.strip()
                if p_text:
                    show.plot = p_text
            except NoSuchElementException:
                pass

        def get_row_data(text_label):
            labels = info_table.find_elements(By.TAG_NAME, 'dt')
            if labels:
                values = info_table.find_elements(By.TAG_NAME, 'dd')
                for index, label in enumerate(labels):
                    if text_label in label.text and index < len(values):
                        return values[index]
                return None

            try:
                row = info_table.find_element(
                    By.XPATH,
                    f".//tr[td[1][descendant-or-self::*[contains(text(), '{text_label}')]]]",
                )
                return row.find_element(By.CSS_SELECTOR, 'td:nth-child(2)')
            except NoSuchElementException:
                return None

        year_data = get_row_data('Год выхода')
        if year_data:
            y_val = _extract_int_from_string(year_data.text)
            if y_val:
                show.year = y_val
            try:
                link = year_data.find_element(By.TAG_NAME, 'a')
                href = link.get_attribute('href')
                types_pattern = '|'.join(SHOW_TYPE_MAPPING.keys())
                type_match = re.search(f'/({types_pattern})', href)
                if type_match:
                    type_key = type_match.group(1)
                    show.type, source_is_3d = normalize_show_type(type_key)
                    show.is_3d = show.is_3d or source_is_3d
                    if source_is_3d:
                        show.title = normalize_movie_title(show.title)
                        show.original_title = normalize_movie_title(show.original_title)
            except NoSuchElementException:
                pass

        status_data = get_row_data('Статус')
        if status_data:
            raw_status = status_data.text.strip()
            if raw_status:
                show.status = SHOW_STATUS_MAPPING.get(raw_status, raw_status)

        rating_data = get_row_data('Рейтинг')
        if rating_data:
            try:
                kinopoisk_link = rating_data.find_element(
                    By.CSS_SELECTOR, "a[href*='kinopoisk.ru']"
                )
                href = kinopoisk_link.get_attribute('href')
                if '/film/' in href and not href.endswith('/film/'):
                    show.kinopoisk_url = href
                    show.kinopoisk_rating = float(kinopoisk_link.text)
                    votes_element = kinopoisk_link.find_element(
                        By.XPATH, './following-sibling::small'
                    )
                    v_val = _extract_int_from_string(votes_element.text)
                    if v_val:
                        show.kinopoisk_votes = v_val
            except (NoSuchElementException, ValueError):
                pass
            try:
                imdb_link = rating_data.find_element(By.CSS_SELECTOR, "a[href*='imdb.com']")
                show.imdb_url = imdb_link.get_attribute('href')
            except (NoSuchElementException, ValueError):
                pass

        show_fields = [
            'title',
            'original_title',
            'plot',
            'year',
            'type',
            'status',
            'kinopoisk_url',
            'kinopoisk_rating',
            'kinopoisk_votes',
            'imdb_url',
            'is_3d',
        ]
        if show._state.adding:
            show.save()
        else:
            # IMDb ratings and votes are owned by the official dataset sync.
            # Field-scoped updates prevent a concurrent IMDb batch from being
            # overwritten by this stale Show instance.
            show.save(update_fields=[*show_fields, 'updated_at'])

        if source_is_3d and show_was_new:
            # A newly discovered 3D page must reuse an existing normal movie.
            # The match is deliberately exact and year-scoped; ambiguous
            # same-name films remain separate for manual review.
            canonical = find_exact_movie_match(
                show.title,
                show.original_title,
                show.year,
                exclude_id=show.id,
            )
            if canonical and canonical.id != show.id:
                duplicate_id = show.id
                merge_show_records(canonical.id, duplicate_id)
                show = Show.objects.get(pk=canonical.id)

        record_kinopub_source(show, kinopub_id, is_3d=source_is_3d)
        if show.type in SERIES_TYPES:
            from app.services.series_reconciliation import reconcile_series_content

            show = reconcile_series_content(show)

        for label, model, relation in [
            ('Страна', Country, show.countries),
            ('Жанр', Genre, show.genres),
        ]:
            elements_data = get_row_data(label)
            _update_related_objects_from_details(elements_data, model, relation, kinopub_id, label)

        crew_labels = ['Создатель', 'Режиссёр', 'В ролях']
        for label in crew_labels:
            elements_data = get_row_data(label)
            if elements_data:
                elements = elements_data.find_elements(By.TAG_NAME, 'a')
                for link_element in elements:
                    name = link_element.get_attribute('textContent').strip()
                    if name:
                        person = find_person_for_kinopub(name=name, show=show)
                        if not person:
                            # Person names are not unique: create a new
                            # source-less row when the normalized name is
                            # ambiguous for this show.
                            person = Person.objects.create(name=name)
                        ShowCrew.objects.update_or_create(
                            show=show,
                            person=person,
                            profession=label,
                            create_defaults={
                                'canonical_person_id': person.master_person_id or person.id,
                            },
                        )

        if show.type in SERIES_TYPES and show.imdb_url:
            from app.services.series_reconciliation import reconcile_series_imdb

            show = reconcile_series_imdb(show)

        if show.type in SERIES_TYPES and not show.status:
            logging.warning(
                'KinoPub details for show %s contain no usable status; '
                'the update will be retried.',
                kinopub_id,
            )
            return None

    except Exception as e:
        logging.error(
            f'An error occurred while updating show details for kinopub_id={kinopub_id}: {e}'
        )
        raise
    return show


def update_show_details(
    driver,
    kinopub_id,
    force=False,
    session_type=ParserSessionType.MAIN,
):
    """Update one show, reacquiring the whole page after browser recovery.

    A gateway recovery invalidates every remote WebElement ID obtained before
    the recovery. Retrying only the failed Selenium command is therefore
    incorrect: the page and all dependent elements must be reacquired.
    """
    try:
        return _update_show_details_once(
            driver,
            kinopub_id,
            force=force,
            session_type=session_type,
        )
    except StaleElementReferenceException:
        logging.warning(
            'Browser recovered while updating show %s; reacquiring the page and retrying once.',
            kinopub_id,
        )
        return _update_show_details_once(
            driver,
            kinopub_id,
            force=force,
            session_type=session_type,
        )


def get_chrome_major_version():
    for executable in ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser']:
        path = shutil.which(executable)
        if path:
            try:
                output = subprocess.check_output([path, '--version'], text=True)
                match = re.search(r'(\d+)\.', output)
                if match:
                    return int(match.group(1))
            except Exception:
                continue
    logging.warning('Could not detect Chrome version automatically')
    return None


def setup_driver(headless=True, profile_key=ParserSessionType.MAIN, randomize=False):
    profile_name = (
        'kinopub-aux' if str(profile_key) == str(ParserSessionType.AUX) else 'kinopub-main'
    )
    initial_url = settings.SITE_AUX_URL if profile_name.endswith('-aux') else settings.SITE_URL
    return RemoteBrowserDriver(
        api_url=settings.BROWSER_GATEWAY_URL,
        token=settings.BROWSER_GATEWAY_TOKEN,
        profile_key=profile_name,
        initial_url=initial_url,
        timeout=settings.BROWSER_GATEWAY_TASK_TIMEOUT_SECONDS,
    )

    # Kept below temporarily as a source reference for the browser settings that
    # were moved to AssetHub. It is unreachable: Kinopub never starts Chromium.
    """
    if headless:
        try:
            subprocess.run(
                ['legacy_process_cleanup'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            subprocess.run(
                ['legacy_process_cleanup'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(1)
        except Exception:
            pass

    options = legacy_chrome_options()
    options.add_argument('--no-sandbox')
    options.add_argument('--disable-setuid-sandbox')
    options.add_argument('--disable-dev-shm-usage')
    options.add_argument('--remote-debugging-host=127.0.0.1')
    options.add_argument('--ignore-certificate-errors')
    options.add_argument('--ignore-ssl-errors=yes')
    options.add_argument('--no-zygote')
    options.add_argument('--disable-async-dns')
    options.add_argument('--js-flags=--max-old-space-size=256')
    options.add_argument('--disk-cache-size=1')
    options.add_argument('--media-cache-size=1')

    options.add_argument('--disable-blink-features=AutomationControlled')
    options.add_argument('--disable-infobars')
    options.add_argument('--lang=ru-RU,ru')
    options.add_argument(
        '--user-agent=Mozilla/5.0 (X11; Linux x86_64)'
        ' AppleWebKit/537.36 (KHTML, like Gecko)'
        ' Chrome/131.0.0.0 Safari/537.36'
    )

    options.add_argument('--autoplay-policy=user-gesture-required')
    options.add_argument('--mute-audio')
    options.add_argument(
        '--disable-features=PreloadMediaEngagementData,MediaEngagementBypassAutoplayPolicies'
    )

    if randomize:
        width = random.randint(1024, 1920)
        height = random.randint(768, 1080)
        options.add_argument(f'--window-size={width},{height}')
    else:
        options.add_argument('--window-size=1920,1080')

    options.page_load_strategy = 'eager'
    options.add_experimental_option(
        'prefs',
        {
            'profile.managed_default_content_settings.images': 2,
            'intl.accept_languages': 'ru-RU,ru,en-US,en',
        },
    )

    user_data_dir = os.path.join(tempfile.gettempdir(), f'legacy_browser_data_{profile_key}')
    if os.path.exists(user_data_dir):
        for _ in range(3):
            try:
                shutil.rmtree(user_data_dir, ignore_errors=True)
                if not os.path.exists(user_data_dir):
                    break
                time.sleep(1)
            except Exception:
                pass

    source_legacy_driver = None
    if os.path.exists('/home/app/bin/legacy-driver'):
        source_legacy_driver = '/home/app/bin/legacy-driver'
    elif os.path.exists('/usr/bin/legacy-driver'):
        source_legacy_driver = '/usr/bin/legacy-driver'

    driver_executable_path = None
    if source_legacy_driver:
        unique_driver_path = os.path.join(tempfile.gettempdir(), f'legacy_driver_{profile_key}')
        try:
            if os.path.exists(unique_driver_path):
                os.remove(unique_driver_path)
            shutil.copy(source_legacy_driver, unique_driver_path)
            os.chmod(unique_driver_path, 0o755)
            driver_executable_path = unique_driver_path
        except Exception as e:
            logging.error(f'Failed to copy legacy driver for {profile_key}: {e}')
            driver_executable_path = source_legacy_driver

    if headless:
        options.add_argument('--headless=new')
        options.add_argument('--disable-gpu')

    browser_executable_path = '/usr/bin/chromium'
    if not os.path.exists(browser_executable_path):
        browser_executable_path = None

    chrome_version = get_chrome_major_version()

    driver = legacy_chrome(
        options=options,
        browser_executable_path=browser_executable_path,
        driver_executable_path=driver_executable_path,
        user_data_dir=user_data_dir,
        version_main=chrome_version,
    )

    # Блокировка загрузки медиа-файлов на сетевом уровне
    driver.execute_cdp_cmd('Network.enable', {})
    driver.execute_cdp_cmd(
        'Network.setBlockedURLs',
        {
            'urls': [
                '*.mp4',
                '*.m3u8',
                '*.ts',
                '*.webm',
                '*.mp3',
                '*.aac',
                '*.png',
                '*.jpg',
                '*.jpeg',
                '*.gif',
                '*.svg',
                '*.woff',
                '*.woff2',
            ]
        },
    )

    driver.set_page_load_timeout(60)
    return driver
    """


def save_cookies(driver, file_path):
    if hasattr(driver, 'persist_cookies'):
        driver.persist_cookies()
        return
    raise RuntimeError('local cookie persistence is disabled; use AssetHub browser gateway')


LOGIN_INPUT_SELECTORS = (
    (By.ID, 'login-form-login'),
    (By.CSS_SELECTOR, 'form#login-form input[name="login-form[login]"]'),
)
PASSWORD_INPUT_SELECTORS = (
    (By.ID, 'login-form-password'),
    (By.CSS_SELECTOR, 'form#login-form input[name="login-form[password]"]'),
)
CODE_INPUT_SELECTORS = (
    (By.ID, 'login-form-formcode'),
    (By.CSS_SELECTOR, 'form#login-form input[name="login-form[formcode]"]'),
    (By.CSS_SELECTOR, 'form#login-form input[id*="formcode"]'),
    (By.CSS_SELECTOR, 'form#login-form input[name*="code"]'),
)
SUBMIT_SELECTORS = (
    (By.CSS_SELECTOR, '#login-form button[type="submit"]'),
    (By.CSS_SELECTOR, 'form#login-form input[type="submit"]'),
)
RESEND_CODE_SELECTORS = (
    (By.ID, 'resend-code'),
    (By.CSS_SELECTOR, '#login-form button[name="login-form[resend]"]'),
)


def _is_login_url(current_url, login_url):
    """Compare login paths without being fooled by query strings or slashes."""
    try:
        return urlparse(current_url).path.rstrip('/') == urlparse(login_url).path.rstrip('/')
    except (TypeError, ValueError):
        return login_url.rstrip('/') in str(current_url).rstrip('/')


def _find_first_element(driver, selectors, visible=False):
    for by, selector in selectors:
        try:
            elements = driver.find_elements(by, selector)
            for element in elements:
                if not visible or element.is_displayed():
                    return element
        except (NoSuchElementException, StaleElementReferenceException):
            continue
    return None


def _login_error_text(driver):
    """Return a short, non-sensitive validation error from the login page."""
    texts = []
    for by, selector in (
        (By.CSS_SELECTOR, '#login-form .help-block'),
        (By.CSS_SELECTOR, '#login-form .alert-danger'),
        (By.CSS_SELECTOR, '#login-form .error-summary'),
        (By.CSS_SELECTOR, 'body .alert-danger'),
        (By.CSS_SELECTOR, 'body [role="alert"]'),
        (By.CSS_SELECTOR, 'body .invalid-feedback'),
        (By.CSS_SELECTOR, 'body [class*="error"]'),
    ):
        try:
            for element in driver.find_elements(by, selector):
                value = ' '.join(element.text.split())
                if value and value not in texts:
                    texts.append(value)
        except (NoSuchElementException, StaleElementReferenceException):
            continue
    return ' | '.join(texts)[:500]


def _login_diagnostics(driver):
    """Collect safe diagnostics; never include input values or page HTML."""
    try:
        current_url = driver.current_url
    except Exception as exc:
        current_url = f'<unavailable: {type(exc).__name__}>'
    try:
        title = driver.title
    except Exception as exc:
        title = f'<unavailable: {type(exc).__name__}>'
    error_text = _login_error_text(driver)
    diagnostics = f'url={current_url!r}, title={title!r}'
    if error_text:
        diagnostics += f', form_error={error_text!r}'
    return diagnostics


def _save_login_screenshot(driver, label):
    """Save a visual checkpoint from the remote browser for login debugging."""
    try:
        result = driver.execute_cdp_cmd('Page.captureScreenshot', {'format': 'png'})
        image_data = result.get('data') if isinstance(result, dict) else None
        if not image_data:
            return None
        path = Path('/data') / f'kinopub_login_{label}.png'
        path.write_bytes(base64.b64decode(image_data))
        return str(path)
    except Exception as exc:
        logging.warning('Could not save Kinopub login screenshot (%s): %s', label, exc)
        return None


def _login_form_state(driver):
    """Return non-sensitive DOM state proving what happened to the login form."""
    try:
        return driver.execute_script(
            """
            const form = document.querySelector('#login-form');
            const code = document.querySelector('#login-form input[name=\"login-form[formcode]\"]');
            const button = document.querySelector('#login-form button[type=\"submit\"], #login-form input[type=\"submit\"]');
            return {
                form_present: Boolean(form),
                form_method: form ? (form.method || '').toUpperCase() : null,
                form_action: form ? form.action : null,
                code_present: Boolean(code),
                code_visible: Boolean(code && code.offsetParent !== null),
                submit_present: Boolean(button),
                submit_disabled: Boolean(button && button.disabled),
                active_tag: document.activeElement ? document.activeElement.tagName : null,
                active_id: document.activeElement ? document.activeElement.id : null,
            };
            """
        )
    except Exception as exc:
        return {'error': type(exc).__name__}


def _two_factor_input_state(code_input, submit_btn):
    """Return safe input/button metadata without exposing the OTP itself."""
    try:
        value = code_input.get_attribute('value') or ''
        return {
            'input_id': code_input.get_attribute('id'),
            'input_name': code_input.get_attribute('name'),
            'input_type': code_input.get_attribute('type'),
            'value_length': len(value),
            'maxlength': code_input.get_attribute('maxlength'),
            'button_id': submit_btn.get_attribute('id'),
            'button_name': submit_btn.get_attribute('name'),
            'button_value': submit_btn.get_attribute('value'),
            'button_type': submit_btn.get_attribute('type'),
        }
    except Exception as exc:
        return {'error': type(exc).__name__}


def _submit_two_factor_code(driver, code_input, submit_btn, code):
    """Fill 2FA and use Kinopub's normal submit-button handler.

    Some Chromium/remote-driver combinations report a successful click while
    the page's JS-backed input has not received the value, so synchronize it
    before invoking the same button click as a normal Kinopub user.
    """
    normalized_code = str(code).strip()
    code_input.clear()
    code_input.send_keys(normalized_code)

    try:
        entered_value = code_input.get_attribute('value')
    except Exception:
        entered_value = None

    if entered_value != normalized_code:
        try:
            driver.execute_script(
                """
                const input = arguments[0];
                const value = arguments[1];
                input.value = value;
                input.dispatchEvent(new Event('input', {bubbles: true}));
                input.dispatchEvent(new Event('change', {bubbles: true}));
                """,
                code_input,
                normalized_code,
            )
        except Exception:
            logging.debug('Could not synchronize the 2FA input value through JavaScript.')

    logging.info(
        'Kinopub 2FA input prepared: %s',
        _two_factor_input_state(code_input, submit_btn),
    )
    submit_btn.click()
    logging.info(
        'Kinopub 2FA click completed. Form state: %s. Screenshot: %s',
        _login_form_state(driver),
        _save_login_screenshot(driver, 'after_submit'),
    )


def _click_resend_code_if_available(driver):
    """Ask Kinopub for one fresh code after a rejected code."""
    # The button is rendered by Kinopub's JS and the remote AssetHub worker
    # can return an element reference whose click does not reach the page's
    # event handler.  Prefer a fresh DOM lookup and keep a JS fallback.
    resend_btn = _find_first_element(driver, RESEND_CODE_SELECTORS, visible=False)
    if resend_btn is None:
        return False
    try:
        result = driver.execute_script(
            """
            const button = document.querySelector('#resend-code') ||
                document.querySelector('#login-form button[name="login-form[resend]"]');
            if (!button || !button.form) {
                return {ok: false, reason: 'missing'};
            }
            if (!button.disabled && button.getAttribute('aria-disabled') !== 'true' &&
                button.offsetParent !== null) {
                button.click();
                return {ok: true, method: 'click'};
            }

            // The countdown is client-side. If it gets stuck in the remote
            // Chromium, submit the same form with the resend submitter's
            // name/value so the server still receives login-form[resend].
            if (!button.name) {
                return {ok: false, reason: 'button has no name'};
            }
            const submitter = document.createElement('input');
            submitter.type = 'hidden';
            submitter.name = button.name;
            submitter.value = button.value || '';
            button.form.appendChild(submitter);
            HTMLFormElement.prototype.submit.call(button.form);
            return {ok: true, method: 'form-submit'};
            """
        )
        if isinstance(result, dict) and result.get('ok') is True:
            return True

        # Compatibility fallback for an older gateway that cannot execute
        # JavaScript on the current page.
        if resend_btn.is_displayed() and resend_btn.is_enabled():
            resend_btn.click()
            return True
        return False
    except (NoSuchElementException, StaleElementReferenceException):
        return False
    except Exception as exc:
        logging.debug('Could not click Kinopub 2FA resend button: %s', exc)
        return False


def _submit_login_form(driver, login, password, login_url):
    """Fill and submit the normal Kinopub login form."""
    wait = WebDriverWait(driver, 30, poll_frequency=1)
    login_input = wait.until(lambda d: _find_first_element(d, LOGIN_INPUT_SELECTORS))
    password_input = wait.until(lambda d: _find_first_element(d, PASSWORD_INPUT_SELECTORS))
    submit_btn = wait.until(
        lambda d: next(
            (
                element
                for element in (
                    _find_first_element(d, (selector,), visible=True)
                    for selector in SUBMIT_SELECTORS
                )
                if element and element.is_enabled()
            ),
            None,
        )
    )
    login_input.clear()
    login_input.send_keys(login)
    password_input.clear()
    password_input.send_keys(password)
    time.sleep(1)
    submit_btn.click()
    return _wait_for_login_state(driver, login_url, timeout=20)


def _restart_login_for_two_factor(driver, login, password, login_url):
    """Re-enter credentials until Kinopub exposes its existing 2FA form."""
    last_state = 'timeout'
    for attempt in range(1, 4):
        navigate_with_empty_page_recovery(driver, login_url)
        last_state = _submit_login_form(driver, login, password, login_url)
        logging.info(
            'Kinopub relogin attempt %d: state=%s. Diagnostics: %s',
            attempt,
            last_state,
            _login_diagnostics(driver),
        )
        if last_state in ('authenticated', '2fa'):
            return last_state
        error_text = _login_error_text(driver).lower()
        if 'код уже отправлен' not in error_text:
            return last_state
        # Kinopub may render the "already sent" notice before it restores
        # the code form. Give its login page a short moment and retry.
        time.sleep(2)
    return last_state


def _wait_for_login_state(driver, login_url, timeout=20):
    """Wait for success, a 2FA form, or a server-side form validation error."""
    def state(_driver):
        try:
            current_url = _driver.current_url
            if not _is_login_url(current_url, login_url):
                return 'authenticated'
            if _find_first_element(_driver, CODE_INPUT_SELECTORS, visible=True):
                return '2fa'
            if _login_error_text(_driver):
                return 'rejected'
        except (NoSuchElementException, StaleElementReferenceException):
            return False
        return False

    try:
        return WebDriverWait(driver, timeout, poll_frequency=1).until(state)
    except TimeoutException:
        return 'timeout'


def do_login(driver, login, password, cookie_path, base_url):
    login_url = f'{base_url.rstrip("/")}/user/login'

    if is_cloudflare_page(driver):
        logging.warning('Обнаружена защита Cloudflare на странице входа.')

    try:
        state = _submit_login_form(driver, login, password, login_url)
        if state == 'rejected' and 'код уже отправлен' in _login_error_text(driver).lower():
            state = _restart_login_for_two_factor(driver, login, password, login_url)
        if state == 'authenticated':
            logging.info('Authorization successful.')
            save_cookies(driver, cookie_path)
            return True

        if state == '2fa':
            logging.info('2FA code is required. Waiting for code from email processor...')

            timeout = 180
            start_time = time.time()
            used_code_ids = set()
            resend_attempts = 0
            max_resend_attempts = 1
            relogin_attempts = 0
            max_relogin_attempts = 3
            next_resend_at = start_time + 55
            resend_requested = False
            resend_wait_logged = False
            expiration_threshold = timezone.now() - timedelta(
                minutes=settings.CODE_LIFETIME_MINUTES
            )
            next_session_keepalive_at = start_time + 15

            while time.time() - start_time < timeout:
                if time.time() >= next_session_keepalive_at:
                    try:
                        if hasattr(driver, 'keep_alive'):
                            driver.keep_alive()
                        else:
                            driver.execute_script('return true;')
                    except Exception as keepalive_error:
                        logging.warning(
                            'Could not keep the AssetHub browser session alive: %s',
                            keepalive_error,
                        )
                    next_session_keepalive_at = time.time() + 15
                if not _is_login_url(driver.current_url, login_url):
                    break

                if resend_requested and resend_attempts < max_resend_attempts:
                    if time.time() >= next_resend_at:
                        if _click_resend_code_if_available(driver):
                            resend_attempts += 1
                            resend_requested = False
                            resend_wait_logged = False
                            logging.info(
                                'Requested a fresh Kinopub 2FA code after rejection.'
                            )
                        else:
                            # Kinopub keeps the button disabled for a short
                            # cooldown. Retry the button independently of the
                            # next email arriving so a rejected code cannot
                            # leave the session waiting forever.
                            next_resend_at = time.time() + 5
                            if not resend_wait_logged:
                                logging.info(
                                    'Kinopub 2FA resend button is not ready yet; retrying.'
                                )
                                resend_wait_logged = True

                code_obj = (
                    Code.objects.filter(
                        # Kinopub accepts the latest code for a short period
                        # even when it was issued before this login attempt.
                        # Do not require a code newer than the form: the mail
                        # listener may not receive another message at all.
                        created_at__gte=expiration_threshold,
                    )
                    .order_by('-created_at')
                    .first()
                )
                if code_obj and code_obj.id not in used_code_ids:
                    code_id, code = code_obj.id, code_obj.code
                    logging.info('Found a 2FA code (record id=%s). Attempting to use it.', code_id)
                    try:
                        used_code_ids.add(code_id)
                        code_input = _find_first_element(driver, CODE_INPUT_SELECTORS, visible=True)
                        if code_input is None:
                            logging.warning(
                                '2FA form disappeared before code record %s could be submitted.',
                                code_id,
                            )
                            try:
                                relogin_attempts += 1
                                if relogin_attempts > max_relogin_attempts:
                                    break
                                state = _restart_login_for_two_factor(
                                    driver, login, password, login_url
                                )
                                if state == 'authenticated':
                                    save_cookies(driver, cookie_path)
                                    return True
                                if state == '2fa':
                                    start_time = time.time()
                                    next_resend_at = start_time + 55
                                    next_session_keepalive_at = start_time + 15
                                    resend_requested = False
                                    resend_wait_logged = False
                            except Exception as refresh_error:
                                logging.warning(
                                    'Could not restart login after the 2FA form disappeared: %s',
                                    refresh_error,
                                )
                            continue
                        submit_btn = _find_first_element(driver, SUBMIT_SELECTORS, visible=True)
                        if submit_btn is None:
                            logging.warning('2FA submit button is no longer available.')
                            continue
                        _submit_two_factor_code(driver, code_input, submit_btn, code)
                        state = _wait_for_login_state(driver, login_url, timeout=15)
                        logging.info(
                            'Kinopub 2FA submit result: state=%s. Diagnostics: %s',
                            state,
                            _login_diagnostics(driver),
                        )

                        if state == 'authenticated':
                            logging.info('2FA code record %s was accepted.', code_id)
                            break
                        else:
                            error_text = _login_error_text(driver)
                            logging.warning(
                                '2FA code record %s was not accepted%s. Waiting for a new one.',
                                code_id,
                                f' ({error_text})' if error_text else '',
                            )
                            if state in ('rejected', 'timeout'):
                                relogin_attempts += 1
                                if relogin_attempts > max_relogin_attempts:
                                    break
                                try:
                                    state = _restart_login_for_two_factor(
                                        driver, login, password, login_url
                                    )
                                    if state == 'authenticated':
                                        save_cookies(driver, cookie_path)
                                        return True
                                    if state != '2fa':
                                        logging.warning(
                                            'Kinopub did not show 2FA after relogin: state=%s',
                                            state,
                                        )
                                        break
                                    start_time = time.time()
                                    next_resend_at = start_time + 55
                                    next_session_keepalive_at = start_time + 15
                                    resend_requested = False
                                    resend_wait_logged = False
                                except Exception as relogin_error:
                                    logging.warning(
                                        'Could not restart Kinopub login after 2FA rejection: %s',
                                        relogin_error,
                                    )
                                    break
                            elif resend_attempts < max_resend_attempts:
                                resend_requested = True
                    except Exception as e:
                        logging.warning(
                            'Could not use 2FA code record %s. It might be stale. Error: %s',
                            code_id,
                            e,
                        )
                time.sleep(2)

        if _is_login_url(driver.current_url, login_url):
            raise TimeoutException(
                'Login did not leave the login page. ' + _login_diagnostics(driver)
            )

        logging.info('Authorization successful.')
        save_cookies(driver, cookie_path)
        return True

    except TimeoutException as exc:
        try:
            title = driver.title
        except Exception:
            title = ''
        if 'Один момент' in title or 'Just a moment' in title:
            logging.error('Не удалось пройти проверку Cloudflare.')
        else:
            logging.error(
                'Login timed out or was rejected: %s. Diagnostics: %s',
                exc,
                _login_diagnostics(driver),
            )
        return False
    except Exception as e:
        logging.error(
            'Unexpected login error: %s. Diagnostics: %s',
            e,
            _login_diagnostics(driver),
            exc_info=True,
        )
        return False


def _initialize_browser_session(headless=True, session_type=ParserSessionType.MAIN):
    logging.info('Initializing Asset Hub browser session (Type: %s)...', session_type)
    if session_type == ParserSessionType.AUX:
        target_url = settings.SITE_AUX_URL
        login = settings.KINOPUB_AUX_LOGIN
        password = settings.KINOPUB_AUX_PASSWORD
        randomize = True
    else:
        target_url = settings.SITE_URL
        login = settings.KINOPUB_LOGIN
        password = settings.KINOPUB_PASSWORD
        randomize = False

    if not settings.BROWSER_GATEWAY_URL or not settings.BROWSER_GATEWAY_TOKEN:
        raise RuntimeError(
            'BROWSER_GATEWAY_URL and BROWSER_GATEWAY_TOKEN are required; '
            'local Chromium is no longer supported'
        )

    driver = None
    try:
        driver = setup_driver(headless=headless, profile_key=session_type, randomize=randomize)
        navigate_with_empty_page_recovery(driver, target_url)
        try:
            WebDriverWait(driver, 5).until(
                lambda current_driver: _find_first_element(
                    current_driver,
                    ((By.CSS_SELECTOR, "a[href*='/user/logout']"),),
                    # The logout link is inside a collapsed user menu on the
                    # current KinoPub layout. Its presence in the DOM is the
                    # auth signal; requiring visibility creates a false
                    # session-expired result and sends us back to login.
                    visible=False,
                )
            )
            logging.info('Session is valid.')
            return driver
        except TimeoutException:
            logging.warning('Session is invalid or expired. Attempting to log in...')
            navigate_with_empty_page_recovery(driver, f'{target_url}user/login')
            if do_login(driver, login, password, None, target_url):
                return driver
            else:
                logging.error('Login process failed. Unable to establish a session.')
                close_driver(driver)
                return None
    except Exception as e:
        logging.error(
            'An unexpected error occurred during session initialization: %s', e, exc_info=True
        )
        close_driver(driver)
        return None


def initialize_driver_session(headless=True, session_type=ParserSessionType.MAIN):
    """Create the primary HTTP session, falling back to Asset Hub if needed."""
    logging.info('Initializing KinoPub session (Type: %s)...', session_type)
    is_aux = session_type == ParserSessionType.AUX or str(session_type) == 'aux'
    target_url = settings.SITE_AUX_URL if is_aux else settings.SITE_URL
    login = settings.KINOPUB_AUX_LOGIN if is_aux else settings.KINOPUB_LOGIN
    password = settings.KINOPUB_AUX_PASSWORD if is_aux else settings.KINOPUB_PASSWORD
    profile_key = 'aux' if is_aux else 'main'

    if settings.KINOPUB_FORCE_BROWSER_FALLBACK or not settings.KINOPUB_HTTP_ENABLED:
        return _initialize_browser_session(headless=headless, session_type=session_type)

    driver = None
    try:
        with _distributed_profile_lock(profile_key):
            driver = KinopubHttpDriver(
                base_url=target_url,
                login=login,
                password=password,
                profile_key=profile_key,
                timeout=settings.KINOPUB_HTTP_TIMEOUT_SECONDS,
            )
            driver.get(target_url)
            driver.ensure_authenticated()
            logging.info('KinoPub HTTP session is authenticated (%s).', profile_key)
            return driver
    except Exception as exc:
        logging.error('KinoPub HTTP session initialization failed: %s', exc, exc_info=True)
        if driver is not None:
            driver.quit()

        if not settings.KINOPUB_BROWSER_FALLBACK_ENABLED:
            return None

        # Starting a second browser login after an HTTP 2FA timeout creates a
        # new challenge and is the source of repeated Telegram OTP messages.
        # Let the normal task retry the same session instead; browser fallback
        # remains available for transport/Cloudflare failures.
        if _is_authentication_failure(exc):
            logging.error(
                'Not switching %s to browser fallback after an authentication failure; '
                'this would request another KinoPub 2FA code.',
                profile_key,
            )
            return None

        notify_browser_fallback_once(profile_key, exc)
        logging.warning('Switching %s session to Asset Hub browser fallback.', profile_key)
        return _initialize_browser_session(headless=headless, session_type=session_type)


def _extract_js_data(driver, var_name, regex_pattern):
    try:
        data = driver.execute_script(f'return window.{var_name};')
        if data:
            return data
    except Exception:
        pass

    scripts = driver.find_elements(By.TAG_NAME, 'script')
    for script in scripts:
        try:
            content = script.get_attribute('innerHTML')
            if not content:
                continue
            match = re.search(regex_pattern, content, re.DOTALL)
            if match:
                return json.loads(match.group(1))
        except (Exception, json.JSONDecodeError):
            continue
    return None


def _fetch_playlist_data(driver, url, session_type='main'):
    logging.info(f'Requesting playlist data from {url}...')
    max_retries = 3
    for attempt in range(max_retries):
        try:
            driver = open_url_safe(driver, url, session_type=session_type)
            time.sleep(3)

            data = _extract_js_data(
                driver, 'PLAYER_PLAYLIST', r'window\.PLAYER_PLAYLIST\s*=\s*(\[.*?\]);'
            )

            if data:
                return data

            if attempt < max_retries - 1:
                logging.warning(f'Playlist variable not found on {url}. Retrying...')
                time.sleep(5)
                continue
            logging.warning(f'Could not find PLAYER_PLAYLIST for {url}')
        except Exception as e:
            if attempt < max_retries - 1:
                logging.warning(f'Retry {attempt + 1} for playlist {url} due to: {e}')
                time.sleep(5)
                continue
            logging.error(
                f'Error getting playlist data from {url} after {max_retries} attempts: {e}'
            )
    return None


def get_movie_duration_and_save(driver, show, session_type='main'):
    if isinstance(show, int):
        show = Show.objects.get(id=show)

    if not show.kinopub_id:
        logging.warning(f'Show ID {show.id} has no kinopub_id. Skipping duration fetch.')
        return False

    base_url = settings.SITE_URL if session_type == 'main' else settings.SITE_AUX_URL
    movie_url = f'{base_url.rstrip("/")}/item/play/{show.kinopub_id}/s0e1'
    playlist_data = _fetch_playlist_data(driver, movie_url, session_type=session_type)

    if playlist_data:
        duration_sec = None
        for item in playlist_data:
            if item.get('duration'):
                duration_sec = item['duration']
                break

        if duration_sec:
            upsert_show_duration(
                show=show,
                season_number=None,
                episode_number=None,
                duration_seconds=duration_sec,
                is_estimated=False,
            )
            logging.info('Cached duration for movie id%d: %d seconds.', show.id, duration_sec)
            return True
        else:
            logging.warning('Playlist data found but duration is missing for %s', movie_url)
            return False
    else:
        logging.warning('Could not fetch playlist data for movie %s', movie_url)
        return False


def get_season_durations_and_save(driver, show, season, session_type='main'):
    if isinstance(show, int):
        show = Show.objects.get(id=show)

    if not show.kinopub_id:
        logging.warning(f'Show ID {show.id} has no kinopub_id. Skipping season duration fetch.')
        return False

    base_url = settings.SITE_URL if session_type == 'main' else settings.SITE_AUX_URL
    episode_url = f'{base_url.rstrip("/")}/item/play/{show.kinopub_id}/s{season}e1'
    playlist_data = _fetch_playlist_data(driver, episode_url, session_type=session_type)

    if not playlist_data:
        return False

    updated_count = 0
    for item in playlist_data:
        item_season = item.get('season')
        item_episode = item.get('episode')
        duration_sec = item.get('duration')

        if item_season == season and item_episode is not None and duration_sec is not None:
            upsert_show_duration(
                show=show,
                season_number=item_season,
                episode_number=item_episode,
                duration_seconds=duration_sec,
                is_estimated=False,
            )
            updated_count += 1

    if updated_count > 0:
        logging.info(
            'Cached/updated %d episode durations for show id%d, season %d.',
            updated_count,
            show.id,
            season,
        )
        return True
    else:
        logging.warning('No episodes found in playlist for show id%d season %d', show.id, season)
        return False


def parse_and_save_history(driver, mode, latest_db_date=None, session_type='main'):
    wait = WebDriverWait(driver, 20)
    try:
        wait.until(
            lambda current_driver: current_driver.find_elements(
                By.CSS_SELECTOR, '.item-list, [data-kp-history-group]'
            )
        )
    except TimeoutException:
        selectors = (
            '.item-list',
            '[data-kp-history-group]',
            '.kp-episode',
            '.kp-item-row',
            'form#login-form',
        )
        selector_counts = {}
        for selector in selectors:
            try:
                selector_counts[selector] = len(
                    driver.find_elements(By.CSS_SELECTOR, selector)
                )
            except Exception:
                selector_counts[selector] = 'unavailable'
        response = getattr(driver, '_last_response', None)
        logging.error(
            'KinoPub history page did not expose recognized containers. '
            'Diagnostics: mode=%s, url=%r, title=%r, status=%s, body_len=%s, selectors=%s',
            mode,
            getattr(driver, 'current_url', None),
            getattr(driver, 'title', ''),
            getattr(response, 'status_code', None),
            len(getattr(driver, 'page_source', '') or ''),
            selector_counts,
        )
        raise

    stop_parsing = False
    latest_date_in_db = None
    if latest_db_date:
        latest_date_in_db = datetime.strptime(latest_db_date, DATE_FORMAT).date()

    views_on_page = []
    item_blocks = driver.find_elements(By.CSS_SELECTOR, '.item-list .col-md-3')
    blocks_with_dates = [(block, None) for block in item_blocks]
    if not blocks_with_dates:
        for section in driver.find_elements(
            By.CSS_SELECTOR, '[data-kp-history-group]'
        ):
            try:
                date_text = section.find_element(
                    By.CSS_SELECTOR, '.kp-section-title'
                ).text.strip()
            except NoSuchElementException:
                logging.warning('History group is missing its date heading.')
                continue
            blocks_with_dates.extend(
                (block, date_text)
                for block in section.find_elements(
                    By.CSS_SELECTOR, '.kp-episode, .kp-item-row'
                )
            )

    for block, history_date_text in reversed(blocks_with_dates):
        try:
            if history_date_text:
                match = re.match(
                    r'(\d{1,2})\s+([А-Яа-яЁёA-Za-z]+)\s+(\d{4})',
                    history_date_text,
                )
                if not match or not _month_number(match.group(2)):
                    logging.warning('Could not parse KinoPub history date: %s', history_date_text)
                    continue
                day, month, year = match.groups()
            else:
                date_header = block.find_element(By.XPATH, 'preceding-sibling::h4[1]')
                year = date_header.find_element(By.TAG_NAME, 'small').text.strip()
                match = re.match(r'(\d{1,2})\s+([А-Яа-яA-Za-z]+)', date_header.text)
                day, month = match.groups()
            month_number = _month_number(month)
            if not month_number:
                logging.warning('Unknown KinoPub history month: %s', month)
                continue
            formatted_date = f'{year}-{month_number}-{day.zfill(2)}'
            current_date_from_site = datetime.strptime(formatted_date, DATE_FORMAT).date()

            if latest_date_in_db and current_date_from_site < latest_date_in_db:
                if not stop_parsing:
                    logging.info(
                        (
                            'Found a date (%s) older than the latest in DB (%s).'
                            ' Will stop after this page.'
                        ),
                        current_date_from_site,
                        latest_date_in_db,
                    )
                stop_parsing = True

            is_new_episode_card = bool(
                block.find_elements(By.CSS_SELECTOR, '.kp-episode-meta')
            )
            is_new_movie_card = bool(
                block.find_elements(By.CSS_SELECTOR, '.kp-item-row')
                or block.find_elements(By.CSS_SELECTOR, '.kp-item-row-name')
            )
            if is_new_episode_card:
                link_element = block.find_element(
                    By.CSS_SELECTOR, '.kp-episode-meta[href*="/item/view/"]'
                )
                title_elements = block.find_elements(
                    By.CSS_SELECTOR, '.kp-episode-title'
                )
                title = title_elements[0].text.strip() if title_elements else link_element.text.strip()
                original_elements = block.find_elements(
                    By.CSS_SELECTOR, '.kp-episode-sub'
                )
                original_title = (
                    original_elements[0].text.strip() if original_elements else title
                )
            elif is_new_movie_card:
                link_element = block.find_element(
                    By.CSS_SELECTOR, '.kp-item-row-name a[href*="/item/view/"]'
                )
                title = link_element.text.strip()
                original_title = title
            else:
                link_element = block.find_element(By.CSS_SELECTOR, '.item-title a')
                title = link_element.text.strip()
                try:
                    original_title = block.find_element(
                        By.CSS_SELECTOR, '.item-author a'
                    ).text.strip()
                except NoSuchElementException:
                    original_title = title

            href = link_element.get_attribute('href')
            kinopub_id = int(re.search(r'/item/view/(\d+)', href).group(1))
            if not original_title:
                original_title = title

            season, episode = 0, 0
            item_type = (
                SHOW_TYPE_MAPPING[ShowType.MOVIE]
                if mode == 'movies'
                else SHOW_TYPE_MAPPING[ShowType.SERIES]
            )

            if mode == 'episodes':
                try:
                    season_selector = (
                        '.kp-episode-thumb'
                        if is_new_episode_card
                        else '.topleft-2x .label-success'
                    )
                    season_episode_text = block.find_element(
                        By.CSS_SELECTOR, season_selector
                    ).text.strip()
                    season_episode_match = re.search(
                        r'(?:Сезон\s*)?(\d+)\s*[.e]\s*(?:Эпизод\s*)?(\d+)',
                        season_episode_text,
                    )
                    if season_episode_match:
                        season = int(season_episode_match.group(1))
                        episode = int(season_episode_match.group(2))
                        if season == 0:
                            continue
                except NoSuchElementException:
                    item_type = SHOW_TYPE_MAPPING[ShowType.MOVIE]

            views_on_page.append(
                {
                    'kinopub_id': kinopub_id,
                    'title': title,
                    'original_title': original_title,
                    'view_date': current_date_from_site,
                    'season': season,
                    'episode': episode,
                    'type': item_type,
                }
            )
        except Exception as e:
            logging.error('Error parsing a view block: %s', e)

    kinopub_ids_on_page = list({item['kinopub_id'] for item in views_on_page})
    existing_shows = {
        s.kinopub_id: s for s in Show.objects.filter(kinopub_id__in=kinopub_ids_on_page)
    }
    existing_shows.update(
        {
            poster.external_id: poster.show
            for poster in ShowPoster.objects.filter(
                source=ShowPoster.SOURCE_KINOPUB,
                external_id__in=kinopub_ids_on_page,
            ).select_related('show')
            if poster.external_id not in existing_shows
        }
    )

    shows_to_create = []
    for item in views_on_page:
        kinopub_id = item['kinopub_id']
        if kinopub_id not in existing_shows:
            shows_to_create.append(
                Show(
                    kinopub_id=kinopub_id,
                    title=item['title'],
                    original_title=item['original_title'],
                    type=item['type'],
                )
            )
            existing_shows[kinopub_id] = None

    if shows_to_create:
        Show.objects.bulk_create(shows_to_create, ignore_conflicts=True)

    db_shows = {
        s.kinopub_id: s.id for s in Show.objects.filter(kinopub_id__in=kinopub_ids_on_page)
    }
    db_shows.update(
        {
            poster.external_id: poster.show_id
            for poster in ShowPoster.objects.filter(
                source=ShowPoster.SOURCE_KINOPUB,
                external_id__in=kinopub_ids_on_page,
            )
        }
    )

    for item in views_on_page:
        item['show_id'] = db_shows[item['kinopub_id']]

    unique_show_ids = list({item['show_id'] for item in views_on_page})
    detail_ids = _get_stale_history_detail_ids(unique_show_ids)
    enqueue_show_update(detail_ids, details=True, durations=False, ratings=False)

    q_objects = Q()
    for item in views_on_page:
        q_objects |= Q(
            show_id=item['show_id'],
            view_date=item['view_date'],
            season_number=item['season'],
            episode_number=item['episode'],
        )

    existing_set = set()
    if q_objects:
        existing_set = set(
            ViewHistory.objects.filter(q_objects).values_list(
                'show_id', 'view_date', 'season_number', 'episode_number'
            )
        )

    new_views_to_create = []
    for item in views_on_page:
        key = (item['show_id'], item['view_date'], item['season'], item['episode'])
        if key not in existing_set:
            new_views_to_create.append(
                ViewHistory(
                    show_id=item['show_id'],
                    view_date=item['view_date'],
                    season_number=item['season'],
                    episode_number=item['episode'],
                    source=ViewHistory.SOURCE_KINOPUB,
                )
            )
            existing_set.add(key)

    created_views = []
    if new_views_to_create:
        created_views = ViewHistory.objects.bulk_create(new_views_to_create)

    views_added = len(created_views)

    for view in created_views:
        view_history_created.send(sender=ViewHistory, instance=view)

    three_months_ago = timezone.now() - timedelta(days=90)
    existing_durations_qs = ShowDuration.objects.filter(
        show_id__in=[item['show_id'] for item in views_on_page]
    )
    duration_map = {
        (d.show.id, d.season_number, d.episode_number): d.updated_at for d in existing_durations_qs
    }

    seasons_to_fetch = defaultdict(list)
    unique_movie_ids_to_fetch = set()
    for item in views_on_page:
        show_id, season, episode = item['show_id'], item['season'], item['episode']
        is_movie = item['type'] == SHOW_TYPE_MAPPING[ShowType.MOVIE]

        key = (show_id, None, None) if is_movie else (show_id, season, episode)
        updated_at = duration_map.get(key)

        if not updated_at or updated_at < three_months_ago:
            if updated_at:
                logging.info(
                    f'Duration for show id={show_id} ({format_se(season, episode)}) is stale.'
                    f' Re-fetching.'
                )
            if is_movie:
                unique_movie_ids_to_fetch.add(show_id)
            else:
                seasons_to_fetch[(show_id, season)].append(item)

    if unique_movie_ids_to_fetch:
        logging.info(
            'Need to fetch duration data for %d movie(s).',
            len(unique_movie_ids_to_fetch),
        )
        for show_id in unique_movie_ids_to_fetch:
            get_movie_duration_and_save(driver, show_id, session_type=session_type)

    if seasons_to_fetch:
        logging.info('Need to fetch duration data for %d season(s).', len(seasons_to_fetch))
        for (show_id, season), _ in seasons_to_fetch.items():
            get_season_durations_and_save(driver, show_id, season, session_type=session_type)

    return views_added, stop_parsing


def get_latest_view_date_orm(mode: str):
    if mode == 'episodes':
        qs = ViewHistory.objects.filter(season_number__gt=0)
    elif mode == 'movies':
        qs = ViewHistory.objects.filter(season_number=0)
    else:
        logging.error("Unknown mode '%s' for getting latest view date.", mode)
        return None

    result = qs.aggregate(max_date=Max('view_date'))
    if result and result['max_date']:
        max_date_str = result['max_date'].strftime(DATE_FORMAT)
        logging.info("Latest view date for '%s' in DB: %s", mode, max_date_str)
        return max_date_str
    else:
        logging.info("No view history found for mode '%s'. A full scan will be performed.", mode)
        return None


def open_url_safe(driver, url, headless=True, session_type=ParserSessionType.MAIN):
    def switch_http_to_browser(current_driver, cause):
        profile_key = 'aux' if session_type == ParserSessionType.AUX else 'main'
        logging.warning('HTTP transport cannot continue for %s: %s', url, cause)
        notify_browser_fallback_once(profile_key, cause)
        close_driver(current_driver)
        browser_driver = _initialize_browser_session(
            headless=headless,
            session_type=session_type,
        )
        if browser_driver is None:
            raise KinopubHttpError(
                f'HTTP transport failed and Asset Hub fallback could not initialize: {cause}'
            ) from cause
        try:
            navigate_with_empty_page_recovery(browser_driver, url)
        except Exception:
            close_driver(browser_driver)
            raise
        return browser_driver

    try:
        navigate_with_empty_page_recovery(driver, url)
    except KinopubHttpError as exc:
        if not isinstance(driver, KinopubHttpDriver) or not settings.KINOPUB_BROWSER_FALLBACK_ENABLED:
            raise
        driver = switch_http_to_browser(driver, exc)
    try:
        if is_cloudflare_page(driver):
            if isinstance(driver, KinopubHttpDriver):
                if not settings.KINOPUB_BROWSER_FALLBACK_ENABLED:
                    raise KinopubHttpError(f'Cloudflare challenge returned for {url}')
                return switch_http_to_browser(
                    driver,
                    f'Cloudflare challenge returned for {url}',
                )

            logging.warning(f'Обнаружена защита Cloudflare на {url}. Перезапуск сессии...')
            driver.restart()
            time.sleep(10)

            navigate_with_empty_page_recovery(driver, url)
            if is_cloudflare_page(driver):
                close_driver(driver)
                raise Exception('Защита Cloudflare срабатывает повторно после перезапуска.')
            return driver

        if '/user/login' in driver.current_url and '/user/login' not in url:
            logging.warning('Сессия истекла (редирект на логин). Попытка повторной авторизации...')

            login = (
                settings.KINOPUB_LOGIN
                if session_type == ParserSessionType.MAIN
                else settings.KINOPUB_AUX_LOGIN
            )
            password = (
                settings.KINOPUB_PASSWORD
                if session_type == ParserSessionType.MAIN
                else settings.KINOPUB_AUX_PASSWORD
            )
            base_url = (
                settings.SITE_URL
                if session_type == ParserSessionType.MAIN
                else settings.SITE_AUX_URL
            )

            if isinstance(driver, KinopubHttpDriver):
                try:
                    driver.ensure_authenticated()
                    logging.info('Авторизация HTTP-сессии восстановлена. Переход к целевому URL.')
                    navigate_with_empty_page_recovery(driver, url)
                except Exception as exc:
                    if (
                        not settings.KINOPUB_BROWSER_FALLBACK_ENABLED
                        or _is_authentication_failure(exc)
                    ):
                        raise
                    return switch_http_to_browser(driver, exc)
            elif do_login(driver, login, password, None, base_url):
                logging.info('Авторизация восстановлена. Переход к целевому URL.')
                navigate_with_empty_page_recovery(driver, url)
            else:
                raise Exception('Не удалось восстановить сессию через do_login.')

    except Exception as e:
        logging.error(f'Ошибка при проверке состояния страницы: {e}')
        raise
    return driver


def _run_parser_for_mode(driver, mode, headless=True, session_type='main'):
    is_aux = session_type == ParserSessionType.AUX or str(session_type) == 'aux'
    base_url = settings.SITE_AUX_URL if is_aux else settings.SITE_URL
    login = settings.KINOPUB_AUX_LOGIN if is_aux else settings.KINOPUB_LOGIN
    if mode == 'episodes':
        history_url = f'{base_url.rstrip("/")}/history/index/{login}/episodes'
        logging.info('Parsing mode: TV Show EPISODES')
    elif mode == 'movies':
        history_url = f'{base_url.rstrip("/")}/history/index/{login}'
        logging.info('Parsing mode: MOVIES')
    else:
        logging.error("Invalid parsing mode '%s'. Aborting.", mode)
        return 0, driver

    logging.info('Navigating to history page: %s', history_url)
    driver = open_url_safe(driver, history_url, headless, session_type)

    try:
        body_text = driver.find_element(By.TAG_NAME, 'body').text
        if 'Для доступа к этой странице нужен PRO-аккаунт' in body_text:
            logging.error(
                'Failed to access history page: PRO account is required. Aborting scan for "%s".',
                mode,
            )
            return 0, driver
    except Exception:
        pass

    total_pages = get_total_pages(driver)
    logging.info("Found %d pages to parse for mode '%s'.", total_pages, mode)

    latest_db_date = get_latest_view_date_orm(mode)
    total_views_added = 0

    for page in range(1, total_pages + 1):
        try:
            page_url = f'{history_url}?page={page}&per-page=50'
            if driver.current_url != page_url:
                driver = open_url_safe(driver, page_url, headless, session_type)
                time.sleep(1)

            logging.info('Parsing page %d/%d...', page, total_pages)
            added_count, stop_parsing = parse_and_save_history(driver, mode, latest_db_date)

            if added_count > 0:
                logging.info('Added %d new view records from page %d.', added_count, page)
                total_views_added += added_count

            if stop_parsing:
                logging.info(
                    "Stopping the process for mode '%s' as existing database entries were reached.",
                    mode,
                )
                break

            if page < total_pages:
                time.sleep(2)
        except Exception as e:
            logging.error(
                "A critical error occurred while parsing page %d for mode '%s': %s",
                page,
                mode,
                e,
            )
            continue

    logging.info("--- Finished parsing for '%s'. Added %d records. ---", mode, total_views_added)
    return total_views_added, driver


def get_total_pages(driver):
    try:
        pagination = driver.find_element(By.CSS_SELECTOR, 'ul.pagination')
        last_page_link = pagination.find_element(By.CSS_SELECTOR, 'li.last a')
        href = last_page_link.get_attribute('href')
        match = re.search(r'page=(\d+)', href)
        return int(match.group(1)) if match else 1
    except NoSuchElementException:
        return 1


def run_parser_session(headless=True, driver_instance=None, session_type=ParserSessionType.MAIN):
    logging.info('--- Starting Kinopub History Parser Session ---')
    driver = driver_instance
    try:
        if driver is None:
            driver = initialize_driver_session(
                headless=headless,
                session_type=session_type,
            )

        if driver is None:
            message = 'Failed to initialize or use provided driver. Aborting parser run.'
            logging.error(message)
            raise RuntimeError(message)

        episodes_added, driver = _run_parser_for_mode(
            driver, 'episodes', headless=headless, session_type=session_type
        )
        movies_added, driver = _run_parser_for_mode(
            driver, 'movies', headless=headless, session_type=session_type
        )

        total_views_added = episodes_added + movies_added
        if total_views_added > 0:
            logging.info(
                (
                    '--- Parser session finished. '
                    'Total new records added: %d. A database backup will be scheduled. ---'
                ),
                total_views_added,
            )
            BackupManager().schedule_backup()
        else:
            logging.info('--- Parser session finished. No new records added. ---')

    except Exception as e:
        logging.error('An unexpected error occurred in the parser session: %s', e)
        raise
    finally:
        close_driver(driver)


def process_show_durations(driver, show, session_type='main'):
    if not show.kinopub_id:
        logging.warning(f'Show ID {show.id} has no kinopub_id. Skipping duration fetch.')
        return False

    if show.type not in SERIES_TYPES:
        return get_movie_duration_and_save(driver, show.id, session_type=session_type)
    else:
        updated_any = False
        try:
            base_url = settings.SITE_URL if session_type == 'main' else settings.SITE_AUX_URL
            player_url = f'{base_url.rstrip("/")}/item/play/{show.kinopub_id}/s1e1'
            logging.info(f'Navigating to player to fetch seasons list: {player_url}')

            driver = open_url_safe(driver, player_url, session_type=session_type)
            time.sleep(3)

            seasons_data = _extract_js_data(
                driver, 'PLAYER_SEASONS', r'window\.PLAYER_SEASONS\s*=\s*(\[.*?\]);'
            )

            seasons = set()
            if seasons_data:
                for item in seasons_data:
                    if 'season' in item:
                        seasons.add(int(item['season']))
            else:
                logging.warning(
                    f'Could not extract seasons for show {show.id}. Defaulting to season 1.'
                )
                seasons.add(1)

            logging.info(f'Found seasons {sorted(list(seasons))} for show {show.id}')

            for season in sorted(list(seasons)):
                updated_any = (
                    get_season_durations_and_save(
                        driver, show.id, season, session_type=session_type
                    )
                    or updated_any
                )

        except Exception as e:
            logging.error(f'Error processing seasons for show {show.id}: {e}')
            return False

        return updated_any


def parse_new_episodes_list(driver):
    """
    Parses the /media/new-serial-episodes episode list.

    KinoPub previously rendered this list as a table. The current page uses
    ``.kp-episode`` cards, so support both layouts while the site rollout is
    in progress.
    Returns a list of dictionaries with basic episode info.
    """
    episodes = []

    def append_episode(href, title, original_title):
        if not href:
            return
        match = re.search(r'/item/view/(\d+)/s(\d+)e(\d+)', href, re.IGNORECASE)
        if not match:
            return
        show_id, season_num, episode_num = map(int, match.groups())
        title = (title or '').strip() or f'Show {show_id}'
        original_title = (original_title or '').strip() or title
        episodes.append(
            {
                'show_id': show_id,
                'title': title,
                'original_title': original_title,
                'season': season_num,
                'episode': episode_num,
                'href': href,
            }
        )

    try:
        rows = driver.find_elements(By.CSS_SELECTOR, 'table.table tbody tr')
        logging.debug(f'Found {len(rows)} rows on new episodes page.')

        for row in rows:
            try:
                # Extract URL from onclick attribute or first link
                onclick_attribute = row.get_attribute('onclick')
                href = None

                if onclick_attribute and 'document.location' in onclick_attribute:
                    # Extract URL from: document.location = '/path/...'
                    match = re.search(r"['\"]([^'\"]+)['\"]", onclick_attribute)
                    if match:
                        href = match.group(1)

                if not href:
                    # Fallback to link inside row
                    try:
                        link_element = row.find_element(By.TAG_NAME, 'a')
                        href = link_element.get_attribute('href')
                    except NoSuchElementException:
                        continue

                # Parse Titles
                try:
                    title_cell = row.find_element(By.CSS_SELECTOR, 'td:nth-child(2)')
                    title_element = title_cell.find_element(By.TAG_NAME, 'b')
                    title = title_element.text.strip()

                    full_text = title_cell.text
                    original_title = full_text.replace(title, '').strip()
                    if not original_title:
                        original_title = title
                except NoSuchElementException:
                    title = ''
                    original_title = title

                append_episode(href, title, original_title)

            except Exception as e:
                logging.error(f'Error parsing row in new episodes list: {e}')
                continue

        if not episodes:
            cards = driver.find_elements(By.CSS_SELECTOR, '.kp-episode')
            logging.debug('Found %d episode cards on new episodes page.', len(cards))
            for card in cards:
                try:
                    try:
                        link = card.find_element(
                            By.CSS_SELECTOR,
                            '.kp-episode-meta[href*="/item/view/"]',
                        )
                    except NoSuchElementException:
                        link = card.find_element(
                            By.CSS_SELECTOR,
                            'a[href*="/item/view/"]',
                        )
                    href = link.get_attribute('href')
                    title_elements = card.find_elements(
                        By.CSS_SELECTOR, '.kp-episode-title'
                    )
                    original_elements = card.find_elements(
                        By.CSS_SELECTOR, '.kp-episode-sub'
                    )
                    title = (
                        title_elements[0].text.strip()
                        if title_elements
                        else link.text.strip()
                    )
                    # The card's metadata link appends the episode label and
                    # publication date after the show title.
                    if not title_elements:
                        title = re.split(
                            r'\s+(?:Эпизод|Episode)\s+\d+\b',
                            title,
                            maxsplit=1,
                            flags=re.IGNORECASE,
                        )[0].strip()
                    original_title = (
                        original_elements[0].text.strip()
                        if original_elements
                        else title
                    )
                    append_episode(href, title, original_title)
                except NoSuchElementException:
                    continue

    except NoSuchElementException:
        logging.warning('Episode list not found on new episodes page.')

    return episodes
