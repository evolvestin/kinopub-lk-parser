"""Keep episode credit evidence and reuse unchanged seasons on TMDB updates."""

import hashlib
import json
from collections import Counter, defaultdict

from app.services.credit_roles import credit_role
from app.services.series_participation import tmdb_credit_fingerprint
from app.services.tmdb_episode_crew import (
    aggregate_job_counts, ambiguous_crew_bounds, count_episode_crew,
)


def _compact_episode(episode, number, tracked):
    if not isinstance(episode, dict) or episode.get('season_number') != number or not episode.get('id'):
        return None
    crew = episode.get('crew')
    if not isinstance(crew, list) or not crew:
        compact = []
    else:
        compact = []
        for credit in crew:
            if not isinstance(credit, dict) or not credit.get('id') or not credit.get('job'):
                return None
            if (credit['id'], credit_role(credit['job'])) in tracked:
                compact.append({'id': credit['id'], 'job': credit['job']})
        # Preserve the distinction between an empty source credit list and
        # credits belonging exclusively to people outside the tracked roles.
        if not compact:
            compact = [{'id': -1, 'job': 'untracked'}]
    return {'id': episode['id'], 'season_number': number,
            'episode_number': episode.get('episode_number'), 'crew': compact}


def _season_detail(detail, number, expected, tracked):
    if not isinstance(detail, dict) or not isinstance(detail.get('episodes'), list):
        return None
    if len(detail['episodes']) != expected:
        return None
    episodes = [_compact_episode(e, number, tracked) for e in detail['episodes']]
    return episodes if all(e is not None for e in episodes) else None


def refresh_episode_evidence(client, tmdb_id, aggregate, previous=None):
    """Reuse stored episodes, fetching appended episodes or new seasons only.

    If aggregate changes cannot be explained by the appended episodes, obtain
    fresh evidence for the series. Unknown or inconsistent data stays unknown.
    """
    bounds = ambiguous_crew_bounds(aggregate)
    if not bounds:
        return [], {}
    tracked = set(bounds)
    crew_hash = tmdb_credit_fingerprint({'cast': [], 'crew': aggregate['crew']})
    relevant = []
    for person in aggregate['crew']:
        if not isinstance(person, dict) or not isinstance(person.get('jobs'), list):
            continue
        for job in person['jobs']:
            if isinstance(job, dict) and job.get('job') and (person.get('id'), credit_role(job['job'])) in tracked:
                relevant.append((person['id'], person.get('total_episode_count'), job['job'], job.get('episode_count')))
    tracked_hash = hashlib.sha256(json.dumps(sorted(json.dumps(row) for row in relevant)).encode()).hexdigest()
    previous = previous or {}
    old_tracked = {tuple(key) for key in previous.get('tracked', [])}
    if previous.get('tracked_hash') == tracked_hash and tracked <= old_tracked:
        evidence = {**previous, 'crew_hash': crew_hash}
        evidence.pop('pending', None)
        return _result(previous['seasons'], bounds, aggregate), evidence
    details = client.get_series_title_evidence(tmdb_id)
    if not isinstance(details, dict) or not isinstance(details.get('seasons'), list):
        return None, {}
    expected = {}
    for season in details['seasons']:
        if not isinstance(season, dict):
            return None, {}
        number, count = season.get('season_number'), season.get('episode_count')
        if type(number) is not int or type(count) is not int or count < 0 or number in expected:
            return None, {}
        if count:
            expected[number] = count
    if not expected:
        return None, {}

    old = previous.get('seasons', {})
    reusable = bool(old) and tracked <= old_tracked and all(
        int(n) in expected and len(episodes) <= expected[int(n)]
        for n, episodes in old.items()
    )
    # Changed credits without appended episodes can be corrections to any
    # existing season. The aggregate does not identify the affected season.
    appended = any(count > len(old.get(str(n), [])) for n, count in expected.items())
    reusable = reusable and appended

    def collect(reuse):
        seasons = {}
        for number, count in sorted(expected.items()):
            episodes = list(old.get(str(number), [])) if reuse else []
            numbers = [e.get('episode_number') for e in episodes]
            if episodes and len(episodes) < count and numbers == list(range(1, len(episodes) + 1)):
                for ep_number in range(len(episodes) + 1, count + 1):
                    episode = _compact_episode(client.get_series_episode(tmdb_id, number, ep_number), number, tracked)
                    if not episode or episode['episode_number'] != ep_number:
                        return None
                    episodes.append(episode)
            elif not episodes or len(episodes) != count:
                episodes = _season_detail(client.get_series_season(tmdb_id, number), number, count, tracked)
                if episodes is None:
                    return None
            seasons[str(number)] = episodes
        return seasons

    seasons = collect(reusable)
    if seasons is None:
        return None, {}
    if reusable and not _matches_jobs(seasons, aggregate_job_counts(aggregate, bounds), bounds):
        seasons = collect(False)
        if seasons is None:
            return None, {}
    result = _result(seasons, bounds, aggregate)
    if result is None:
        return None, {}
    return result, {'crew_hash': crew_hash, 'tracked_hash': tracked_hash,
                    'tracked': sorted([list(k) for k in tracked]), 'seasons': seasons}


def _result(seasons, bounds, aggregate):
    listing = [(int(n), len(episodes), {'episodes': episodes}) for n, episodes in seasons.items()]
    counts = count_episode_crew(listing, bounds, aggregate_job_counts(aggregate, bounds))
    return None if counts is None else [(pid, role, n) for (pid, role), n in counts.items()]


def _matches_jobs(seasons, expected, bounds):
    # Require exact per-job totals before reusing old evidence after a change.
    if set(expected) != set(bounds):
        return False
    actual = defaultdict(Counter)
    seen = set()
    for episodes in seasons.values():
        for episode in episodes:
            if episode['id'] in seen:
                return False
            seen.add(episode['id'])
            jobs = set()
            for credit in episode['crew']:
                key = (credit['id'], credit_role(credit['job']))
                jobs.add((key, credit['job'].strip().casefold()))
            for key, job in jobs:
                actual[key][job] += 1
    return all(actual[key] == counts for key, counts in expected.items())
