from unittest.mock import Mock, patch
from datetime import timedelta

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from app.models import Person, SeriesParticipation, SeriesParticipationScan, Show, ShowCrew
from app.services.series_participation import store_tmdb_series_participation
from app.services.tmdb_incremental_crew import refresh_episode_evidence


def aggregate(writer=2, screenplay=2, total=3):
    return {'cast': [], 'crew': [{'id': 1, 'name': 'Writer', 'total_episode_count': total,
        'jobs': [{'job': 'Writer', 'episode_count': writer},
                 {'job': 'Screenplay', 'episode_count': screenplay}]}]}


def episode(season, number, jobs):
    return {'id': season * 100 + number, 'season_number': season, 'episode_number': number,
            'crew': [{'id': 1, 'job': job} for job in jobs]}


class IncrementalCrewTests(SimpleTestCase):
    def test_reuses_unchanged_seasons_and_fetches_only_appended_episodes(self):
        client = Mock()
        client.get_series_title_evidence.return_value = {'seasons': [{'season_number': 1, 'episode_count': 3}]}
        client.get_series_season.return_value = {'episodes': [
            episode(1, 1, ['Writer']), episode(1, 2, ['Writer', 'Screenplay']),
            episode(1, 3, ['Screenplay'])]}
        entries, state = refresh_episode_evidence(client, 10, aggregate())
        self.assertEqual(entries, [(1, 'writer', 3)])
        client.reset_mock()
        self.assertEqual(refresh_episode_evidence(client, 10, aggregate(), state)[0], entries)
        client.get_series_title_evidence.assert_not_called()
        client.get_series_title_evidence.return_value = {'seasons': [
            {'season_number': 1, 'episode_count': 4}, {'season_number': 2, 'episode_count': 1}]}
        client.get_series_episode.return_value = episode(1, 4, ['Writer'])
        client.get_series_season.return_value = {'episodes': [episode(2, 1, ['Screenplay'])]}
        entries, _ = refresh_episode_evidence(client, 10, aggregate(3, 3, 5), state)
        self.assertEqual(entries, [(1, 'writer', 5)])
        client.get_series_episode.assert_called_once_with(10, 1, 4)
        client.get_series_season.assert_called_once_with(10, 2)

    def test_changed_old_credits_are_rechecked(self):
        client = Mock()
        client.get_series_title_evidence.return_value = {'seasons': [{'season_number': 1, 'episode_count': 3}]}
        client.get_series_season.return_value = {'episodes': [
            episode(1, 1, ['Writer']), episode(1, 2, ['Writer', 'Screenplay']),
            episode(1, 3, ['Screenplay'])]}
        _, state = refresh_episode_evidence(client, 10, aggregate())
        client.reset_mock()
        client.get_series_season.return_value = {'episodes': [
            episode(1, 1, ['Writer']), episode(1, 2, ['Writer', 'Screenplay']),
            episode(1, 3, ['Writer', 'Screenplay'])]}
        entries, _ = refresh_episode_evidence(client, 10, aggregate(3, 2, 4), state)
        self.assertEqual(entries, [(1, 'writer', 3)])
        client.get_series_season.assert_called_once_with(10, 1)


class CreditFingerprintTests(TestCase):
    def test_identical_refresh_preserves_derived_counts(self):
        show = Show.objects.create(title='Series', type='Series', tmdb_id=10)
        store_tmdb_series_participation(show, aggregate())
        person = Person.objects.get(tmdb_id=1)
        SeriesParticipation.objects.create(show=show, person=person, source='tmdb_episode',
                                           role='writer', episode_count=3)
        SeriesParticipationScan.objects.create(show=show, source='tmdb_episode', episode_data={'saved': True})
        payload = aggregate()
        payload['crew'][0]['jobs'].reverse()
        store_tmdb_series_participation(show, payload)
        self.assertEqual(SeriesParticipation.objects.get(source='tmdb_episode').episode_count, 3)
        self.assertEqual(SeriesParticipationScan.objects.get(source='tmdb_episode').episode_data, {'saved': True})

    @patch('app.services.tmdb_series_participation.cache')
    @patch('app.services.tmdb_series_participation.TMDBClient')
    def test_finished_series_is_not_polled_and_unchanged_active_series_keeps_evidence(self, client, cache):
        from app.services.tmdb_series_participation import sync_tmdb_series_participation
        cache.add.return_value = True
        cache.get.return_value = None
        person = Person.objects.create(name='Writer', tmdb_id=1)
        shows = []
        for status in ('Finished', 'Ongoing'):
            show = Show.objects.create(title=status, type='Series', status=status, tmdb_id=len(shows) + 10)
            ShowCrew.objects.create(show=show, person=person, profession='Writer')
            store_tmdb_series_participation(show, aggregate())
            SeriesParticipationScan.objects.filter(show=show, source='tmdb').update(
                fetched_at=timezone.now() - timedelta(days=31))
            SeriesParticipationScan.objects.create(show=show, source='tmdb_episode', episode_data={'saved': True})
            shows.append(show)
        client.return_value.get_series_aggregate_credits.return_value = aggregate()
        result = sync_tmdb_series_participation(limit=10, workers=1)
        self.assertEqual(result['stored'], 1)
        client.return_value.get_series_aggregate_credits.assert_called_once_with(11)
        client.return_value.get_series_season.assert_not_called()
        self.assertEqual(SeriesParticipationScan.objects.filter(source='tmdb_episode').count(), 2)
