import asyncio
import logging
import os
from typing import Any

import aiohttp

from shared.constants import PERMANENT_ADMIN_IDS, UserRole

BACKEND_URL = os.getenv('BACKEND_URL')
BOT_TOKEN = os.getenv('BOT_TOKEN')

HEADERS = {'X-Bot-Token': BOT_TOKEN, 'Content-Type': 'application/json'}
BACKEND_REQUEST_TIMEOUT = float(os.getenv('BACKEND_REQUEST_TIMEOUT', '15'))
BACKEND_REQUEST_RETRIES = max(1, int(os.getenv('BACKEND_REQUEST_RETRIES', '2')))
RUNTIME_CONFIG = {}


def get_runtime_config(key: str, default=None):
    return RUNTIME_CONFIG.get(key, os.getenv(key, default))


async def load_runtime_config() -> None:
    data = await _execute_request('config/')
    if data and isinstance(data.get('values'), dict):
        RUNTIME_CONFIG.update(data['values'])
        if data.get('environment'):
            RUNTIME_CONFIG['ENVIRONMENT'] = data['environment']


async def _execute_request(
    path: str, method: str = 'GET', payload: dict = None, params: dict = None
) -> Any | None:
    url = f'{BACKEND_URL}/api/bot/{path}'
    async with aiohttp.ClientSession() as session:
        for attempt in range(BACKEND_REQUEST_RETRIES):
            try:
                async with session.request(
                    method,
                    url,
                    json=payload,
                    params=params,
                    headers=HEADERS,
                    timeout=BACKEND_REQUEST_TIMEOUT,
                ) as response:
                    if response.status == 200:
                        return await response.json()
                    if response.status == 409:
                        return {'success': False, 'error': 'outdated'}

                    if response.status < 500 or attempt == BACKEND_REQUEST_RETRIES - 1:
                        logging.warning(f'API request failed ({url}): Status {response.status}')
                        return None
            except (aiohttp.ClientError, TimeoutError) as exc:
                if attempt == BACKEND_REQUEST_RETRIES - 1:
                    # This client returns None to its callers. Do not report a
                    # failed error-reporting request as a second ERROR.
                    logging.warning(f'API temporarily unavailable ({url}): {exc}')
                    return None

            await asyncio.sleep(0.5 * (attempt + 1))


async def register_user(
    telegram_id: int,
    username: str,
    first_name: str,
    language_code: str,
    start_payload: str = None,
) -> bool:
    payload = {
        'telegram_id': telegram_id,
        'username': username,
        'first_name': first_name,
        'language_code': language_code,
    }
    if start_payload:
        payload['start_payload'] = start_payload
    data = await _execute_request('register/', method='POST', payload=payload)
    return bool(data)


async def set_user_role(telegram_id: int, role: str, message_id: int) -> dict:
    payload = {'telegram_id': telegram_id, 'role': role, 'message_id': message_id}
    data = await _execute_request('set_role/', method='POST', payload=payload)

    if data:
        if 'error' in data:
            return data
        return {'success': True}

    return {'success': False, 'error': 'api_error'}


async def update_user_data(
    telegram_id: int, username: str, first_name: str, language_code: str, is_active: bool = None
) -> bool:
    payload = {
        'telegram_id': telegram_id,
        'username': username,
        'first_name': first_name,
        'language_code': language_code,
    }
    if is_active is not None:
        payload['is_active'] = is_active

    data = await _execute_request('update_user/', method='POST', payload=payload)
    return bool(data)


async def search_shows(query: str, telegram_id: int = None) -> list:
    params = {'q': query}
    if telegram_id:
        params['telegram_id'] = telegram_id
    data = await _execute_request('search/', params=params)
    return data.get('results', []) if data else []


async def get_show_details(show_id: int, telegram_id: int = None) -> dict | None:
    params = {}
    if telegram_id:
        params['telegram_id'] = telegram_id
    return await _execute_request(f'show/{show_id}/', params=params)


async def get_show_by_imdb_id(imdb_id: str, telegram_id: int = None) -> dict | None:
    params = {}
    if telegram_id:
        params['telegram_id'] = telegram_id
    return await _execute_request(f'imdb/{imdb_id}/', params=params)


async def assign_view(telegram_id: int, view_id: int) -> dict | None:
    payload = {'telegram_id': telegram_id, 'view_id': view_id}
    return await _execute_request('assign_view/', method='POST', payload=payload)


