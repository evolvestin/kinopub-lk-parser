import json
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from app.models import Person, Show, ShowCrew


class DirectorAuditTests(TestCase):
    def test_reports_only_distinct_kp_directors_on_the_same_show(self):
        show = Show.objects.create(title='Example')
        first = Person.objects.create(name='Same Name', kinopoisk_person_id=101)
        second = Person.objects.create(name='same name', kinopoisk_person_id=102)
        actor = Person.objects.create(name='same name', kinopoisk_person_id=103)
        ShowCrew.objects.create(show=show, person=first, profession='director')
        ShowCrew.objects.create(show=show, person=second, profession='director')
        ShowCrew.objects.create(show=show, person=actor, profession='actor')
        output = StringIO()
        call_command('audit_person_director_conflicts', name='same name', stdout=output,
                     stderr=StringIO())
        result = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(result), 1)
        self.assertEqual({p['id'] for p in result[0]['people']}, {first.id, second.id})
        self.assertEqual(len(result[0]['credits']), 2)

    def test_rejects_invalid_timeout(self):
        with self.assertRaises(CommandError):
            call_command('audit_person_director_conflicts', timeout=0)
