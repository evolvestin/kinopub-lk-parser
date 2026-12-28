import logging
import time
from datetime import timedelta

from django.db import OperationalError, transaction
from django.db.models import F, Q
from django.utils import timezone

from app.management.base import LoggableBaseCommand
from app.models import Country, ExternalRating, Genre, Person, Show, ShowCrew, ShowPoster
from app.services.director_credit_reconciliation import (
    reconcile_source_director_conflicts, refresh_linked_tmdb_director_evidence,
)
from app.services.metrics import invalidate_duplicate_photo_urls_cache
from app.services.person_matching import _normalized_field, normalize_person_name
from app.services.poiskkino_client import PoiskkinoClient
from app.tasks import get_kp_mapping
from app.utils import normalize_country_name
from shared.constants import SHOW_STATUS_MAPPING

FREE_DAILY_REQUEST_LIMIT = 200
POISKKINO_BATCH_SIZE = 250
POISKKINO_REFRESH_DAYS = 3
DEADLOCK_RETRY_ATTEMPTS = 4


class Command(LoggableBaseCommand):
    help = (
        'Refreshes Poiskkino data for shows with a KinoPoisk ID. '
        'The oldest records are processed first.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit',
            type=int,
            default=None,
            help='Optional cap for shows in this run (default: 200 * 250).',
        )

    @staticmethod
    def _object_list(item, field_name):
        value = item.get(field_name) if isinstance(item, dict) else None
        if not isinstance(value, list):
            return []
        return [entry for entry in value if isinstance(entry, dict)]

    @staticmethod
    def _coerce_person_id(value):
        """Return a valid source person ID without making another API request."""
        if value in (None, ''):
            return None
        try:
            person_id = int(value)
        except (TypeError, ValueError):
            return None
        return person_id if person_id > 0 else None

    @staticmethod
    def _usable_person_photo(value):
        if not value or any(
            marker in value
            for marker in ('iphone360_0.jpeg', 'no-poster', 'no-photo', 'avatar_empty')
        ):
            return None
        return value

    @staticmethod
    def _published_kp_rating(value):
        """Return a real published KP rating; zero is the source's no-rating value."""
        if value in (None, ''):
            return None
        try:
            rating = float(value)
        except (TypeError, ValueError):
            return None
        return rating if rating > 0 else None

    @staticmethod
    def _is_deadlock(error):
        cause = getattr(error, '__cause__', None)
        sqlstate = getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None)
        return sqlstate == '40P01' or 'deadlock detected' in str(error).lower()

    @classmethod
    def _with_deadlock_retry(cls, operation, description):
        """Retry an idempotent write when another catalog writer wins a race."""
        for attempt in range(DEADLOCK_RETRY_ATTEMPTS):
            try:
                return operation()
            except OperationalError as error:
                if not cls._is_deadlock(error) or attempt == DEADLOCK_RETRY_ATTEMPTS - 1:
                    raise

                delay = 0.5 * (2**attempt)
                logging.warning(
                    'Deadlock while %s; retrying in %.1fs (%s/%s).',
                    description,
                    delay,
                    attempt + 1,
                    DEADLOCK_RETRY_ATTEMPTS - 1,
                )
                time.sleep(delay)

    def handle(self, *args, **options):
        requested_limit = options.get('limit')
        selection_limit = FREE_DAILY_REQUEST_LIMIT * POISKKINO_BATCH_SIZE
        if requested_limit is not None:
            selection_limit = min(max(requested_limit, 0), selection_limit)

        now = timezone.now()
        stale_cutoff = now - timedelta(days=POISKKINO_REFRESH_DAYS)
        kp_mapping = get_kp_mapping()
        reverse_kp_mapping = {show_id: kp_id for kp_id, show_id in kp_mapping.items()}
        kp_show_ids = list(reverse_kp_mapping)
        freshness_filter = Q(poiskkino_updated_at__isnull=True) | Q(
            poiskkino_updated_at__lt=stale_cutoff
        )

        selected_ids = list(
            Show.objects.filter(id__in=kp_show_ids)
            .filter(freshness_filter)
            .order_by(F('poiskkino_updated_at').asc(nulls_first=True), 'id')
            .values_list('id', flat=True)[:selection_limit]
        )
        kp_ids = [reverse_kp_mapping[show_id] for show_id in selected_ids]

        logging.info(
            'Poiskkino refresh selection: %s shows with a KinoPoisk ID, '
            'cutoff=%s, request budget=%s.',
            len(selected_ids),
            stale_cutoff.isoformat(),
            FREE_DAILY_REQUEST_LIMIT,
        )

        if not kp_ids:
            logging.info('No Poiskkino records are older than three days.')
            return

        client = PoiskkinoClient()
        pending_items = []
        pending_kp_ids = []
        total_processed = 0

        def flush_batch():
            nonlocal total_processed
            if not pending_items and not pending_kp_ids:
                return

            # Keep only one small API window in memory, even when the daily
            # request budget selects tens of thousands of shows.
            unique_items = {
                item['id']: item
                for item in pending_items
                if isinstance(item, dict) and item.get('id')
            }
            checked_show_ids = {
                kp_mapping[kp_id] for kp_id in pending_kp_ids if kp_id in kp_mapping
            }
            response_show_ids = {
                kp_mapping[kp_id]
                for kp_id in unique_items
                if kp_id in kp_mapping
            }
            checked_without_response = checked_show_ids - response_show_ids

            # Resolve only conflicting titles before opening the write transaction.
            refresh_linked_tmdb_director_evidence({
                kp_mapping[kp_id]: item for kp_id, item in unique_items.items() if kp_id in kp_mapping
            })

            def persist_batch():
                with transaction.atomic():
                    if checked_without_response:
                        Show.objects.filter(id__in=checked_without_response).update(
                            kinopoisk_rating_available=False,
                            kinopoisk_rating=None,
                            kinopoisk_votes=None,
                            poiskkino_updated_at=now,
                        )
                    if unique_items:
                        self._process_batch(list(unique_items.values()), kp_mapping, now)
                        from app.services.series_reconciliation import reconcile_series_source_id
                        from shared.constants import SERIES_TYPES

                        items_by_show = {
                            kp_mapping[k]: item for k, item in unique_items.items() if k in kp_mapping
                        }
                        for show in Show.objects.filter(
                            pk__in=items_by_show, type__in=SERIES_TYPES, kinopub_id__isnull=False,
                        ):
                            reconcile_series_source_id(show, items_by_show[show.pk])
                        transaction.on_commit(invalidate_duplicate_photo_urls_cache)

            self._with_deadlock_retry(persist_batch, 'saving a Poiskkino batch')
            total_processed += len(unique_items)
            logging.info(
                'Saved batch; synchronized %s unique Poiskkino records so far.',
                total_processed,
            )
            pending_items.clear()
            pending_kp_ids.clear()

        def receive_batch(items, checked_kp_ids):
            pending_items.extend(items)
            pending_kp_ids.extend(checked_kp_ids)
            if len(pending_kp_ids) >= 1000:
                flush_batch()

        result = client.fetch_ratings_by_ids(
            kp_ids,
            max_requests=FREE_DAILY_REQUEST_LIMIT,
            on_batch=receive_batch,
        )
        # Preserve compatibility with clients that return a collected result
        # instead of invoking the streaming callback.
        if result.data and not pending_items and not pending_kp_ids:
            pending_items.extend(result.data)
            pending_kp_ids.extend(result.checked_values)
        flush_batch()

        logging.info(
            'Poiskkino checked %s/%s IDs in %s requests; completed=%s.',
            len(result.checked_values),
            len(kp_ids),
            result.requests_made,
            result.completed,
        )

        if not result.checked_values:
            logging.info('Poiskkino returned no records for the selected IDs.')
            return
        logging.info('Successfully synchronized %s Poiskkino records.', total_processed)

    def _process_batch(self, batch_data, kp_mapping, now):
        data_map = {}
        for item in batch_data:
            kp_id = item.get('id')
            show_id = kp_mapping.get(kp_id)
            if show_id:
                data_map[show_id] = item

        if not data_map:
            return

        # Keep lock acquisition and write order deterministic across workers.
        # This substantially reduces the chance of two bulk updates waiting on
        # the same app_show rows in opposite orders.
        show_ids = sorted(data_map)
        existing_shows = (
            Show.objects.filter(id__in=show_ids).order_by('id').in_bulk(field_name='id')
        )

        all_genre_names = {
            genre_data['name']
            for item in data_map.values()
            for genre_data in self._object_list(item, 'genres')
            if genre_data.get('name')
        }
        all_country_names = {
            normalize_country_name(country_data['name'])
            for item in data_map.values()
            for country_data in self._object_list(item, 'countries')
            if country_data.get('name')
        }
        all_person_names = {
            person_data['name']
            for item in data_map.values()
            for person_data in self._object_list(item, 'persons')
            if person_data.get('name')
        }
        normalized_person_names = {
            normalize_person_name(name)
            for name in all_person_names
            if normalize_person_name(name)
        }
        person_ids = {
            person_id
            for item in data_map.values()
            for person_data in self._object_list(item, 'persons')
            if (person_id := self._coerce_person_id(person_data.get('id'))) is not None
        }
        person_photos = {
            photo
            for item in data_map.values()
            for person_data in self._object_list(item, 'persons')
            if (photo := self._usable_person_photo(person_data.get('photo'))) is not None
        }

        existing_genres = {
            genre.name: genre for genre in Genre.objects.filter(name__in=all_genre_names)
        }
        existing_countries = {
            country.name: country for country in Country.objects.filter(name__in=all_country_names)
        }
        persons_by_name = {}
        existing_by_name = Person.objects.filter(
            master_person__isnull=True, kinopoisk_person_id__isnull=True, tmdb_id__isnull=True,
        ).filter(Q(kp_photo_url__isnull=True) | Q(kp_photo_url='')).annotate(
            normalized_name=_normalized_field('name')
        ).filter(normalized_name__in=normalized_person_names).order_by(
            F('master_person_id').asc(nulls_first=True), 'id'
        )
        for person in existing_by_name:
            name = normalize_person_name(person.name)
            # Ambiguous source-less names cannot identify an existing person.
            persons_by_name[name] = None if name in persons_by_name else person
        persons_by_kp_id = {}
        if person_ids:
            # The source ID is the primary identity.  Existing duplicate rows
            # are allowed by policy, so choose a canonical row deterministically
            # when more than one local row already has the same source ID.
            existing_by_kp_id = Person.objects.filter(
                kinopoisk_person_id__in=person_ids
            ).order_by(F('master_person_id').asc(nulls_first=True), 'id')
            for person in existing_by_kp_id:
                persons_by_kp_id.setdefault(person.kinopoisk_person_id, person)

        # The Poiskkino KP photo is a stable identity in this catalog. Keep
        # the first canonical row for each photo so a new source ID cannot
        # create another root Person for the same person.
        persons_by_photo = {}
        existing_by_photo = list(Person.objects.filter(
            master_person__isnull=True, kp_photo_url__in=person_photos
        ).order_by('id'))
        # An old group can already contain conflicting TMDB identities.
        # Do not attach another source identity to an unresolved group.
        photo_tmdb_ids = {}
        root_photos = {person.id: person.kp_photo_url for person in existing_by_photo}
        for person in existing_by_photo:
            if person.tmdb_id is not None:
                photo_tmdb_ids.setdefault(person.kp_photo_url, set()).add(person.tmdb_id)
        for root_id, tmdb_id in Person.objects.filter(
            master_person_id__in=root_photos, tmdb_id__isnull=False
        ).values_list('master_person_id', 'tmdb_id'):
            photo_tmdb_ids.setdefault(root_photos[root_id], set()).add(tmdb_id)
        for person in existing_by_photo:
            if len(photo_tmdb_ids.get(person.kp_photo_url, ())) > 1:
                continue
            persons_by_photo.setdefault(person.kp_photo_url, person)

        new_genres = [Genre(name=name) for name in all_genre_names if name not in existing_genres]
        if new_genres:
            existing_genres.update(
                {
                    genre.name: genre
                    for genre in Genre.objects.bulk_create(new_genres, batch_size=500)
                }
            )

        new_countries = [
            Country(name=name) for name in all_country_names if name not in existing_countries
        ]
        if new_countries:
            existing_countries.update(
                {
                    country.name: country
                    for country in Country.objects.bulk_create(new_countries, batch_size=500)
                }
            )

        # Resolve every source person before creating anything.  This keeps a
        # single local row for one KP ID even when a batch contains name
        # variants for that person.
        pending_people = {}
        pending_roots = {}
        pending_aliases = {}
        pending_roots_by_photo = {}
        resolved_persons = {}
        for show_id in show_ids:
            for person_index, person_data in enumerate(
                self._object_list(data_map[show_id], 'persons')
            ):
                person_name = person_data.get('name')
                if not person_name:
                    continue

                normalized_name = normalize_person_name(person_name)
                source_person_id = self._coerce_person_id(person_data.get('id'))
                source_photo = self._usable_person_photo(person_data.get('photo'))
                person = (
                    persons_by_kp_id.get(source_person_id)
                    if source_person_id is not None
                    else None
                )

                pending_key = (
                    ('kp', source_person_id)
                    if source_person_id is not None
                    else ('photo', source_photo)
                    if source_photo
                    else ('name', show_id, normalized_name)
                )

                # The exact KP photo is the identity fallback for this
                # catalog. When a source ID is new, preserve it on an alias
                # row linked to the existing canonical Person instead of
                # creating another root row.
                if person is None and source_photo:
                    canonical = persons_by_photo.get(source_photo) or pending_roots_by_photo.get(
                        source_photo
                    )
                    if canonical is not None:
                        if (
                            source_person_id is None
                            or canonical.kinopoisk_person_id == source_person_id
                        ):
                            person = canonical
                        else:
                            person = pending_people.get(pending_key)
                            if person is None:
                                person = Person(
                                    name=person_name,
                                    kinopoisk_person_id=source_person_id,
                                    kp_photo_url=source_photo,
                                    master_person=canonical,
                                )
                                pending_people[pending_key] = person
                                pending_aliases[pending_key] = person

                # Name fallback is safe only when the source omitted both
                # identity signals.
                if person is None and source_person_id is None and not source_photo:
                    person = persons_by_name.get(normalized_name)

                if person is None:
                    person = pending_people.get(pending_key)
                if person is None:
                    person = Person(
                        name=person_name,
                        kinopoisk_person_id=source_person_id,
                        kp_photo_url=source_photo,
                    )
                    pending_people[pending_key] = person
                    pending_roots[pending_key] = person
                    if source_photo:
                        pending_roots_by_photo.setdefault(source_photo, person)

                if source_person_id is not None:
                    persons_by_kp_id.setdefault(source_person_id, person)
                resolved_persons[(show_id, person_index)] = person

        if pending_roots:
            Person.objects.bulk_create(list(pending_roots.values()), batch_size=500)
        if pending_aliases:
            Person.objects.bulk_create(list(pending_aliases.values()), batch_size=500)
        for person in pending_people.values():
            if person.kinopoisk_person_id is not None:
                persons_by_kp_id.setdefault(person.kinopoisk_person_id, person)

        shows_to_update = []
        shows_with_source_status = []
        ext_ratings_to_update = []
        posters_to_update = []
        crew_objects = []
        persons_to_update = {}

        for show_id in show_ids:
            item = data_map[show_id]
            show = existing_shows.get(show_id)
            if not show:
                continue

            rating_data = item.get('rating') or {}
            votes_data = item.get('votes') or {}
            updated_fields = []
            kp_rating = self._published_kp_rating(rating_data.get('kp'))

            # This source response is the fresh result for this show. Persist
            # freshness alongside the other Show fields in the same batch
            # update instead of issuing a second UPDATE over all checked IDs.
            show.poiskkino_updated_at = now
            updated_fields.append('poiskkino_updated_at')

            if kp_id := item.get('id'):
                kp_url = f'https://www.kinopoisk.ru/film/{kp_id}/'
                if not show.kinopoisk_url:
                    show.kinopoisk_url = kp_url
                    updated_fields.append('kinopoisk_url')

            show.kinopoisk_rating = kp_rating
            show.kinopoisk_rating_available = kp_rating is not None
            show.kinopoisk_votes = votes_data.get('kp')
            updated_fields.extend(
                ['kinopoisk_rating', 'kinopoisk_rating_available', 'kinopoisk_votes']
            )
            if item.get('year') is not None:
                show.year = item['year']
                updated_fields.append('year')
            if item.get('description'):
                show.plot = item['description']
                updated_fields.append('plot')
            raw_status = item.get('status')
            if raw_status:
                mapped_status = SHOW_STATUS_MAPPING.get(raw_status, raw_status)
                # An UNKNOWN/empty source value must not erase a status that
                # was already learned from KinoPub or another trusted source.
                if mapped_status:
                    show.status = mapped_status
                    updated_fields.append('status')
                    shows_with_source_status.append(show)

            if updated_fields:
                shows_to_update.append(show)

            # IMDb fields are intentionally omitted: IMDb owns them now.
            ext_ratings_to_update.append(
                ExternalRating(
                    show_id=show_id,
                    kp=kp_rating,
                    imdb=show.imdb_rating,
                    tmdb=rating_data.get('tmdb'),
                    film_critics=rating_data.get('filmCritics'),
                    russian_film_critics=rating_data.get('russianFilmCritics'),
                    await_rating=rating_data.get('await'),
                    updated_at=now,
                )
            )

            poster_url = self._extract_poster_url(item.get('poster'))
            if poster_url:
                posters_to_update.append(
                    ShowPoster(
                        show_id=show_id,
                        source=ShowPoster.SOURCE_KINOPOISK,
                        variant='main',
                        external_id=kp_id,
                        url=poster_url,
                    )
                )

            for genre_data in self._object_list(item, 'genres'):
                genre = existing_genres.get(genre_data.get('name'))
                if genre:
                    show.genres.add(genre)

            for country_data in self._object_list(item, 'countries'):
                country_name = normalize_country_name(country_data.get('name', ''))
                country = existing_countries.get(country_name)
                if country:
                    show.countries.add(country)

            for person_index, person_data in enumerate(self._object_list(item, 'persons')):
                person_name = person_data.get('name')
                person = resolved_persons.get((show_id, person_index))
                if not person_name or not person:
                    continue

                needs_update = False
                normalized_name = normalize_person_name(person_name)
                source_person_id = self._coerce_person_id(person_data.get('id'))
                if source_person_id is not None and person.kinopoisk_person_id is None:
                    person.kinopoisk_person_id = source_person_id
                    needs_update = True

                if person_data.get('enName') and person.en_name != person_data['enName']:
                    person.en_name = person_data['enName']
                    needs_update = True

                photo = self._usable_person_photo(person_data.get('photo'))
                if photo and person.kp_photo_url != photo:
                    person.kp_photo_url = photo
                    needs_update = True

                if needs_update:
                    persons_to_update[person.id] = person

                crew_objects.append(
                    ShowCrew(
                        show_id=show_id,
                        person_id=person.id,
                        canonical_person_id=person.master_person_id or person.id,
                        profession=person_data.get('profession'),
                        en_profession=person_data.get('enProfession'),
                    )
                )

        if shows_to_update:
            Show.objects.bulk_update(
                shows_to_update,
                [
                    'kinopoisk_url',
                    'kinopoisk_rating',
                    'kinopoisk_votes',
                    'kinopoisk_rating_available',
                    'poiskkino_updated_at',
                    'year',
                    'plot',
                ],
                batch_size=500,
            )

        # ``existing_shows`` is read before the rest of this batch is prepared.
        # Do not include its stale status value in a later bulk update when
        # Poiskkino omitted the field: a KinoPub details refresh may have
        # populated it in the meantime.
        if shows_with_source_status:
            Show.objects.bulk_update(
                shows_with_source_status,
                ['status'],
                batch_size=500,
            )

        if crew_objects:
            ShowCrew.objects.bulk_create(crew_objects, ignore_conflicts=True, batch_size=2000)
            from app.services.director_credit_dedup import deduplicate_director_credits
            from shared.constants import DIRECTOR_ROLES

            deduplicate_director_credits(
                row.show_id for row in crew_objects
                if row.profession in DIRECTOR_ROLES or row.en_profession in DIRECTOR_ROLES
            )

        if ext_ratings_to_update:
            ExternalRating.objects.bulk_create(
                ext_ratings_to_update,
                update_conflicts=True,
                unique_fields=['show_id'],
                update_fields=[
                    'kp',
                    'tmdb',
                    'film_critics',
                    'russian_film_critics',
                    'await_rating',
                    'updated_at',
                ],
                batch_size=500,
            )

        if posters_to_update:
            self._save_posters(posters_to_update, now)

        if persons_to_update:
            for person in persons_to_update.values():
                if not person.master_person_id:
                    person.auto_resolve_kp_duplicate()
            Person.objects.bulk_update(
                persons_to_update.values(),
                ['en_name', 'kp_photo_url', 'kinopoisk_person_id', 'master_person'],
                batch_size=500,
            )

        # Reconcile KP-only conflicts using the movie responses already fetched.
        for conflict in reconcile_source_director_conflicts(data_map):
            logging.warning(
                'Reconciled director credit: %s, poiskkino_movie_id=%s',
                conflict, data_map[conflict['show_id']].get('id'),
            )

        logging.info('Successfully synchronized %s shows.', len(shows_to_update))

    @staticmethod
    def _save_posters(posters, now):
        """Save KP posters without letting an identity collision abort ratings."""
        if not posters:
            return

        show_ids = {poster.show_id for poster in posters}
        external_ids = {
            poster.external_id for poster in posters if poster.external_id is not None
        }
        existing = ShowPoster.objects.filter(source=ShowPoster.SOURCE_KINOPOISK).filter(
            Q(show_id__in=show_ids, variant='main') | Q(external_id__in=external_ids)
        )
        existing_by_variant = {(poster.show_id, poster.variant): poster for poster in existing}
        existing_by_external_id = {
            poster.external_id: poster
            for poster in existing
            if poster.external_id is not None
        }

        updates = []
        creates = []
        reserved_external_ids = set(existing_by_external_id)
        skipped = 0

        for poster in posters:
            current = existing_by_variant.get((poster.show_id, poster.variant))
            owner = existing_by_external_id.get(poster.external_id)

            # Keep the existing source identity. A poster collision must not
            # abort saving ratings and the rest of the Poiskkino payload.
            if owner is not None and owner.pk != getattr(current, 'pk', None):
                skipped += 1
                logging.warning(
                    'Skipping conflicting Kinopoisk poster: show=%s external_id=%s '
                    'already belongs to show=%s.',
                    poster.show_id,
                    poster.external_id,
                    owner.show_id,
                )
                continue

            if current is not None:
                current.external_id = poster.external_id
                current.url = poster.url
                current.updated_at = now
                updates.append(current)
                existing_by_external_id[poster.external_id] = current
                continue

            # Two records in one response can carry the same source ID. Keep
            # the first deterministic owner and avoid a batch conflict.
            if poster.external_id in reserved_external_ids:
                skipped += 1
                logging.warning(
                    'Skipping duplicate Kinopoisk poster in batch: show=%s external_id=%s.',
                    poster.show_id,
                    poster.external_id,
                )
                continue

            creates.append(poster)
            reserved_external_ids.add(poster.external_id)

        if updates:
            ShowPoster.objects.bulk_update(
                updates,
                ['external_id', 'url', 'updated_at'],
                batch_size=500,
            )
        if creates:
            ShowPoster.objects.bulk_create(creates, batch_size=500)
        if skipped:
            logging.warning('Skipped %s conflicting Kinopoisk poster writes.', skipped)

    @staticmethod
    def _extract_poster_url(value):
        if isinstance(value, str):
            return value.strip() or None
        if isinstance(value, dict):
            for key in ('url', 'original', 'big', 'medium', 'preview', 'src'):
                result = Command._extract_poster_url(value.get(key))
                if result:
                    return result
        return None
