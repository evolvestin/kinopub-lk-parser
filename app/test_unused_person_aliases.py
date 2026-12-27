from django.core.management import call_command
from django.test import TestCase

from app.models import Person, Show, ShowCrew


class UnusedPersonAliasTests(TestCase):
    def test_links_only_confirmed_unused_identity(self):
        show = Show.objects.create(title='Test', type='Movie')
        root = Person.objects.create(name='Alex', kinopoisk_person_id=123)
        alias = Person.objects.create(name='Alex', kinopoisk_person_id=123)
        other = Person.objects.create(name='Alex', kinopoisk_person_id=456)
        ShowCrew.objects.create(show=show, person=root, canonical_person=root, profession='Actor')
        call_command('link_unused_person_aliases', verbosity=0)
        alias.refresh_from_db()
        self.assertIsNone(alias.master_person_id)
        call_command('link_unused_person_aliases', '--apply', verbosity=0)
        alias.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(alias.master_person_id, root.pk)
        self.assertIsNone(other.master_person_id)
