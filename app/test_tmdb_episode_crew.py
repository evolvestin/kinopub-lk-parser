from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import TestCase, SimpleTestCase
from django.core.management import call_command

from app.models import Person, SeriesParticipation, SeriesParticipationScan, Show
from app.services.series_participation import replace_series_participation
from app.services.tmdb_episode_crew import (
    aggregate_job_counts, ambiguous_crew_bounds, count_episode_crew, fetch_episode_crew,
)


class EpisodeCrewTests(SimpleTestCase):
    def test_missing_aggregate_is_unavailable(self):
        from unittest.mock import Mock
        client = Mock()
        client.get_series_aggregate_credits.return_value = None
        self.assertIsNone(fetch_episode_crew(client, 1))
        client.get_series_title_evidence.assert_not_called()

    def test_malformed_season_is_unavailable(self):
        from unittest.mock import Mock
        client = Mock()
        client.get_series_aggregate_credits.return_value = {'crew': [{'id': 1, 'jobs': [
            {'job': 'Writer', 'episode_count': 2}, {'job': 'Screenplay', 'episode_count': 2},
        ]}]}
        client.get_series_title_evidence.return_value = {'seasons': [None]}
        self.assertIsNone(fetch_episode_crew(client, 1))

    def test_overlapping_jobs_count_each_episode_once(self):
        aggregate = {'crew': [{'id': 1, 'total_episode_count': 5, 'jobs': [
            {'job': 'Writer', 'episode_count': 3}, {'job': 'Screenplay', 'episode_count': 3},
        ]}]}
        bounds = ambiguous_crew_bounds(aggregate)
        self.assertEqual(bounds, {(1, 'writer'): (3, 6)})
        episodes = [
            {'id': i, 'season_number': 1, 'crew': [
                {'id': 1, 'job': 'Writer'}, {'id': 1, 'job': 'Screenplay'},
            ]} for i in range(1, 5)
        ]
        self.assertEqual(count_episode_crew([(1, 4, {'episodes': episodes})], bounds), {(1, 'writer'): 4})
        self.assertIsNone(count_episode_crew([(1, 5, {'episodes': episodes})], bounds))
        self.assertIsNone(count_episode_crew([(1, 4, {'episodes': episodes[:3] + episodes[:1]})], bounds))

    def test_inconsistent_counts_are_not_used(self):
        episodes = [{'id': 1, 'season_number': 1, 'crew': [{'id': 1, 'job': 'Director'}]}]
        self.assertEqual(count_episode_crew([(1, 1, {'episodes': episodes})], {(1, 'director'): (2, 3)}), {})
        self.assertIsNone(count_episode_crew([(1, 1, {'episodes': [{'id': 1, 'season_number': 1}]})], {}))

    def test_missing_crew_requires_all_aggregate_jobs_to_be_accounted_for(self):
        aggregate = {'crew': [{'id': 1, 'jobs': [
            {'job': 'Writer', 'episode_count': 2}, {'job': 'Screenplay', 'episode_count': 2},
        ]}]}
        bounds = ambiguous_crew_bounds(aggregate)
        episodes = [
            {'id': 1, 'season_number': 1, 'crew': [{'id': 1, 'job': 'Writer'}, {'id': 1, 'job': 'Screenplay'}]},
            {'id': 2, 'season_number': 1, 'crew': [{'id': 1, 'job': 'Writer'}]},
            {'id': 3, 'season_number': 1, 'crew': [{'id': 1, 'job': 'Screenplay'}]},
            {'id': 4, 'season_number': 1, 'crew': []},
        ]
        seasons = [(1, 4, {'episodes': episodes})]
        self.assertEqual(count_episode_crew(seasons, bounds, aggregate_job_counts(aggregate, bounds)),
                         {(1, 'writer'): 3})
        episodes[2]['crew'] = []
        self.assertIsNone(count_episode_crew(seasons, bounds, aggregate_job_counts(aggregate, bounds)))

    def test_fetch_checks_all_seasons(self):
        from unittest.mock import Mock
        client = Mock()
        client.get_series_aggregate_credits.return_value = {'crew': [{'id': 1, 'jobs': [
            {'job': 'Writer', 'episode_count': 1}, {'job': 'Screenplay', 'episode_count': 1},
        ]}]}
        client.get_series_title_evidence.return_value = {'seasons': [
            {'season_number': 1, 'episode_count': 1}, {'season_number': 2, 'episode_count': 1},
        ]}
        client.get_series_season.side_effect = [
            {'episodes': [{'id': n, 'season_number': n, 'crew': [{'id': 1, 'job': 'Writer'}]}]}
            for n in (1, 2)
        ]
        self.assertEqual(fetch_episode_crew(client, 1399), [(1, 'writer', 2)])
        self.assertEqual(client.get_series_season.call_count, 2)


class EpisodeCrewRepairTests(TestCase):
    @patch('app.management.commands.repair_series_episode_crew.fetch_episode_crew', return_value=[(123, 'writer', 4)])
    def test_repair_preserves_original_source(self, fetch):
        from app.management.commands.repair_series_episode_crew import repair_batch
        show = Show.objects.create(title='Series', type='Series', tmdb_id=1)
        person = Person.objects.create(name='Writer', tmdb_id=123)
        replace_series_participation(show, 'tmdb', [(person.pk, 'writer', None)])
        self.assertEqual(repair_batch(apply=False)['resolved'], 1)
        self.assertFalse(SeriesParticipation.objects.filter(source='tmdb_episode').exists())
        self.assertEqual(repair_batch(apply=True)['resolved'], 1)
        self.assertEqual(SeriesParticipation.objects.get(source='tmdb_episode').episode_count, 4)
        self.assertEqual(repair_batch(apply=True)['checked'], 0)
        replace_series_participation(show, 'tmdb', [(person.pk, 'writer', 5)])
        self.assertFalse(SeriesParticipation.objects.filter(source='tmdb_episode').exists())
        self.assertFalse(SeriesParticipationScan.objects.filter(source='tmdb_episode').exists())

    def test_episode_source_archive_round_trip(self):
        show = Show.objects.create(title='Series', type='Series', tmdb_id=1)
        person = Person.objects.create(name='Writer', tmdb_id=123)
        replace_series_participation(show, 'tmdb', [(person.pk, 'writer', None)])
        replace_series_participation(show, 'tmdb_episode', [(person.pk, 'writer', 4)])
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / 'episodes.gz')
            call_command('export_series_participation', file=path, source='tmdb_episode')
            SeriesParticipation.objects.filter(source='tmdb_episode').delete()
            SeriesParticipationScan.objects.filter(source='tmdb_episode').delete()
            call_command('import_series_participation', file=path, source='tmdb_episode', apply=True)
        self.assertEqual(SeriesParticipation.objects.get(source='tmdb_episode').episode_count, 4)
        self.assertIsNone(SeriesParticipation.objects.get(source='tmdb').episode_count)
