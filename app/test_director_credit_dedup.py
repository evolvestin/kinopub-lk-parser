from django.test import TestCase

from app.models import Person, Show, ShowCrew
from app.services.director_credit_dedup import (
    deduplicate_director_credits,
    reconcile_sourceless_director_credits,
)
from app.services.metrics import calculate_duplicate_photo_urls_metric


class DirectorCreditDedupTests(TestCase):
    def test_source_confirmed_director_removes_only_unused_sourceless_credit(self):
        show = Show.objects.create(title='Test', type='Movie')
        good = Person.objects.create(name='Alex Smith', tmdb_id=123)
        local = Person.objects.create(name='Alex Smith')
        other = Person.objects.create(name='Alex Smith', kinopoisk_person_id=456)
        for person in (good, local, other):
            ShowCrew.objects.create(show=show, person=person, canonical_person=person, profession='Director')
        self.assertEqual(reconcile_sourceless_director_credits(show, [
            {'id': 123, 'name': 'Alex Smith', 'job': 'Director'},
            {'id': 789, 'name': 'Alex Smith', 'job': 'Director'},
        ]), 0)
        self.assertEqual(reconcile_sourceless_director_credits(show, [
            {'id': 123, 'name': 'Alex Smith', 'job': 'Director'},
        ]), 1)
        self.assertTrue(Person.objects.filter(pk=local.pk).exists())
        local.refresh_from_db()
        self.assertEqual(local.master_person_id, good.pk)
        self.assertTrue(ShowCrew.objects.filter(show=show, person=other).exists())

    def test_kp_photo_groups_remain_visible_with_tmdb_ids(self):
        Person.objects.create(name='A', tmdb_id=11, kp_photo_url='https://example.org/a.jpg')
        Person.objects.create(name='B', tmdb_id=12, kp_photo_url='https://example.org/a.jpg')
        values = {row['name']: row['value'] for row in calculate_duplicate_photo_urls_metric()}
        self.assertEqual(values['KP дубликаты'], 1)

    def test_source_confirmed_english_name_can_keep_kp_credit(self):
        show = Show.objects.create(title='Test', type='Movie')
        good = Person.objects.create(name='Алекс', en_name='Alex Smith', kinopoisk_person_id=456)
        local = Person.objects.create(name='Алекс')
        other_show = Show.objects.create(title='Other', type='Movie')
        for person in (good, local):
            ShowCrew.objects.create(show=show, person=person, canonical_person=person, profession='Director')
        ShowCrew.objects.create(show=other_show, person=local, canonical_person=local, profession='Actor')
        self.assertEqual(reconcile_sourceless_director_credits(show, [
            {'id': 123, 'name': 'Алекс', 'original_name': 'Alex Smith', 'job': 'Director'},
        ]), 1)
        self.assertTrue(ShowCrew.objects.filter(show=other_show, person=local).exists())
        self.assertTrue(ShowCrew.objects.filter(show=show, person=good).exists())
        local.refresh_from_db()
        self.assertIsNone(local.master_person_id)

    def test_only_confirmed_director_links_are_collapsed(self):
        show = Show.objects.create(title='Test', type='Movie')
        root = Person.objects.create(name='Alex')
        alias = Person.objects.create(name='Alias', master_person=root)
        namesake = Person.objects.create(name='Alex')
        ShowCrew.objects.create(show=show, person=root, canonical_person=root, profession='Director')
        ShowCrew.objects.create(show=show, person=alias, canonical_person=root, profession='Directing')
        ShowCrew.objects.create(show=show, person=alias, canonical_person=root, profession='Actor')
        ShowCrew.objects.create(show=show, person=namesake, canonical_person=namesake, profession='Director')
        self.assertEqual(deduplicate_director_credits([show.pk], apply=False), 1)
        self.assertEqual(ShowCrew.objects.filter(show=show).count(), 4)
        self.assertEqual(deduplicate_director_credits([show.pk]), 1)
        self.assertEqual(deduplicate_director_credits([show.pk]), 0)
        self.assertTrue(Person.objects.filter(pk=alias.pk).exists())
        self.assertTrue(ShowCrew.objects.filter(show=show, person=alias, profession='Actor').exists())
        self.assertTrue(ShowCrew.objects.filter(show=show, person=namesake).exists())
