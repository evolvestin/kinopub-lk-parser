from django.test import TestCase

from app.management.commands.merge_tmdb_person_aliases import Command
from app.models import Person


class VerifiedTmdbAliasMergeTests(TestCase):
    def test_name_only_candidate_is_not_merged(self):
        master = Person.objects.create(name="Same Name", tmdb_id=123)
        alias = Person.objects.create(name="Same Name", kinopoisk_person_id=456)
        count = Command()._apply_candidates([{"master_id": master.pk, "alias_id": alias.pk}])
        alias.refresh_from_db()
        self.assertEqual(count, 0)
        self.assertIsNone(alias.master_person_id)

    def test_shared_kinopoisk_id_can_be_merged(self):
        master = Person.objects.create(name="Same Name", tmdb_id=123, kinopoisk_person_id=456)
        alias = Person.objects.create(name="Same Name", kinopoisk_person_id=456)
        count = Command()._apply_candidates([{"master_id": master.pk, "alias_id": alias.pk}])
        alias.refresh_from_db()
        self.assertEqual(count, 1)
        self.assertEqual(alias.master_person_id, master.pk)
