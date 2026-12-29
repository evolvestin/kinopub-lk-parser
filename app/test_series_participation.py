from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase
from django.db.models import Value, IntegerField

from app.models import (
    Person, Show, ShowCrew, SeriesParticipation, SeriesParticipationScan, SeriesPersonIdentity, SeriesTmdbLink,
    ViewHistory,
)
from app.services.person_episode_participation import (
    global_episode_participation, person_episode_participation, show_episode_participation,
)
from app.services.series_participation import replace_series_participation, store_tmdb_series_participation
from app.services.tmdb_series_participation import sync_tmdb_series_participation
from app.services.show_merge import merge_show_records
from app.services.show_identity import get_show_by_kinopub_id


class SeriesParticipationTests(TestCase):
    def setUp(self):
        self.show = Show.objects.create(title='Game of Thrones', type='Series', tmdb_id=1399)
        self.actor = Person.objects.create(name='Bella Ramsey', tmdb_id=100)
        self.director = Person.objects.create(name='Director', tmdb_id=101)
        ShowCrew.objects.create(show=self.show, person=self.actor, profession='Actor')

    def test_aggregate_counts_are_per_role_not_series_length(self):
        payload = {
            'cast': [{'id': 100, 'name': 'Bella Ramsey', 'total_episode_count': 9}],
            'crew': [{'id': 101, 'name': 'Director', 'total_episode_count': 4,
                      'jobs': [{'job': 'Director', 'episode_count': 2},
                               {'job': 'Screenplay', 'episode_count': 3}]}],
        }
        self.assertTrue(store_tmdb_series_participation(self.show, payload))
        result = person_episode_participation([self.actor.pk, self.director.pk])
        self.assertEqual(result['by_show'][self.show.pk], {'actor': 9, 'director': 2, 'writer': 3})
        self.assertEqual(global_episode_participation()['actor'][0]['episodes'], 9)
        self.assertEqual(len(show_episode_participation(self.show.pk)), 3)

    def test_sources_are_not_added_and_unknown_is_not_inferred(self):
        replace_series_participation(self.show, 'tmdb', [(self.actor.pk, 'actor', 9)])
        replace_series_participation(self.show, 'other', [(self.actor.pk, 'actor', 12),
                                                          (self.director.pk, 'director', None)])
        self.assertEqual(person_episode_participation([self.actor.pk, self.director.pk])['by_role'], {'actor': 9})
        self.assertNotIn('director', global_episode_participation())

    def test_history_ranking_uses_credited_episodes_not_number_of_views(self):
        from app.services.stats_calculator import _get_favorites, _has_legacy_series_ranking

        other = Show.objects.create(title='Other', type='Series', tmdb_id=222)
        outsider = Person.objects.create(name='Outsider')
        replace_series_participation(self.show, 'tmdb', [
            (self.actor.pk, 'actor', 9), (self.director.pk, 'director', 2),
            (self.director.pk, 'writer', 3),
        ])
        replace_series_participation(other, 'tmdb', [(outsider.pk, 'actor', 40)])
        ViewHistory.objects.bulk_create([
            ViewHistory(show=self.show, season_number=1, episode_number=n) for n in range(1, 71)
        ])
        history = ViewHistory.objects.filter(is_checked=True)
        result = _get_favorites(history, history.annotate(final_duration=Value(0, output_field=IntegerField())))
        for category, count in [('actors', 9), ('directors', 2), ('writers', 3)]:
            entry = result[category]['series'][0]
            self.assertEqual((entry['count'], entry['count_unit']), (count, 'episodes'))
            self.assertNotEqual(entry['id'], outsider.pk)
        self.assertFalse(_has_legacy_series_ranking(result))
        self.assertTrue(_has_legacy_series_ranking({'actors': {'series': [{'count': 70}]}}))

    def test_incomplete_payload_preserves_existing_data(self):
        replace_series_participation(self.show, 'tmdb', [(self.actor.pk, 'actor', 9)])
        self.assertFalse(store_tmdb_series_participation(self.show, {'cast': []}))
        self.assertEqual(SeriesParticipation.objects.get().episode_count, 9)

    def test_overlapping_jobs_are_not_summed(self):
        self.assertTrue(store_tmdb_series_participation(self.show, {
            'cast': [], 'crew': [{'id': 101, 'name': 'Director', 'total_episode_count': 10,
                'jobs': [{'job': 'Writer', 'episode_count': 4}, {'job': 'Screenplay', 'episode_count': 5}]}],
        }))
        self.assertIsNone(SeriesParticipation.objects.get(role='writer').episode_count)

    def test_counts_across_series_and_canonical_alias(self):
        alias = Person.objects.create(name='Alias', master_person=self.actor)
        second = Show.objects.create(title='Second', type='Series', tmdb_id=222)
        replace_series_participation(self.show, 'tmdb', [(self.actor.pk, 'actor', 9)])
        replace_series_participation(self.show, 'other', [(alias.pk, 'actor', 12)])
        replace_series_participation(second, 'tmdb', [(alias.pk, 'actor', 4)])
        top = global_episode_participation()['actor']
        self.assertEqual([(row['id'], row['episodes'], row['shows']) for row in top], [(self.actor.pk, 13, 2)])

    def test_verified_cross_source_identity_is_used_in_all_views(self):
        local = Person.objects.create(name='Local name', kinopoisk_person_id=123)
        SeriesPersonIdentity.objects.create(
            tmdb_person=self.actor, local_person=local, evidence_url='https://www.wikidata.org/entity/Q1'
        )
        replace_series_participation(self.show, 'tmdb', [(self.actor.pk, 'actor', 9)])
        self.assertEqual(show_episode_participation(self.show.pk)[('Актёр', local.pk)], 9)
        self.assertEqual(person_episode_participation([local.pk])['by_role'], {'actor': 9})
        self.assertEqual(global_episode_participation()['actor'][0]['id'], local.pk)

    def test_portable_archive_round_trip(self):
        replace_series_participation(self.show, 'tmdb', [(self.actor.pk, 'actor', 9)])
        with TemporaryDirectory() as directory:
            archive = str(Path(directory) / 'credits.jsonl.gz')
            call_command('export_series_participation', file=archive, verbosity=0)
            SeriesParticipation.objects.all().delete()
            call_command('import_series_participation', file=archive, dry_run=True, verbosity=0)
            self.assertFalse(SeriesParticipation.objects.exists())
            call_command('import_series_participation', file=archive, apply=True, verbosity=0)
        self.assertEqual(SeriesParticipation.objects.get().episode_count, 9)

    def test_same_external_series_is_counted_once(self):
        duplicate = Show.objects.create(title='Another catalog entry', type='Series')
        SeriesTmdbLink.objects.create(show=duplicate, tmdb_id=1399, title_verified=True,
                                      evidence_url='https://www.wikidata.org/entity/Q1')
        for show in (self.show, duplicate):
            replace_series_participation(show, 'tmdb', [(self.actor.pk, 'actor', 9)])
        self.assertEqual(person_episode_participation([self.actor.pk])['by_role']['actor'], 9)
        top = global_episode_participation()['actor'][0]
        self.assertEqual((top['episodes'], top['shows']), (9, 1))

    def test_verified_series_merge_preserves_kinopub_alias_and_credits(self):
        self.show.kinopub_id = 111
        self.show.save(update_fields=['kinopub_id'])
        duplicate = Show.objects.create(title='Duplicate', type='Series', kinopub_id=222)
        SeriesTmdbLink.objects.create(show=duplicate, tmdb_id=1399, evidence_url='https://www.wikidata.org/entity/Q1')
        replace_series_participation(duplicate, 'tmdb', [(self.actor.pk, 'actor', 9)])
        merge_show_records(self.show.pk, duplicate.pk, allow_kinopub_alias=True)
        self.assertEqual(get_show_by_kinopub_id(222).pk, self.show.pk)
        self.assertEqual(SeriesParticipation.objects.get().show_id, self.show.pk)
        self.assertFalse(Show.objects.filter(pk=duplicate.pk).exists())

    @patch('app.services.tmdb_series_participation.cache')
    @patch('app.services.tmdb_series_participation.TMDBClient')
    def test_sync_skips_scanned_series(self, client, cache):
        cache.add.return_value = True
        client.return_value.get_series_aggregate_credits.return_value = {'cast': [], 'crew': []}
        self.assertEqual(sync_tmdb_series_participation(limit=1, workers=1)['stored'], 1)
        self.assertEqual(sync_tmdb_series_participation(limit=1, workers=1)['stored'], 0)
        self.assertTrue(SeriesParticipationScan.objects.filter(show=self.show, available=True).exists())
        self.assertEqual(client.return_value.get_series_aggregate_credits.call_count, 1)

    @patch('app.services.tmdb_series_participation.cache')
    @patch('app.services.tmdb_series_participation.TMDBClient')
    def test_finished_series_with_pending_episode_stays_in_queue(self, client, cache):
        cache.add.return_value = True
        Show.objects.filter(pk=self.show.pk).update(status='Finished')
        SeriesParticipationScan.objects.create(show=self.show, source='tmdb', available=False)
        self.assertEqual(sync_tmdb_series_participation(limit=1, workers=1)['unavailable'], 0)
        SeriesParticipationScan.objects.create(
            show=self.show, source='tmdb_episode', episode_data={'pending': True},
        )
        self.assertEqual(sync_tmdb_series_participation(limit=1, workers=1)['unavailable'], 1)
        client.assert_not_called()
