"""Resolve ambiguous aggregate crew roles using explicit episode credits."""

from collections import Counter, defaultdict

from app.services.credit_roles import credit_role
from app.services.series_participation import resolve_job_count


def ambiguous_crew_bounds(aggregate):
    """Return bounds for roles whose aggregate job counts cannot be combined."""
    bounds = {}
    if not isinstance(aggregate, dict) or not isinstance(aggregate.get('crew'), list):
        return bounds
    for person in aggregate['crew']:
        if not isinstance(person, dict) or not person.get('id') or not isinstance(person.get('jobs'), list):
            continue
        jobs = defaultdict(list)
        for job in person['jobs']:
            if not isinstance(job, dict) or not job.get('job'):
                continue
            n = job.get('episode_count')
            jobs[credit_role(job['job'])].append(n if type(n) is int and n >= 0 else None)
        total = person.get('total_episode_count')
        for role, counts in jobs.items():
            resolved = resolve_job_count(counts, total)
            if resolved is None:
                values = [n for n in counts if n is not None]
                bounds[(person['id'], role)] = (
                    max(values, default=0), sum(values) if len(values) == len(counts) else None
                )
    return bounds


def aggregate_job_counts(aggregate, bounds):
    jobs = {}
    for person in aggregate.get('crew', []):
        if not isinstance(person, dict) or not isinstance(person.get('jobs'), list):
            continue
        grouped = defaultdict(dict)
        for job in person['jobs']:
            if not isinstance(job, dict) or not job.get('job'):
                continue
            role = credit_role(job['job'])
            name = job['job'].strip().casefold()
            n = job.get('episode_count')
            if name in grouped[role] or type(n) is not int or n < 0:
                grouped[role][name] = None
            else:
                grouped[role][name] = n
        for role, counts in grouped.items():
            key = (person.get('id'), role)
            if key in bounds and all(n is not None for n in counts.values()):
                jobs[key] = counts
    return jobs


def count_episode_crew(seasons, bounds, job_counts=None):
    """Return counts only for a complete, internally consistent season listing."""
    counts, jobs, seen_episodes = Counter(), defaultdict(Counter), set()
    missing_crew = False
    for number, expected, detail in seasons:
        if not isinstance(detail, dict) or not isinstance(detail.get('episodes'), list):
            return None
        episodes = detail['episodes']
        if len(episodes) != expected:
            return None
        for episode in episodes:
            if (not isinstance(episode, dict) or episode.get('season_number') != number
                    or not episode.get('id') or episode['id'] in seen_episodes):
                return None
            seen_episodes.add(episode['id'])
            crew = episode.get('crew')
            if not isinstance(crew, list) or not crew:
                missing_crew = True
                continue
            roles, episode_jobs = set(), set()
            for credit in crew:
                if not isinstance(credit, dict) or not credit.get('id') or not credit.get('job'):
                    return None
                key = (credit['id'], credit_role(credit['job']))
                roles.add(key)
                episode_jobs.add((key, credit['job'].strip().casefold()))
            counts.update(roles)
            for key, job in episode_jobs:
                jobs[key][job] += 1
    result = {}
    for key, (lower, upper) in bounds.items():
        n = counts[key]
        if missing_crew and (not job_counts or key not in job_counts or jobs[key] != job_counts[key]):
            continue
        if n > 0 and n >= lower and (upper is None or n <= upper):
            result[key] = n
    return None if missing_crew and not result else result


def fetch_episode_crew(client, tmdb_id):
    aggregate = client.get_series_aggregate_credits(tmdb_id)
    if not isinstance(aggregate, dict) or not isinstance(aggregate.get('crew'), list):
        return None
    bounds = ambiguous_crew_bounds(aggregate)
    if not bounds:
        return []
    details = client.get_series_title_evidence(tmdb_id)
    if not isinstance(details, dict) or not isinstance(details.get('seasons'), list):
        return None
    seasons, numbers = [], set()
    for season in details['seasons']:
        if not isinstance(season, dict):
            return None
        number, expected = season.get('season_number'), season.get('episode_count')
        if type(number) is not int or type(expected) is not int or expected < 0 or number in numbers:
            return None
        numbers.add(number)
        if expected:
            seasons.append((number, expected, client.get_series_season(tmdb_id, number)))
    if not seasons:
        return None
    counts = count_episode_crew(seasons, bounds, aggregate_job_counts(aggregate, bounds))
    if counts is None:
        return None
    return [(pid, role, n) for (pid, role), n in counts.items()]