async def unassign_view(telegram_id: int, view_id: int) -> bool:
    payload = {'telegram_id': telegram_id, 'view_id': view_id}
    data = await _execute_request('unassign_view/', method='POST', payload=payload)
    return bool(data)


async def toggle_view_check(view_id: int, telegram_id: int = None) -> dict | None:
    payload = {'view_id': view_id}
    if telegram_id:
        payload['telegram_id'] = telegram_id
    return await _execute_request('toggle_check/', method='POST', payload=payload)


async def check_user_role(telegram_id: int) -> str:
    if telegram_id in PERMANENT_ADMIN_IDS:
        return UserRole.ADMIN
    data = await _execute_request(f'check/{telegram_id}/')
    if data and data.get('exists'):
        return data.get('role', UserRole.GUEST)
    return UserRole.GUEST


async def get_latest_backup(telegram_id: int) -> dict | None:
    data = await _execute_request('backup/latest/', params={'telegram_id': telegram_id})
    return data.get('backup') if data else None


async def toggle_view_user(telegram_id: int, view_id: int) -> dict | None:
    payload = {'telegram_id': telegram_id, 'view_id': view_id}
    return await _execute_request('toggle_view_user/', method='POST', payload=payload)


async def rate_show(
    telegram_id: int, show_id: int, rating: float, season: int = None, episode: int = None
) -> dict | None:
    payload = {
        'telegram_id': telegram_id,
        'show_id': show_id,
        'rating': rating,
        'season': season,
        'episode': episode,
    }
    return await _execute_request('rate/', method='POST', payload=payload)


async def get_show_episodes(show_id: int, telegram_id: int = None) -> list:
    params = {}
    if telegram_id:
        params['telegram_id'] = telegram_id
    data = await _execute_request(f'show/{show_id}/episodes/', params=params)
    return data.get('episodes', []) if data else []


async def get_show_ratings_details(show_id: int, telegram_id: int = None) -> list:
    params = {}
    if telegram_id:
        params['telegram_id'] = telegram_id
    data = await _execute_request(f'show/{show_id}/ratings/', params=params)
    return data.get('ratings', []) if data else []


async def log_telegram_event(raw_data: dict):
    """
    Отправляет лог события (сообщения) в Django API.
    Принимает только сырые данные, логика разбора находится на стороне получателя (Admin).
    """
    # Используем fire-and-forget
    try:
        await _execute_request('log/', method='POST', payload=raw_data)
    except Exception:
        pass


async def send_log_entry(level: str, module: str, message: str, notify: bool = False):
    """
    Отправляет системный лог (ошибку/предупреждение) в базу Django.
    Ошибки при отправке игнорируются или выводятся в stderr, чтобы избежать рекурсии логгера.
    """
    payload = {
        'level': level,
        'module': module,
        'message': message,
    }
    if notify:
        payload['notify'] = True
    await _execute_request('log_entry/', method='POST', payload=payload)


async def get_user_groups(telegram_id: int) -> list:
    data = await _execute_request('get_user_groups/', params={'telegram_id': telegram_id})
    return data.get('groups', []) if data else []


async def assign_group_view(telegram_id: int, group_id: int, view_id: int) -> dict | None:
    payload = {'telegram_id': telegram_id, 'group_id': group_id, 'view_id': view_id}
    return await _execute_request('assign_group_view/', method='POST', payload=payload)


async def unassign_group_view(telegram_id: int, group_id: int, view_id: int) -> dict | None:
    payload = {'telegram_id': telegram_id, 'group_id': group_id, 'view_id': view_id}
    return await _execute_request('unassign_group_view/', method='POST', payload=payload)


async def get_shared_stats_meta(stat_id: str) -> dict | None:
    url = f'{BACKEND_URL}/api/webapp/shared_stats/{stat_id}/'
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=5) as response:
                if response.status == 200:
                    res_data = await response.json()
                    data = res_data.get('data', {})
                    if data:
                        first_year_data = next(iter(data.values()), {})
                        return first_year_data.get('meta', {})
    except Exception as e:
        logging.error(f'Error fetching shared stats meta ({stat_id}): {e}')
    return None


async def get_user_info(telegram_id: int) -> dict | None:
    return await _execute_request(f'check/{telegram_id}/')


async def set_user_privacy(telegram_id: int, is_anonymous: bool) -> dict | None:
    payload = {'telegram_id': telegram_id, 'is_anonymous': is_anonymous}
    return await _execute_request('set_privacy/', method='POST', payload=payload)
