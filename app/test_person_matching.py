from django.test import TestCase

from app.models import Person, Show, ShowCrew
from app.services.person_matching import find_person_for_kinopub, find_person_for_tmdb


class PersonIdentityMatchingTests(TestCase):
    def test_new_tmdb_id_does_not_claim_kp_person_by_name_or_show(self):
        show = Show.objects.create(title='Test', type='Movie')
        actor = Person.objects.create(name='Philip Martin', kinopoisk_person_id=2466958)
        ShowCrew.objects.create(show=show, person=actor, profession='director')
        self.assertIsNone(find_person_for_tmdb(
            name='Philip Martin', tmdb_id=80660, show=show
        ))

    def test_existing_tmdb_id_still_wins(self):
        person = Person.objects.create(name='Old name', tmdb_id=123, kinopoisk_person_id=456)
        self.assertEqual(find_person_for_tmdb(name='New name', tmdb_id=123), person)

    def test_kinopub_does_not_claim_identified_person_by_name(self):
        show = Show.objects.create(title='Test', type='Movie')
        person = Person.objects.create(name='Philip Martin', kinopoisk_person_id=2466958)
        ShowCrew.objects.create(show=show, person=person, profession='director')
        self.assertIsNone(find_person_for_kinopub(name='Philip Martin', show=show))

    def test_source_less_credit_is_reused(self):
        show = Show.objects.create(title='Test', type='Movie')
        person = Person.objects.create(name='Local name')
        ShowCrew.objects.create(show=show, person=person, profession='director')
        self.assertEqual(find_person_for_kinopub(name='Local name', show=show), person)
        self.assertEqual(find_person_for_tmdb(name='Local name', tmdb_id=123, show=show), person)
