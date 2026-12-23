import json
import tempfile
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from app.models import Person, Show, ShowCrew
from app.services.director_credit_reconciliation import (
    find_source_director_conflicts,
    record_tmdb_director_evidence,
    reconcile_source_director_conflicts,
)
from app.services.person_matching import find_person_for_kinopub, find_person_for_tmdb
from app.services.reviewed_credit_exclusions import is_excluded_tmdb_credit


class PersonIdentityMatchingTests(TestCase):
    def test_reviewed_credit_exclusion_is_scoped_to_source_credit(self):
        self.assertTrue(is_excluded_tmdb_credit('movie', 896125, 3302848, 'cast'))
        self.assertFalse(is_excluded_tmdb_credit('movie', 896125, 134076, 'cast'))
        self.assertFalse(is_excluded_tmdb_credit('movie', 350292, 3302848, 'cast'))
        self.assertFalse(is_excluded_tmdb_credit('tv', 896125, 3302848, 'cast'))
        self.assertFalse(is_excluded_tmdb_credit('movie', 896125, 3302848, 'crew'))

    def test_root_with_aliases_is_not_automatically_reparented(self):
        photo = 'https://example.org/person.jpg'
        candidate = Person.objects.create(name='Same', kp_photo_url=photo)
        root = Person.objects.create(name='Other')
        Person.objects.create(name='Alias', master_person=root, tmdb_id=101)
        root.name = 'Same'
        root.kp_photo_url = photo
        root.save()
        root.refresh_from_db()
        self.assertIsNone(root.master_person_id)
        self.assertNotEqual(root.pk, candidate.pk)

    def test_candidate_group_with_conflicting_tmdb_ids_is_not_reused(self):
        photo = 'https://example.org/person.jpg'
        candidate = Person.objects.create(name='Same', kp_photo_url=photo, tmdb_id=101)
        Person.objects.create(name='Alias', master_person=candidate, tmdb_id=102)
        person = Person.objects.create(name='Same', kp_photo_url=photo)
        self.assertIsNone(person.master_person_id)

    def test_placeholder_photo_never_links_people(self):
        photo = 'https://example.org/iphone360_0.jpeg'
        Person.objects.create(name='Same Name', en_name='Same Name', kp_photo_url=photo)
        second = Person.objects.create(name='Same Name', en_name='Same Name', kp_photo_url=photo)
        self.assertIsNone(second.master_person_id)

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
        self.assertIsNone(find_person_for_tmdb(name='Local name', tmdb_id=123, show=show))
        self.assertEqual(find_person_for_tmdb(name='Local name', show=show), person)

    def test_new_tmdb_id_does_not_claim_global_source_less_name(self):
        Person.objects.create(name='Local name')
        self.assertIsNone(find_person_for_tmdb(name='Local name', tmdb_id=123))
        show = Show.objects.create(title='Other', type='Movie')
        self.assertIsNone(find_person_for_tmdb(name='Local name', tmdb_id=123, show=show))


