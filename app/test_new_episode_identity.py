from django.test import TestCase

from app.management.commands.runnewepisodes import needs_identity_check_for_new_episode
from app.models import SeriesTmdbLink, Show


class NewEpisodeIdentityTests(TestCase):
    def test_only_unseen_episodes_without_external_identity_trigger_check(self):
        show = Show.objects.create(title='Harry Potter', type='Series', kinopub_id=130261, year=2026)
        self.assertTrue(needs_identity_check_for_new_episode(show, False))
        self.assertFalse(needs_identity_check_for_new_episode(show, True))
        show.imdb_url = 'https://www.imdb.com/title/tt13918446/'
        self.assertFalse(needs_identity_check_for_new_episode(show, False))
        show.imdb_url = None
        SeriesTmdbLink.objects.create(show=show, tmdb_id=224377, title_verified=True,
                                      evidence_url='https://www.themoviedb.org/tv/224377')
        self.assertFalse(needs_identity_check_for_new_episode(show, False))

    def test_unverified_tmdb_link_does_not_count_as_identity(self):
        show = Show.objects.create(title='Series', type='Series', kinopub_id=123)
        SeriesTmdbLink.objects.create(show=show, tmdb_id=456, title_verified=False,
                                      evidence_url='https://www.themoviedb.org/tv/456')
        self.assertTrue(needs_identity_check_for_new_episode(show, False))
