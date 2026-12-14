import json
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from selenium.webdriver.common.by import By

from app import history_parser, kinopub_http
from app.kinopub_http import KinopubHttpDriver, KinopubHttpError


class KinopubHttpDriverTests(SimpleTestCase):
    def _driver_for_html(self, html):
        driver = object.__new__(KinopubHttpDriver)
        driver._soup = BeautifulSoup(html, 'html.parser')
        driver._last_url = 'https://kino.watch/'
        driver.profile_key = 'main'
        driver._used_code_ids = set()
        driver._authenticated = False
        driver._auth_successful_at = None
        driver._has_session_cookies = False
        driver._last_response = None
        return driver

    def test_authenticated_http_alias_navigation_uses_https(self):
        driver = self._driver_for_html('<html><body>history</body></html>')
        driver.base_url = 'http://kinopub.test/'
        driver._authenticated = True
        driver._last_url = 'http://kinopub.test/history'
        driver._last_response = object()
        requests = []
        driver._request = lambda url, **kwargs: requests.append((url, kwargs))

        driver.get('/history?page=2')

        self.assertEqual(requests[0][0], 'https://kinopub.test/history?page=2')
        self.assertEqual(requests[0][1]['referer'], 'https://kinopub.test/history')

    def test_redirect_to_login_clears_authenticated_flag(self):
        driver = self._driver_for_html('<html><body>login</body></html>')
        driver.base_url = 'https://kinopub.test/'
        driver._authenticated = True
        driver._request = lambda _url, **_kwargs: setattr(
            driver, '_last_url', 'https://kinopub.test/user/login'
        )

        driver.get('/history')

        self.assertFalse(driver._authenticated)

    @patch('app.kinopub_http.cache.get', return_value='authenticated')
    def test_recent_auth_success_suppresses_another_login_challenge(self, _cache_get):
        driver = self._driver_for_html(
            '<form id="login-form"><input name="login-form[formcode]"></form>'
        )
        driver.base_url = 'https://kinopub.test/'
        driver.login = 'login'
        driver.password = 'password'
        driver._last_url = 'https://kinopub.test/user/login'
        requests = []
        driver._request = lambda *args, **kwargs: requests.append((args, kwargs))

        with self.assertRaisesRegex(KinopubHttpError, 'suppressing another 2FA challenge'):
            driver.ensure_authenticated()

        self.assertEqual(requests, [])
        _cache_get.assert_called_once_with('kinopub:http-auth-success:main')

    def test_history_markup_supports_existing_selenium_selectors(self):
        driver = self._driver_for_html(
            '<div class="item-list"><h4>2 сентября <small>2026</small></h4>'
            '<div class="col-md-3"><div class="item-title"><a href="/item/view/7/X">X</a></div>'
            '<div class="item-author"><a>Original X</a></div>'
            '<span class="label-success">Сезон 1. Эпизод 2</span></div></div>'
        )

        blocks = driver.find_elements(By.CSS_SELECTOR, '.item-list .col-md-3')
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0].find_element(By.XPATH, 'preceding-sibling::h4[1]').text, '2 сентября 2026')
        self.assertEqual(blocks[0].find_element(By.CSS_SELECTOR, '.item-title a').get_attribute('href'), '/item/view/7/X')
        self.assertEqual(blocks[0].find_element(By.CSS_SELECTOR, '.label-success').text, 'Сезон 1. Эпизод 2')

    def test_catalog_script_is_parsed_without_javascript(self):
        driver = self._driver_for_html(
            '<div id="items"><div class="col-md-3">'
            '<div class="item-poster"><a href="/item/view/12/X"></a></div>'
            '<div class="item-title"><a>Title</a></div>'
            '<div class="item-author"><a>Original</a></div></div></div>'
        )
        result = driver.execute_script(
            'const blocks = document.querySelectorAll("#items > div[class*=\'col-\']");'
            'const linkElement = block.querySelector(\'.item-poster a\');'
        )
        self.assertEqual(result[0]['href'], '/item/view/12/X')
        self.assertEqual(result[0]['title'], 'Title')

    def test_catalog_script_parses_new_kinopub_poster_cards(self):
        driver = self._driver_for_html(
            '<div id="items" class="kp-grid">'
            '<a class="kp-poster" href="/item/view/127777/Get-Jiro">'
            '<span class="kp-rating-pill">8.7</span>'
            '<span class="kp-rating-pill">IMDb 6.9</span>'
            '<span class="kp-poster-title" title="Схватить Дзиро!">Схватить Дзиро!</span>'
            '<span class="kp-poster-sub" title="Get Jiro!">Get Jiro!</span>'
            '</a></div>'
        )

        result = driver.execute_script(
            'const blocks = document.querySelectorAll('
            '"#items > div[class*=\'col-\'], #items > a.kp-poster");'
            'const isKpPoster = block.matches(\'.kp-poster\');'
            'const oldSelector = \'.item-poster a\';'
            'const results = blocks;'
        )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['href'], '/item/view/127777/Get-Jiro')
        self.assertEqual(result[0]['title'], 'Схватить Дзиро!')
        self.assertEqual(result[0]['original_title'], 'Get Jiro!')
        self.assertEqual(result[0]['kinopoisk_rating'], '8.7')
        self.assertEqual(result[0]['imdb_rating'], '6.9')

    def test_new_episodes_page_parses_kp_episode_cards(self):
        driver = self._driver_for_html(
            '<div class="kp-episode">'
            '<a class="kp-episode-thumb" href="/item/view/128476/s1e4">Сезон 1. Эпизод 4</a>'
            '<a class="kp-episode-meta" href="/item/view/128476/s1e4">'
            '<span class="kp-episode-title">Путешествие на поезде!</span>'
            '<span class="kp-episode-sub">Tetsuryou! Meet with Tetsudou Musume</span>'
            '<span>Эпизод 4 02 ноября 2026, 08:51</span></a>'
            '</div>'
        )

        result = history_parser.parse_new_episodes_list(driver)

        self.assertEqual(
            result,
            [
                {
                    'show_id': 128476,
                    'title': 'Путешествие на поезде!',
                    'original_title': 'Tetsuryou! Meet with Tetsudou Musume',
                    'season': 1,
                    'episode': 4,
                    'href': '/item/view/128476/s1e4',
                }
            ],
        )

    def test_history_date_parser_accepts_kp_russian_genitive_months(self):
        self.assertEqual(history_parser._month_number('октября'), '10')

    def test_window_json_is_read_from_server_rendered_script(self):
        driver = self._driver_for_html(
            '<script>window.PLAYER_PLAYLIST = [{"season": 1, "episode": 2, "duration": 123}];</script>'
        )
        self.assertEqual(
            driver.execute_script('return window.PLAYER_PLAYLIST;'),
            [{'season': 1, 'episode': 2, 'duration': 123}],
        )

    @override_settings(KINOPUB_HTTP_SESSION_DIR='/tmp/kinopub-http-test')
    def test_cookies_are_persisted_as_json(self):
        with TemporaryDirectory() as directory, patch(
            'app.kinopub_http.settings.KINOPUB_HTTP_SESSION_DIR', directory
        ):
            first = KinopubHttpDriver('https://kino.watch/', 'login', 'password', 'main')
            first.http.cookies.set('PHPSESSID', 'session-value', domain='kino.watch', path='/')
            first.persist_cookies()

            second = KinopubHttpDriver('https://kino.watch/', 'login', 'password', 'main')
            self.assertEqual(second.http.cookies.get('PHPSESSID'), 'session-value')
            payload = json.loads(second.session_file.read_text(encoding='utf-8'))
            self.assertEqual(payload['base_url'], 'https://kino.watch/')
            self.assertEqual(payload['cookies'][0]['name'], 'PHPSESSID')

    @patch('app.kinopub_http.curl_requests.Session')
    def test_session_uses_chrome_impersonation(self, session_class):
        KinopubHttpDriver('https://kino.watch/', 'login', 'password', 'main')
        session_class.assert_called_once_with(
            impersonate='chrome',
            default_headers=True,
        )

    def test_missing_element_keeps_selenium_exception_contract(self):
        driver = self._driver_for_html('<html></html>')
        with self.assertRaises(NoSuchElementException):
            driver.find_element(By.ID, 'missing')

    @patch('app.kinopub_http.time.sleep')
    def test_empty_get_reloads_before_caller_handles_login_redirect(self, _sleep):
        driver = self._driver_for_html('')
        driver.profile_key = 'empty-get-test'
        driver._last_response = None
        requests = []

        def request(url, method='GET', data=None, referer=None):
            requests.append(url)
            if len(requests) == 1:
                raise KinopubHttpError('KinoPub returned an empty document for https://kino.watch/history')
            driver._last_url = 'https://kino.watch/user/login'
            driver._soup = BeautifulSoup(
                '<form id="login-form"><input name="login-form[login]"></form>',
                'html.parser',
            )

        driver._request = request
        driver.get('https://kino.watch/history')

        self.assertEqual(requests, ['https://kino.watch/history', 'https://kino.watch/history'])
        self.assertIn('login-form', driver.page_source)

    @patch('app.history_parser.time.sleep')
    def test_empty_browser_document_is_allowed_to_finish_loading(self, _sleep):
        class Driver:
            pages = iter(['<html><body></body></html>', '<html><body>login</body></html>'])

            @property
            def page_source(self):
                return next(self.pages)

        self.assertTrue(history_parser._wait_for_browser_document(Driver(), timeout=1))

    def test_2fa_submission_url_is_upgraded_to_https(self):
        self.assertEqual(
            kinopub_http._secure_url('http://8i1n.pkr.ovh/user/login'),
            'https://8i1n.pkr.ovh/user/login',
        )
        self.assertEqual(
            kinopub_http._secure_url('https://8i1n.pkr.ovh/user/login'),
            'https://8i1n.pkr.ovh/user/login',
        )

    @override_settings(
        KINOPUB_BROWSER_FALLBACK_ENABLED=True,
        KINOPUB_HTTP_ENABLED=True,
    )
    @patch('app.history_parser._initialize_browser_session')
    @patch('app.history_parser.KinopubHttpDriver')
    def test_http_2fa_timeout_does_not_start_second_browser_login(
        self, driver_class, initialize_browser
    ):
        driver = driver_class.return_value
        driver.ensure_authenticated.side_effect = TimeoutException(
            'Timed out waiting for KinoPub HTTP 2FA code'
        )

        result = history_parser.initialize_driver_session(session_type='main')

        self.assertIsNone(result)
        initialize_browser.assert_not_called()
        driver.quit.assert_called_once()

    @override_settings(KINOPUB_HTTP_LOGIN_TIMEOUT_SECONDS=3, CODE_LIFETIME_MINUTES=15)
    @patch('app.kinopub_http.time.sleep')
    @patch('app.kinopub_http.cache.get', return_value=None)
    @patch('app.kinopub_http.cache.set')
    @patch('app.kinopub_http.cache.add', return_value=True)
    def test_http_login_uses_post_redirect_url_for_password_and_code(
        self, _claim_code, _cache_set, _cache_get, _sleep
    ):
        driver = self._driver_for_html(
            '<form id="login-form" method="post" action="/user/login">'
            '<input name="login-form[login]">'
            '<input name="login-form[password]">'
            '<input name="login-form[formcode]">'
            '<button type="submit">Войти</button></form>'
        )
        driver.base_url = 'http://kinopub.test/'
        driver.login = 'login'
        driver.password = 'password'
        driver._last_url = 'https://kinopub.test/user/login'
        driver._has_logout_marker = lambda: driver._authenticated
        driver._authenticated = False
        driver._code_submitted = False
        driver._save_cookies = lambda: None
        requests = []

        code = type('CodeStub', (), {
            'id': 7,
            'code': '123456',
            'created_at': timezone.now() - timedelta(seconds=10),
            'received_at': timezone.now() - timedelta(seconds=10),
        })()

        def request(url, method='GET', data=None, referer=None):
            requests.append((url, method, referer, dict(data or {})))
            if method == 'GET':
                driver._last_url = 'https://kinopub.test/user/login'
                if driver._code_submitted:
                    driver._authenticated = True
                    driver._soup = BeautifulSoup('<a href="/user/logout">Выйти</a>', 'html.parser')
                else:
                    driver._soup = BeautifulSoup(
                        '<form id="login-form" method="post" action="/user/login">'
                        '<input name="login-form[login]">'
                        '<input name="login-form[password]">'
                        '<input name="login-form[formcode]">'
                        '<button type="submit">Войти</button></form>',
                        'html.parser',
                    )
            elif data and data.get('login-form[formcode]') == '123456':
                driver._code_submitted = True
                driver._soup = BeautifulSoup('', 'html.parser')
            return type('ResponseStub', (), {'status_code': 200})()

        driver._request = request
        with patch('app.models.Code.objects.filter') as filter_codes:
            filter_codes.return_value.exclude.return_value.order_by.return_value.first.side_effect = [
                code,
                None,
            ]
            self.assertTrue(driver.ensure_authenticated())

        post_requests = [item for item in requests if item[1] == 'POST']
        self.assertEqual(len(post_requests), 2)
        self.assertEqual(
            [item[2] for item in post_requests],
            ['https://kinopub.test/user/login', 'https://kinopub.test/user/login'],
        )
        self.assertNotIn('login-form[login]', post_requests[1][3])
        self.assertNotIn('login-form[password]', post_requests[1][3])

    @override_settings(KINOPUB_HTTP_LOGIN_TIMEOUT_SECONDS=0.01, CODE_LIFETIME_MINUTES=15)
    @patch('app.kinopub_http.cache.add', return_value=True)
    @patch('app.kinopub_http.time.sleep')
    def test_http_2fa_code_is_not_reused_for_a_later_challenge(self, _sleep, _claim_code):
        driver = self._driver_for_html(
            '<form id="login-form" method="post" action="/user/login">'
            '<input name="login-form[formcode]">'
            '<button type="submit">Войти</button></form>'
        )
        driver.base_url = 'https://kinopub.test/'
        driver._used_code_ids = set()
        driver._last_response = type('Response', (), {'status_code': 200})()
        code = type(
            'CodeStub',
            (),
            {
                'id': 42,
                'code': '123456',
                'created_at': timezone.now(),
                'received_at': timezone.now(),
            },
        )()
        excluded_ids = []

        class QuerySetStub:
            def __init__(self):
                self.excluded_ids = set()

            def exclude(self, id__in):
                self.excluded_ids = set(id__in)
                excluded_ids.append(self.excluded_ids)
                return self

            def order_by(self, *_args):
                return self

            def first(self):
                return code if not self.excluded_ids else None

        def request(_url, method='GET', **_kwargs):
            if method == 'POST':
                driver._soup = BeautifulSoup(
                    '<a href="/user/logout">Выйти</a>', 'html.parser'
                )
            return type('Response', (), {'status_code': 200})()

        driver._request = request
        with (
            patch('app.models.Code.objects.filter', side_effect=lambda **_kwargs: QuerySetStub()),
            patch('app.models.Code.objects.order_by') as order_by,
        ):
            order_by.return_value.first.return_value = code
            driver._wait_for_code('https://kinopub.test/user/login')
            self.assertEqual(driver._used_code_ids, {42})

            with self.assertRaises(TimeoutException):
                driver._wait_for_code('https://kinopub.test/user/login')

        self.assertGreaterEqual(len(excluded_ids), 2)
        self.assertEqual(excluded_ids[0], set())
        self.assertTrue(all(ids == {42} for ids in excluded_ids[1:]))

    @override_settings(KINOPUB_HTTP_LOGIN_TIMEOUT_SECONDS=0.01, CODE_LIFETIME_MINUTES=15)
    @patch('app.kinopub_http.cache.add', return_value=False)
    @patch('app.kinopub_http.time.sleep')
    def test_http_2fa_code_claimed_by_another_worker_is_not_submitted(
        self, _sleep, claim_code
    ):
        driver = self._driver_for_html(
            '<form id="login-form" method="post" action="/user/login">'
            '<input name="login-form[formcode]">'
            '<button type="submit">Войти</button></form>'
        )
        driver.base_url = 'https://kinopub.test/'
        driver._last_response = type('Response', (), {'status_code': 200})()
        code = type(
            'CodeStub',
            (),
            {
                'id': 43,
                'code': '654321',
                'created_at': timezone.now(),
                'received_at': timezone.now(),
            },
        )()
        requests = []

        class QuerySetStub:
            def __init__(self):
                self.excluded_ids = set()

            def exclude(self, id__in):
                self.excluded_ids = set(id__in)
                return self

            def order_by(self, *_args):
                return self

            def first(self):
                return code if not self.excluded_ids else None

        driver._request = lambda _url, method='GET', **_kwargs: requests.append(method)
        with (
            patch('app.models.Code.objects.filter', side_effect=lambda **_kwargs: QuerySetStub()),
            patch('app.models.Code.objects.order_by') as order_by,
        ):
            order_by.return_value.first.return_value = code
            with self.assertRaises(TimeoutException):
                driver._wait_for_code('https://kinopub.test/user/login')

        self.assertEqual(driver._used_code_ids, {43})
        self.assertNotIn('POST', requests)
        self.assertEqual(claim_code.call_args.args[0], 'kinopub:http-used-code:43')

    @override_settings(KINOPUB_BROWSER_FALLBACK_ENABLED=True)
    @patch('app.history_parser.notify_browser_fallback_once')
    @patch('app.history_parser.close_driver')
    @patch('app.history_parser._initialize_browser_session')
    @patch('app.history_parser.navigate_with_empty_page_recovery')
    def test_cloudflare_switches_http_transport_to_asset_hub(
        self,
        navigate,
        initialize_browser,
        close_driver,
        notify_fallback,
    ):
        http_driver = self._driver_for_html(
            '<title>Just a moment...</title><body>challenge-platform</body>'
        )
        http_driver.profile_key = 'main'
        navigate.side_effect = lambda driver, url: driver
        fallback_driver = type('FallbackDriver', (), {})()
        fallback_driver.page_source = '<html><body>history</body></html>'
        fallback_driver.current_url = 'https://kino.watch/history'
        fallback_driver.get = lambda url: setattr(fallback_driver, 'current_url', url)
        initialize_browser.return_value = fallback_driver

        result = history_parser.open_url_safe(
            http_driver,
            'https://kino.watch/history',
            session_type='main',
        )

        self.assertIs(result, fallback_driver)
        notify_fallback.assert_called_once()
        initialize_browser.assert_called_once_with(headless=True, session_type='main')
        close_driver.assert_called_once_with(http_driver)

    @override_settings(KINOPUB_BROWSER_FALLBACK_NOTIFY_TTL=60, DEV_CHANNEL_ID='dev-channel')
    @patch('app.telegram_bot.TelegramSender')
    @patch('app.kinopub_http.cache.add', side_effect=RuntimeError('Redis unavailable'))
    def test_fallback_notification_is_rate_limited_without_redis(
        self,
        _cache_add,
        sender_class,
    ):
        kinopub_http._LOCAL_FALLBACK_NOTICE_UNTIL.clear()

        kinopub_http.notify_browser_fallback_once('main', 'first failure')
        kinopub_http.notify_browser_fallback_once('main', 'second failure')

        sender_class.return_value.send_dev_log.assert_called_once()
