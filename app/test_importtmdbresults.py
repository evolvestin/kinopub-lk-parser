from django.test import TestCase

from app.management.commands.importtmdbresults import Command
from app.models import Country, Genre, Person, Show, ShowCrew, ShowDuration
from app.utils import normalize_country_name


class ImportTmdbResultsTests(TestCase):
    def test_credit_import_does_not_claim_kp_person_by_shared_title(self):
        show = self._show()
        kp = Person.objects.create(name='Alex Person', en_name='Alex Person', kinopoisk_person_id=123)
        ShowCrew.objects.create(show=show, person=kp, profession='Actor')
        Command._apply_credits([self._record(show)], batch_size=100, now=None)
        kp.refresh_from_db()
        self.assertIsNone(kp.tmdb_id)
        tmdb = Person.objects.get(tmdb_id=555)
        self.assertNotEqual(kp.id, tmdb.id)
        self.assertIsNone(tmdb.master_person_id)

    def _show(self, **fields):
        return Show.objects.create(
            imdb_id='tt1234567',
            imdb_url='https://www.imdb.com/title/tt1234567/',
            title='Before',
            original_title='Before',
            type='Movie',
            **fields,
        )

    def _record(self, show):
        return {
            'show_id': show.id,
            'source_imdb_id': 'tt1234567',
            'resolved_tmdb_id': 321,
            'media_type': 'movie',
            'status': 'found',
            'details': {
                'id': 321,
                'title': 'After',
                'original_title': 'After Original',
                'release_date': '2024-04-05',
                'overview': 'A documentary plot.',
                'poster_path': '/poster.jpg',
                'status': 'Released',
                'runtime': 100,
                'genres': [{'name': 'Documentary'}],
                'production_countries': [{'name': 'United States'}],
                'external_ids': {'imdb_id': 'tt1234567'},
                'credits': {
                    'cast': [
                        {
                            'id': 555,
                            'name': 'Alex Person',
                            'original_name': 'Alex Person',
                            'profile_path': '/alex.jpg',
                            'character': 'Self',
                        }
                    ],
                    'crew': [
                        {
                            'id': 556,
                            'name': 'Jane Director',
                            'original_name': 'Jane Director',
                            'job': 'Director',
                            'department': 'Directing',
                        }
                    ],
                },
            },
        }

    def test_applies_metadata_relations_credits_and_duration_idempotently(self):
        show = self._show()
        record = self._record(show)
        command = Command()

        command._apply_chunk([record], batch_size=100, dry_run=False)
        command._apply_chunk([record], batch_size=100, dry_run=False)

        show.refresh_from_db()
        self.assertEqual(show.tmdb_id, 321)
        self.assertEqual(show.title, 'After')
        self.assertEqual(show.original_title, 'After Original')
        self.assertEqual(show.year, 2024)
        self.assertEqual(show.plot, 'A documentary plot.')
        self.assertEqual(show.tmdb_poster_path, '/poster.jpg')
        self.assertEqual(show.status, 'Finished')
        self.assertIsNotNone(show.tmdb_enrichment_checked_at)
        self.assertEqual(list(show.genres.values_list('name', flat=True)), ['Documentary'])
        self.assertEqual(
            list(show.countries.values_list('name', flat=True)),
            [normalize_country_name('United States')],
        )
        self.assertEqual(ShowCrew.objects.filter(show=show).count(), 2)
        self.assertEqual(Person.objects.filter(tmdb_id__in=[555, 556]).count(), 2)
        self.assertEqual(ShowDuration.objects.filter(show=show).count(), 1)
        self.assertEqual(ShowDuration.objects.get(show=show).duration_seconds, 6000)
        self.assertEqual(Genre.objects.filter(name='Documentary').count(), 1)
        normalized_country = normalize_country_name('United States')
        self.assertEqual(Country.objects.filter(name=normalized_country).count(), 1)

    def test_skip_credits_preserves_title_metadata_import(self):
        show = self._show()

        Command()._apply_chunk(
            [self._record(show)],
            batch_size=100,
            dry_run=False,
            skip_credits=True,
        )

        show.refresh_from_db()
        self.assertEqual(show.title, 'After')
        self.assertEqual(show.tmdb_poster_path, '/poster.jpg')
        self.assertEqual(ShowCrew.objects.filter(show=show).count(), 0)
        self.assertEqual(Person.objects.filter(tmdb_id__in=[555, 556]).count(), 0)

    def test_tmdb_id_conflict_keeps_existing_owner_and_marks_result_checked(self):
        Show.objects.create(tmdb_id=321, imdb_id='tt7654321', title='Other', type='Movie')
        show = self._show()

        Command()._apply_chunk([self._record(show)], batch_size=100, dry_run=False)

        show.refresh_from_db()
        self.assertIsNone(show.tmdb_id)
        self.assertEqual(show.title, 'After')
        self.assertIsNotNone(show.tmdb_enrichment_checked_at)

    def test_same_numeric_tmdb_id_can_belong_to_movie_and_series(self):
        movie = Show.objects.create(
            tmdb_id=321,
            imdb_id='tt7654321',
            title='Movie title',
            original_title='Movie title',
            type='Movie',
        )
        show = self._show()
        record = self._record(show)
        record['media_type'] = 'tv'
        record['details']['name'] = record['details'].pop('title')
        record['details']['original_name'] = record['details'].pop('original_title')
        record['details']['first_air_date'] = record['details'].pop('release_date')
        record['details']['title'] = None
        record['details']['original_title'] = None

        Command()._apply_chunk([record], batch_size=100, dry_run=False)

        movie.refresh_from_db()
        show.refresh_from_db()
        self.assertEqual(movie.tmdb_id, 321)
        self.assertEqual(movie.type, 'Movie')
        self.assertEqual(show.tmdb_id, 321)
        self.assertEqual(show.type, 'Series')
        self.assertEqual(Show.objects.filter(tmdb_id=321).count(), 2)
