"""Read-only Docker Compose service health checks for health reports."""

import json
import os
import socket
from http.client import HTTPConnection


COMPOSE_SERVICES_TO_CHECK = (
    'db',
    'redis',
    'web',
    'asgi',
    'celery',
    'celery-metrics',
    'celery-beat',
    'email-listener',
    'telegram-bot',
    'telegram-bot-api',
    'health-monitor',
)
DOCKER_API_VERSION = 'v1.41'
DOCKER_SOCKET_PATH = os.getenv('DOCKER_SOCKET_PATH', '/var/run/docker.sock')


class _UnixSocketHTTPConnection(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        self.sock.connect(DOCKER_SOCKET_PATH)


def _docker_get(path):
    connection = _UnixSocketHTTPConnection('localhost', timeout=3)
    try:
        connection.request('GET', f'/{DOCKER_API_VERSION}{path}')
        response = connection.getresponse()
        body = response.read()
        if response.status != 200:
            raise RuntimeError(f'Docker API returned HTTP {response.status}')
        return json.loads(body)
    finally:
        connection.close()


def _current_project(containers):
    hostname = os.getenv('HOSTNAME') or socket.gethostname()
    current = next(
        (container for container in containers if container['Id'].startswith(hostname)),
        None,
    )
    if current:
        project = current.get('Labels', {}).get('com.docker.compose.project')
        if project:
            return project

    projects = {
        labels.get('com.docker.compose.project')
        for container in containers
        if (labels := container.get('Labels', {})).get('com.docker.compose.service')
        and labels.get('com.docker.compose.project')
    }
    if len(projects) == 1:
        return projects.pop()
    raise RuntimeError('Could not identify this Docker Compose project')


def get_compose_service_health():
    """Return running/health status and latest healthcheck time for app services."""
    containers = _docker_get('/containers/json?all=1')
    project = _current_project(containers)
    by_service = {}
    for container in containers:
        labels = container.get('Labels', {})
        if labels.get('com.docker.compose.project') != project:
            continue
        service = labels.get('com.docker.compose.service')
        if service:
            by_service.setdefault(service, []).append(container)

    services = {}
    for service in COMPOSE_SERVICES_TO_CHECK:
        matches = by_service.get(service, [])
        if not matches:
            services[service] = {'status': 'missing'}
            continue

        container = matches[0]
        inspected = _docker_get(f"/containers/{container['Id']}/json")
        state = inspected.get('State', {})
        health = state.get('Health') or {}
        health_log = health.get('Log') or []
        latest_check = health_log[-1] if health_log else {}
        running = state.get('Status') == 'running'
        health_status = health.get('Status')

        if not running:
            status = 'unavailable'
        elif health_status == 'unhealthy':
            status = 'unhealthy'
        elif health_status == 'starting':
            status = 'starting'
        else:
            status = 'ok'

        services[service] = {
            'status': status,
            'container_state': state.get('Status'),
            'healthcheck': health_status or 'not_configured',
            'started_at': state.get('StartedAt'),
            'last_healthcheck_at': latest_check.get('End'),
            'restart_count': inspected.get('RestartCount', 0),
        }

    return services