class ReviewedDirectorCreditTests(TestCase):
    def setUp(self):
        self.show = Show.objects.create(title='Test', type='Movie')
        self.wrong = Person.objects.create(name='Same', kinopoisk_person_id=111)
        self.right = Person.objects.create(name='Same', kinopoisk_person_id=222)
        self.bad_credit = ShowCrew.objects.create(show=self.show, person=self.wrong, profession='director')
        self.good_credit = ShowCrew.objects.create(show=self.show, person=self.right, profession='director')

    def test_audit_and_reviewed_repair(self):
        output = StringIO()
        call_command('audit_person_director_conflicts', name='Same', stdout=output)
        self.assertEqual(json.loads(output.getvalue())['show_id'], self.show.id)
        record = {
            'wrong_credit_id': self.bad_credit.id, 'correct_credit_id': self.good_credit.id,
            'wrong_kp_id': 111, 'correct_kp_id': 222, 'source_url': 'https://example.org/credits',
        }
        with tempfile.NamedTemporaryFile(mode='w+', encoding='utf-8', suffix='.json') as review:
            json.dump([record], review)
            review.flush()
            call_command('repair_verified_director_credits', review.name, stdout=StringIO())
            self.assertTrue(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())
            call_command('repair_verified_director_credits', review.name, apply=True, stdout=StringIO())
        self.assertFalse(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())
        self.assertTrue(ShowCrew.objects.filter(pk=self.good_credit.pk).exists())
        self.assertTrue(Person.objects.filter(pk=self.wrong.pk).exists())

    def test_repair_rejects_changed_identity(self):
        record = {
            'wrong_credit_id': self.bad_credit.id, 'correct_credit_id': self.good_credit.id,
            'wrong_kp_id': 333, 'correct_kp_id': 222, 'source_url': 'https://example.org/credits',
        }
        with tempfile.NamedTemporaryFile(mode='w+', encoding='utf-8', suffix='.json') as review:
            json.dump([record], review)
            review.flush()
            with self.assertRaises(CommandError):
                call_command('repair_verified_director_credits', review.name, apply=True)
        self.assertTrue(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())

    def test_source_report_requires_unambiguous_director_and_photo(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        director = {
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }
        data = {self.show.id: {'persons': [director]}}
        conflicts = find_source_director_conflicts(data)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]['wrong_credit_id'], self.bad_credit.id)
        self.assertTrue(ShowCrew.objects.filter(pk=self.bad_credit.id).exists())
        data[self.show.id]['persons'].append({'id': 111, 'name': 'Same'})
        self.assertEqual(find_source_director_conflicts(data), [])
        data[self.show.id]['persons'] = [director, {'name': 'Unknown'}]
        self.assertEqual(find_source_director_conflicts(data), [])
        data[self.show.id]['persons'] = [dict(director, photo='https://example.org/other.jpg')]
        self.assertEqual(find_source_director_conflicts(data), [])

    def test_reconciliation_removes_only_contradicted_kp_only_credit(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }]}}
        self.assertEqual(len(reconcile_source_director_conflicts(data)), 1)
        self.assertFalse(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())
        self.assertTrue(ShowCrew.objects.filter(pk=self.good_credit.pk).exists())
        self.assertEqual(reconcile_source_director_conflicts(data), [])

    def test_reconciliation_removes_source_less_duplicate_only_with_unique_source(self):
        self.wrong.kinopoisk_person_id = None
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        director = {
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }
        data = {self.show.id: {'persons': [director, dict(director, id=333)]}}
        self.assertEqual(reconcile_source_director_conflicts(data), [])
        data[self.show.id]['persons'] = [director]
        self.assertEqual(len(reconcile_source_director_conflicts(data)), 1)
        self.assertFalse(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())
        self.assertTrue(ShowCrew.objects.filter(pk=self.good_credit.pk).exists())

    def test_reconciliation_preserves_other_provider_credit(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.tmdb_id = 123
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }]}}
        self.assertEqual(reconcile_source_director_conflicts(data), [])
        self.assertTrue(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())

    def test_reconciliation_removes_cross_source_duplicate_credit_with_fresh_evidence(self):
        self.wrong.kinopoisk_person_id = None
        self.wrong.tmdb_id = 124
        self.wrong.kp_photo_url = None
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        self.show.tmdb_id = 456
        self.show.save()
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }]}}
        self.assertEqual(reconcile_source_director_conflicts(data), [])
        record_tmdb_director_evidence(self.show, 'movie', [{'id': 124, 'job': 'Director'}])
        self.assertEqual(len(reconcile_source_director_conflicts(data)), 1)
        self.assertFalse(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())
        self.assertTrue(ShowCrew.objects.filter(pk=self.good_credit.pk).exists())
        self.assertTrue(Person.objects.filter(pk=self.wrong.pk).exists())

    def test_reconciliation_uses_fresh_tmdb_evidence_for_alias_group(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        Person.objects.create(name='Alias', master_person=self.wrong, tmdb_id=124)
        self.show.tmdb_id = 456
        self.show.save()
        record_tmdb_director_evidence(self.show, 'movie', [{'id': 999, 'job': 'Director'}])
        self.show.refresh_from_db()
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }]}}
        self.assertEqual(len(reconcile_source_director_conflicts(data)), 1)
        self.assertFalse(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())
        self.assertTrue(ShowCrew.objects.filter(pk=self.good_credit.pk).exists())

    def test_reconciliation_preserves_supported_or_stale_tmdb_evidence(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.tmdb_id = 124
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        self.show.tmdb_id = 456
        self.show.save()
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }]}}
        record_tmdb_director_evidence(self.show, 'movie', [{'id': 124, 'job': 'Director'}])
        self.show.refresh_from_db()
        self.assertEqual(reconcile_source_director_conflicts(data), [])
        record_tmdb_director_evidence(self.show, 'movie', [{'id': 999, 'job': 'Director'}])
        self.show.refresh_from_db()
        evidence = self.show.tmdb_director_evidence
        evidence['fetched_at'] = (timezone.now() - timedelta(days=31)).isoformat()
        Show.objects.filter(pk=self.show.pk).update(tmdb_director_evidence=evidence)
        self.assertEqual(reconcile_source_director_conflicts(data), [])

    def test_reconciliation_preserves_alias_confirmed_by_kp(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        Person.objects.create(name='Alias', master_person=self.wrong, kinopoisk_person_id=333, tmdb_id=124)
        self.show.tmdb_id = 456
        self.show.save()
        record_tmdb_director_evidence(self.show, 'movie', [{'id': 999, 'job': 'Director'}])
        data = {self.show.id: {'persons': [
            {'id': 222, 'name': 'Same', 'profession': 'director', 'photo': 'https://example.org/right.jpg'},
            {'id': 333, 'name': 'Alias', 'profession': 'director'},
        ]}}
        self.assertEqual(reconcile_source_director_conflicts(data), [])

    def test_linked_tmdb_evidence_requires_current_poiskkino_cross_reference(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.tmdb_id = 124
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        record_tmdb_director_evidence(
            self.show, 'movie', [{'id': 999, 'job': 'Director'}],
            linked_tmdb_id=456, kp_movie_id=789,
        )
        data = {self.show.id: {'id': 789, 'externalId': {'tmdb': 457}, 'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }]}}
        self.assertEqual(reconcile_source_director_conflicts(data), [])
        data[self.show.id]['externalId']['tmdb'] = 456
        self.assertEqual(len(reconcile_source_director_conflicts(data)), 1)

    def test_reconciliation_preserves_credit_with_aliases(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        Person.objects.create(name='Alias', master_person=self.wrong, tmdb_id=124)
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }]}}
        self.assertEqual(reconcile_source_director_conflicts(data), [])
        self.assertTrue(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())

    def test_reconciliation_uses_source_id_when_photo_is_missing(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
        }]}}
        self.assertEqual(len(reconcile_source_director_conflicts(data)), 1)
        self.assertFalse(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())
        self.assertTrue(ShowCrew.objects.filter(pk=self.good_credit.pk).exists())

    def test_reconciliation_uses_source_id_when_correct_record_has_no_photo(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = None
        self.right.save()
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Same', 'profession': 'director',
        }]}}
        self.assertEqual(len(reconcile_source_director_conflicts(data)), 1)
        self.assertFalse(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())
        self.assertTrue(ShowCrew.objects.filter(pk=self.good_credit.pk).exists())

    def test_reconciliation_checks_the_director_role_when_person_is_also_an_actor(self):
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        director = {
            'id': 222, 'name': 'Same', 'profession': 'director',
            'photo': 'https://example.org/right.jpg',
        }
        actor = {
            'id': 333, 'name': 'Same', 'profession': 'actor',
            'photo': 'https://example.org/wrong.jpg',
        }
        data = {self.show.id: {'persons': [director, actor]}}
        self.assertEqual(len(find_source_director_conflicts(data)), 1)
        data[self.show.id]['persons'].append(dict(actor, profession='director'))
        self.assertEqual(find_source_director_conflicts(data), [])

    def test_reconciliation_recognizes_shared_english_name_across_spellings(self):
        self.wrong.name = 'Смит'
        self.wrong.en_name = 'John Smith'
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.name = 'Джон Смит'
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        data = {self.show.id: {'persons': [{
            'id': 222, 'name': 'Джон Смит', 'enName': 'John Smith',
            'profession': 'director', 'photo': 'https://example.org/right.jpg',
        }]}}
        self.assertEqual(len(reconcile_source_director_conflicts(data)), 1)
        self.assertFalse(ShowCrew.objects.filter(pk=self.bad_credit.pk).exists())

    def test_reconciliation_preserves_ambiguous_english_name(self):
        self.wrong.en_name = 'John Smith'
        self.wrong.kp_photo_url = 'https://example.org/wrong.jpg'
        self.wrong.save()
        self.right.kp_photo_url = 'https://example.org/right.jpg'
        self.right.save()
        data = {self.show.id: {'persons': [
            {'id': 222, 'enName': 'John Smith', 'profession': 'director', 'photo': 'https://example.org/right.jpg'},
            {'id': 333, 'enName': 'John Smith', 'profession': 'director', 'photo': 'https://example.org/third.jpg'},
        ]}}
        self.assertEqual(reconcile_source_director_conflicts(data), [])
