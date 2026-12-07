import gzip
import json
import logging
import os
import tempfile
from pathlib import Path

from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from app.management.base import LoggableBaseCommand
from app.models import Country, Genre, Person, Show, ShowCrew, ShowDuration
from app.services.metrics import invalidate_duplicate_photo_urls_cache
from app.services.person_matching import _normalized_field, normalize_person_name
from app.services.person_photo_quarantine import quarantine_tmdb_photo_conflicts
from app.services.tmdb_client import TMDB_STATUS_MAPPING
from app.utils import normalize_country_name
from shared.constants import SHOW_TYPE_MAPPING, ShowType

logger = logging.getLogger(__name__)


class Command(LoggableBaseCommand):
    help = 'Idempotently bulk applies locally fetched TMDB metadata checkpoints.'

    def add_arguments(self, parser):
        parser.add_argument('--input-dir', required=True, type=Path)
        parser.add_argument('--batch-size', type=int, default=500)
        parser.add_argument('--max-chunks', type=int, default=0)
        parser.add_argument(
            '--skip-credits',
            action='store_true',
            help='Import title metadata without updating person and crew records.',
        )
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        if options['dry_run']:
            return self._handle_with_catalog_lock(*args, **options)

        from app.tasks import _redis_lock
        from shared.constants import RedisLock

        with _redis_lock(RedisLock.CATALOG_WRITES, timeout=14400) as acquired:
            if not acquired:
                raise CommandError('Catalog writes are busy; rerun the import later.')
            return self._handle_with_catalog_lock(*args, **options)

    def _handle_with_catalog_lock(self, *args, **options):
        input_dir = options['input_dir']
        batch_size = max(1, options['batch_size'])
        max_chunks = options['max_chunks']
        chunks = sorted(input_dir.glob('chunk-*.jsonl.gz'))
        if not chunks:
            raise CommandError(f'No checkpoint chunks found in {input_dir}')

        progress_path = input_dir / '.imported-chunks.json'
        imported = self._read_progress(progress_path)
        started_at = timezone.now()
        totals = {'chunks': 0, 'shows': 0, 'found': 0, 'not_found': 0, 'errors': 0}

        for path in chunks:
            chunk_index = self._chunk_index(path)
            if chunk_index in imported:
                continue
            records = self._read_chunk(path)
            if not records:
                imported.add(chunk_index)
                self._write_progress(progress_path, imported)
                continue
            error_count = sum(record['status'] == 'error' for record in records)
            if error_count:
                raise CommandError(
                    f'{path.name} still has {error_count} retryable TMDB errors; '
                    'resume the fetch before importing this chunk.'
                )

            counts = self._apply_chunk(
                records,
                batch_size,
                dry_run=options['dry_run'],
                skip_credits=options['skip_credits'],
            )
            for key, value in counts.items():
                totals[key] += value
            totals['chunks'] += 1
            if not options['dry_run'] and counts['errors'] == 0:
                imported.add(chunk_index)
                self._write_progress(progress_path, imported)

            logger.info(
                'TMDB result import checkpoint=%s shows=%s found=%s not_found=%s '
                'errors=%s elapsed_seconds=%.1f',
                chunk_index,
                counts['shows'],
                counts['found'],
                counts['not_found'],
                counts['errors'],
                (timezone.now() - started_at).total_seconds(),
            )
            if max_chunks and totals['chunks'] >= max_chunks:
                break

        logger.info(
            'TMDB result import complete: chunks=%s shows=%s found=%s not_found=%s errors=%s',
            totals['chunks'],
            totals['shows'],
            totals['found'],
            totals['not_found'],
            totals['errors'],
        )

    @staticmethod
    def _chunk_index(path):
        try:
            return int(path.name.removesuffix('.jsonl.gz').removeprefix('chunk-'))
        except ValueError as exc:
            raise CommandError(f'Invalid chunk filename: {path.name}') from exc

    @staticmethod
    def _read_progress(path):
        if not path.exists():
            return set()
        try:
            return {int(value) for value in json.loads(path.read_text(encoding='utf-8'))}
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise CommandError(f'Cannot read import progress file {path}: {exc}') from exc

    @staticmethod
    def _write_progress(path, imported):
        fd, temp_name = tempfile.mkstemp(prefix=f'{path.name}.', suffix='.tmp', dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(sorted(imported), handle, separators=(',', ':'))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _read_chunk(path):
        records = []
        with gzip.open(path, 'rt', encoding='utf-8') as handle:
            for line_number, line in enumerate(handle, start=1):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise CommandError(f'{path.name}:{line_number}: invalid JSON') from exc
                if record.get('status') not in {'found', 'not_found', 'error'}:
                    raise CommandError(f'{path.name}:{line_number}: invalid result status')
                records.append(record)
        return records

    def _apply_chunk(self, records, batch_size, *, dry_run, skip_credits=False):
        show_ids = [int(record['show_id']) for record in records]
        shows = Show.objects.in_bulk(show_ids)
        found_records = [record for record in records if record['status'] == 'found']
        tmdb_ids = {
            int(record.get('resolved_tmdb_id'))
            for record in found_records
            if record.get('resolved_tmdb_id')
        }
        tmdb_owners = (
            {
                (tmdb_id, show_type): show_id
                for tmdb_id, show_type, show_id in Show.objects.filter(
                    tmdb_id__in=tmdb_ids
                ).values_list('tmdb_id', 'type', 'id')
            }
            if tmdb_ids
            else {}
        )
        reserved_tmdb_ids = {}
        tmdb_conflicts = []
        genre_names = set()
        country_names = set()
        genre_links = []
        country_links = []
        duration_by_show = {}
        now = timezone.now()
        with transaction.atomic():
            updates = []
            updates_by_fields = {}
            for record in records:
                show = shows.get(int(record['show_id']))
                if not show:
                    continue
                fields_to_update = {'tmdb_enrichment_checked_at', 'updated_at'}
                status = record['status']
                if status == 'error':
                    continue
                show.tmdb_enrichment_checked_at = now
                show.updated_at = now
                if status == 'not_found':
                    updates.append(show)
                    updates_by_fields.setdefault(tuple(sorted(fields_to_update)), []).append(show)
                    continue

                details = record.get('details') or {}
                media_type = record.get('media_type') or 'movie'
                resolved_type = (
                    SHOW_TYPE_MAPPING[ShowType.SERIES]
                    if media_type == 'tv'
                    else SHOW_TYPE_MAPPING[ShowType.MOVIE]
                )
                resolved_tmdb_id = record.get('resolved_tmdb_id')
                if resolved_tmdb_id:
                    resolved_tmdb_id = int(resolved_tmdb_id)
                    tmdb_identity = (resolved_tmdb_id, resolved_type)
                    owner_id = tmdb_owners.get(tmdb_identity)
                    reserved_owner = reserved_tmdb_ids.get(tmdb_identity)
                    if owner_id in (None, show.id) and reserved_owner in (None, show.id):
                        if show.tmdb_id != resolved_tmdb_id:
                            show.tmdb_id = resolved_tmdb_id
                            fields_to_update.add('tmdb_id')
                        reserved_tmdb_ids[tmdb_identity] = show.id
                    else:
                        tmdb_conflicts.append(
                            (resolved_tmdb_id, resolved_type, show.id, owner_id or reserved_owner)
                        )

                external_ids = details.get('external_ids') or {}
                imdb_id = external_ids.get('imdb_id') or record.get('source_imdb_id')
                if imdb_id and not show.imdb_url:
                    show.imdb_url = f'https://www.imdb.com/title/{imdb_id}/'
                    fields_to_update.add('imdb_url')

                title = details.get('title') or details.get('name')
                original_title = details.get('original_title') or details.get('original_name')
                if title and show.title != title:
                    show.title = title
                    fields_to_update.add('title')
                if original_title and show.original_title != original_title:
                    show.original_title = original_title
                    fields_to_update.add('original_title')
                date_str = details.get('release_date') or details.get('first_air_date')
                if date_str and len(date_str) >= 4 and date_str[:4].isdigit():
                    year = int(date_str[:4])
                    if show.year != year:
                        show.year = year
                        fields_to_update.add('year')
                if details.get('overview') and show.plot != details['overview']:
                    show.plot = details['overview']
                    fields_to_update.add('plot')
                if details.get('poster_path') and show.tmdb_poster_path != details['poster_path']:
                    show.tmdb_poster_path = details['poster_path']
                    fields_to_update.add('tmdb_poster_path')
                if details.get('status'):
                    status = TMDB_STATUS_MAPPING.get(details['status'], details['status'])
                    if show.status != status:
                        show.status = status
                        fields_to_update.add('status')
                if show.type != resolved_type:
                    show.type = resolved_type
                    fields_to_update.add('type')
                updates.append(show)
                updates_by_fields.setdefault(tuple(sorted(fields_to_update)), []).append(show)

                for item in details.get('genres') or []:
                    if item.get('name'):
                        genre_names.add(item['name'])
                        genre_links.append((show.id, item['name']))
                for item in details.get('production_countries') or []:
                    if item.get('name'):
                        name = normalize_country_name(item['name'])
                        country_names.add(name)
                        country_links.append((show.id, name))
                if media_type == 'movie':
                    runtime = details.get('runtime')
                    if runtime and runtime > 0:
                        duration_by_show[show.id] = int(runtime) * 60

            if dry_run:
                transaction.set_rollback(True)
                self._log_tmdb_conflicts(tmdb_conflicts)
                return {
                    'shows': len(updates),
                    'found': sum(record['status'] == 'found' for record in records),
                    'not_found': sum(record['status'] == 'not_found' for record in records),
                    'errors': sum(record['status'] == 'error' for record in records),
                }

            if updates:
                for update_fields, grouped_updates in updates_by_fields.items():
                    Show.objects.bulk_update(
                        grouped_updates,
                        update_fields,
                        batch_size=batch_size,
                    )

            if genre_names:
                Genre.objects.bulk_create(
                    [Genre(name=name) for name in genre_names],
                    batch_size=batch_size,
                    ignore_conflicts=True,
                )
                genre_ids = dict(
                    Genre.objects.filter(name__in=genre_names).values_list('name', 'id')
                )
                through = Show.genres.through
                through.objects.bulk_create(
                    [
                        through(show_id=show_id, genre_id=genre_ids[name])
                        for show_id, name in genre_links
                        if name in genre_ids
                    ],
                    batch_size=batch_size,
                    ignore_conflicts=True,
                )

            if country_names:
                Country.objects.bulk_create(
                    [Country(name=name) for name in country_names],
                    batch_size=batch_size,
                    ignore_conflicts=True,
                )
                country_ids = dict(
                    Country.objects.filter(name__in=country_names).values_list('name', 'id')
                )
                through = Show.countries.through
                through.objects.bulk_create(
                    [
                        through(show_id=show_id, country_id=country_ids[name])
                        for show_id, name in country_links
                        if name in country_ids
                    ],
                    batch_size=batch_size,
                    ignore_conflicts=True,
                )

            if not skip_credits:
                self._apply_credits(
                    [record for record in found_records if int(record['show_id']) in shows],
                    batch_size,
                    now,
                )

            if duration_by_show:
                existing_durations = {
                    row.show_id: row
                    for row in ShowDuration.objects.filter(
                        show_id__in=duration_by_show,
                        season_number__isnull=True,
                        episode_number__isnull=True,
                    )
                }
                duration_updates = []
                duration_creates = []
                for show_id, seconds in duration_by_show.items():
                    existing = existing_durations.get(show_id)
                    if existing and not existing.is_estimated:
                        continue
                    if existing:
                        existing.duration_seconds = seconds
                        existing.is_estimated = True
                        existing.updated_at = now
                        duration_updates.append(existing)
                    else:
                        duration_creates.append(
                            ShowDuration(
                                show_id=show_id,
                                season_number=None,
                                episode_number=None,
                                duration_seconds=seconds,
                                is_estimated=True,
                            )
                        )
                if duration_updates:
                    ShowDuration.objects.bulk_update(
                        duration_updates,
                        ['duration_seconds', 'is_estimated', 'updated_at'],
                        batch_size=batch_size,
                    )
                if duration_creates:
                    ShowDuration.objects.bulk_create(
                        duration_creates,
                        batch_size=batch_size,
                        ignore_conflicts=True,
                    )

        self._log_tmdb_conflicts(tmdb_conflicts)

        return {
            'shows': len(updates),
            'found': sum(record['status'] == 'found' for record in records),
            'not_found': sum(record['status'] == 'not_found' for record in records),
            'errors': sum(record['status'] == 'error' for record in records),
        }

    @staticmethod
    def _log_tmdb_conflicts(conflicts):
        if conflicts:
            logger.warning(
                'Skipped %s same-media TMDB ID collisions; sample=%s',
                len(conflicts),
                conflicts[:10],
            )

    @staticmethod
    def _apply_credits(records, batch_size, now):
        person_data_by_id = {}
        occurrences = []
        for record in records:
            details = record.get('details') or {}
            show_id = int(record['show_id'])
            credits = details.get('credits') or {}
            for person_data in (credits.get('cast') or [])[:30]:
                person_id = person_data.get('id')
                if not person_id or not person_data.get('name'):
                    continue
                person_id = int(person_id)
                person_data_by_id.setdefault(person_id, person_data)
                occurrences.append(
                    (show_id, person_id, person_data.get('character') or 'Актёр', 'Actor')
                )
            for person_data in credits.get('crew') or []:
                job = person_data.get('job')
                person_id = person_data.get('id')
                if (
                    job not in {'Director', 'Producer', 'Writer', 'Executive Producer'}
                    or not person_id
                    or not person_data.get('name')
                ):
                    continue
                person_id = int(person_id)
                person_data_by_id.setdefault(person_id, person_data)
                occurrences.append(
                    (show_id, person_id, job, person_data.get('department'))
                )

        if not person_data_by_id:
            return

        person_ids = list(person_data_by_id)
        people_by_tmdb_id = {
            person.tmdb_id: person
            for person in Person.objects.filter(tmdb_id__in=person_ids)
        }
        missing_ids = set(person_ids) - set(people_by_tmdb_id)
        missing_people = [person_data_by_id[person_id] for person_id in missing_ids]
        normalized_names = {
            normalize_person_name(person_data.get('name'))
            for person_data in missing_people
            if person_data.get('name')
        }
        name_candidates = []
        if normalized_names:
            name_candidates = list(
                Person.objects.filter(master_person__isnull=True, tmdb_id__isnull=True)
                .annotate(
                    _tmdb_normalized_name=_normalized_field('name'),
                    _tmdb_normalized_en_name=_normalized_field('en_name'),
                )
                .filter(_tmdb_normalized_name__in=normalized_names)
            )
        candidates_by_name = {}
        for person in name_candidates:
            candidates_by_name.setdefault(person._tmdb_normalized_name, []).append(person)

        candidate_ids_by_tmdb = {}
        shared_name_matches = {
            person_id: []
            for person_id in missing_ids
        }
        for person_id in missing_ids:
            data = person_data_by_id[person_id]
            normalized_name = normalize_person_name(data.get('name'))
            normalized_en_name = normalize_person_name(data.get('original_name'))
            candidates = candidates_by_name.get(normalized_name, [])
            if normalized_en_name:
                candidates = [
                    person
                    for person in candidates
                    if person._tmdb_normalized_en_name == normalized_en_name
                ]
            candidate_ids_by_tmdb[person_id] = [person.id for person in candidates]

        candidate_ids = {
            candidate_id
            for candidates in candidate_ids_by_tmdb.values()
            for candidate_id in candidates
        }
        if candidate_ids:
            show_ids = {show_id for show_id, *_ in occurrences}
            shared_rows = set(
                ShowCrew.objects.filter(show_id__in=show_ids, person_id__in=candidate_ids)
                .values_list('show_id', 'person_id')
            )
            occurrences_by_tmdb = {}
            for show_id, person_id, _, _ in occurrences:
                occurrences_by_tmdb.setdefault(person_id, set()).add(show_id)
            for person_id in missing_ids:
                possible = set(candidate_ids_by_tmdb.get(person_id, []))
                for show_id in occurrences_by_tmdb.get(person_id, set()):
                    matches = [
                        candidate_id
                        for candidate_id in possible
                        if (show_id, candidate_id) in shared_rows
                    ]
                    if len(matches) == 1:
                        shared_name_matches[person_id].append(matches[0])

        reserved_person_ids = set()
        pending_people = []
        changed_people = {}
        photo_changed_ids = set()
        photo_urls = set()
        for person_id in missing_ids:
            candidates = candidate_ids_by_tmdb.get(person_id, [])
            selected_id = candidates[0] if len(candidates) == 1 else None
            if selected_id in reserved_person_ids:
                selected_id = None
            if selected_id is None:
                for shared_id in shared_name_matches.get(person_id, []):
                    if shared_id not in reserved_person_ids:
                        selected_id = shared_id
                        break

            data = person_data_by_id[person_id]
            if selected_id is None:
                person = Person(
                    name=data['name'],
                    en_name=data.get('original_name') or None,
                    tmdb_id=person_id,
                )
                profile_path = data.get('profile_path')
                if profile_path:
                    person.tmdb_photo_url = f'https://image.tmdb.org/t/p/w200{profile_path}'
                    person.is_photo_fetched = True
                    photo_urls.add(person.tmdb_photo_url)
                pending_people.append(person)
                reserved_person_ids.add(-person_id)
                continue

            person = next(person for person in name_candidates if person.id == selected_id)
            reserved_person_ids.add(person.id)
            person.tmdb_id = person_id
            if data.get('original_name') and not person.en_name:
                person.en_name = data['original_name']
            profile_path = data.get('profile_path')
            if profile_path and not person.tmdb_photo_url:
                person.tmdb_photo_url = f'https://image.tmdb.org/t/p/w200{profile_path}'
                person.is_photo_fetched = True
                photo_changed_ids.add(person.id)
                photo_urls.add(person.tmdb_photo_url)
            person.updated_at = now
            changed_people[person.id] = person
            people_by_tmdb_id[person_id] = person

        for person_id, person in people_by_tmdb_id.items():
            data = person_data_by_id[person_id]
            changed = False
            if data.get('original_name') and not person.en_name:
                person.en_name = data['original_name']
                changed = True
            profile_path = data.get('profile_path')
            if profile_path and not person.tmdb_photo_url:
                person.tmdb_photo_url = f'https://image.tmdb.org/t/p/w200{profile_path}'
                person.is_photo_fetched = True
                photo_changed_ids.add(person.id)
                photo_urls.add(person.tmdb_photo_url)
                changed = True
            if changed:
                person.updated_at = now
                changed_people[person.id] = person

        if pending_people:
            Person.objects.bulk_create(
                pending_people,
                batch_size=batch_size,
                ignore_conflicts=True,
            )
            created_people = {
                person.tmdb_id: person
                for person in Person.objects.filter(
                    tmdb_id__in=[person.tmdb_id for person in pending_people]
                )
            }
            people_by_tmdb_id.update(created_people)
            photo_changed_ids.update(
                person.id for person in created_people.values() if person.tmdb_photo_url
            )
        if changed_people:
            Person.objects.bulk_update(
                changed_people.values(),
                ['tmdb_id', 'en_name', 'tmdb_photo_url', 'is_photo_fetched', 'updated_at'],
                batch_size=batch_size,
            )

        crew_rows = []
        for show_id, person_id, profession, en_profession in occurrences:
            person = people_by_tmdb_id.get(person_id)
            if not person:
                continue
            crew_rows.append(
                ShowCrew(
                    show_id=show_id,
                    person_id=person.id,
                    canonical_person_id=person.master_person_id or person.id,
                    profession=profession,
                    en_profession=en_profession,
                )
            )
        if crew_rows:
            ShowCrew.objects.bulk_create(
                crew_rows,
                batch_size=batch_size,
                ignore_conflicts=True,
            )

        if photo_urls:
            unresolved_urls = set(
                Person.objects.filter(
                    master_person__isnull=True,
                    tmdb_id__isnull=True,
                    tmdb_photo_url__in=photo_urls,
                ).values_list('tmdb_photo_url', flat=True)
            )
            if unresolved_urls:
                confirmed_by_url = {}
                for person in Person.objects.filter(
                    pk__in=photo_changed_ids,
                    tmdb_photo_url__in=unresolved_urls,
                ).order_by('id'):
                    confirmed_by_url.setdefault(person.tmdb_photo_url, person)
                for person in confirmed_by_url.values():
                    quarantine_tmdb_photo_conflicts(person.id)

        if pending_people or changed_people:
            transaction.on_commit(invalidate_duplicate_photo_urls_cache)
