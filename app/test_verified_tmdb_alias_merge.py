from django.test import TestCase

from app.management.commands.merge_tmdb_person_aliases import Command
from app.models import Person


class VerifiedTmdbAliasMergeTests(TestCase):
    def test_admin_form_rejects_unverified_parent(self):
        from app.admin import PersonAdminForm

        root = Person.objects.create(name="Root", kinopoisk_person_id=701)
        alias = Person.objects.create(name="Alias", kinopoisk_person_id=702)
        form = PersonAdminForm({"name": "Alias", "kinopoisk_person_id": 702,
                                "master_person": root.pk}, instance=alias)
        self.assertFalse(form.is_valid())
        self.assertIn("master_person", form.errors)

    def test_admin_form_accepts_verified_parent(self):
        from app.admin import PersonAdminForm

        root = Person.objects.create(name="Root", kinopoisk_person_id=703)
        alias = Person.objects.create(name="Alias", kinopoisk_person_id=703)
        form = PersonAdminForm({"name": "Alias", "kinopoisk_person_id": 703,
                                "master_person": root.pk}, instance=alias)
        self.assertTrue(form.is_valid(), form.errors)

    def test_name_only_candidate_is_not_merged(self):
        master = Person.objects.create(name="Same Name", tmdb_id=123)
        alias = Person.objects.create(name="Same Name", kinopoisk_person_id=456)
        count = Command()._apply_candidates([{"master_id": master.pk, "alias_id": alias.pk}])
        alias.refresh_from_db()
        self.assertEqual(count, 0)
        self.assertIsNone(alias.master_person_id)

    def test_placeholder_photo_cannot_authorize_a_merge(self):
        from app.services.verified_person_merge import usable_kp_photo

        photo = "https://example.org/iphone360_0.jpeg"
        master = Person.objects.create(name="Same Name", tmdb_id=123, kp_photo_url=photo)
        alias = Person.objects.create(name="Same Name", kp_photo_url=photo)
        self.assertFalse(usable_kp_photo("  "))
        self.assertEqual(Command()._apply_candidates([
            {"master_id": master.pk, "alias_id": alias.pk}
        ]), 0)
        alias.refresh_from_db()
        self.assertIsNone(alias.master_person_id)

    def test_merge_command_rejects_conflicting_descendant_identity(self):
        photo = "https://example.org/verified-group.jpg"
        master = Person.objects.create(name="Master", tmdb_id=101, kp_photo_url=photo)
        alias = Person.objects.create(name="Alias", kp_photo_url=photo)
        child = Person.objects.create(name="Child", tmdb_id=202, master_person=alias)
        count = Command()._apply_candidates([{"master_id": master.pk, "alias_id": alias.pk}])
        alias.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(count, 0)
        self.assertIsNone(alias.master_person_id)
        self.assertEqual(child.master_person_id, alias.pk)

    def test_shared_kinopoisk_id_can_be_merged(self):
        master = Person.objects.create(name="Same Name", tmdb_id=123, kinopoisk_person_id=456)
        alias = Person.objects.create(name="Same Name", kinopoisk_person_id=456)
        count = Command()._apply_candidates([{"master_id": master.pk, "alias_id": alias.pk}])
        alias.refresh_from_db()
        self.assertEqual(count, 1)
        self.assertEqual(alias.master_person_id, master.pk)

    def test_same_kp_photo_cannot_auto_merge_conflicting_tmdb_ids(self):
        first = Person.objects.create(name="Same Name", tmdb_id=101,
                                      kp_photo_url="https://example.org/conflict.jpg")
        second = Person.objects.create(name="Same Name", tmdb_id=202,
                                       kp_photo_url="https://example.org/conflict.jpg")
        self.assertIsNone(first.master_person_id)
        self.assertIsNone(second.master_person_id)

    def test_same_photo_does_not_merge_into_group_with_conflicting_tmdb_id(self):
        photo = "https://example.org/group-conflict.jpg"
        root = Person.objects.create(name="Same Name", kp_photo_url=photo)
        Person.objects.create(name="Same Name", tmdb_id=801, master_person=root)
        candidate = Person.objects.create(name="Same Name", kp_photo_url=photo, tmdb_id=802)
        self.assertIsNone(candidate.master_person_id)

    def test_identity_audit_reports_conflicting_ids_only(self):
        import json
        from io import StringIO
        from django.core.management import call_command

        root = Person.objects.create(name="Root", tmdb_id=501)
        conflict = Person.objects.create(name="Conflict", tmdb_id=502, master_person=root)
        Person.objects.create(name="Alias", master_person=root)
        output = StringIO()
        call_command("audit_person_identity_links", stdout=output)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["alias_id"], conflict.id)
        self.assertEqual(rows[0]["master_tmdb_id"], 501)

    def test_identity_audit_reports_conflicting_siblings_without_root_tmdb(self):
        import json
        from io import StringIO
        from django.core.management import call_command

        root = Person.objects.create(name="Root", kinopoisk_person_id=601)
        first = Person.objects.create(name="First", tmdb_id=601, master_person=root)
        second = Person.objects.create(name="Second", tmdb_id=602, master_person=root)
        output = StringIO()
        call_command("audit_person_identity_links", stdout=output)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["alias_id"], second.id)
        self.assertEqual(rows[0]["reference_person_id"], first.id)

    def test_reparent_does_not_update_unrelated_canonical_credits(self):
        from app.models import Show, ShowCrew

        show = Show.objects.create(title="Trigger regression", type="Movie")
        old_root = Person.objects.create(name="Old root")
        new_root = Person.objects.create(name="New root")
        alias = Person.objects.create(name="Alias", master_person=old_root)
        unrelated = Person.objects.create(name="Unrelated")
        credit = ShowCrew.objects.create(show=show, person=unrelated, profession="director")
        ShowCrew.objects.filter(id=credit.id).update(canonical_person_id=alias.id)
        Person.objects.filter(id=alias.id).update(master_person=new_root)
        credit.refresh_from_db()
        self.assertEqual(credit.canonical_person_id, alias.id)

    def test_reparent_updates_direct_descendant_credits(self):
        from app.models import Show, ShowCrew

        show = Show.objects.create(title="Descendant regression", type="Movie")
        old_root = Person.objects.create(name="Old root")
        new_root = Person.objects.create(name="New root")
        child = Person.objects.create(name="Child", master_person=old_root)
        credit = ShowCrew.objects.create(show=show, person=child, profession="director")
        Person.objects.filter(id=old_root.id).update(master_person=new_root)
        credit.refresh_from_db()
        self.assertEqual(credit.canonical_person_id, new_root.id)

    def test_staff_merge_rejects_unverified_identity(self):
        from app.services.verified_person_merge import merge_person_aliases

        root = Person.objects.create(name="Same Name", kinopoisk_person_id=101)
        alias = Person.objects.create(name="Same Name", kinopoisk_person_id=102)
        with self.assertRaises(ValueError):
            merge_person_aliases(root.id, [alias.id])
        alias.refresh_from_db()
        self.assertIsNone(alias.master_person_id)

    def test_staff_merge_accepts_shared_kp_id_and_reparents_children(self):
        from app.services.verified_person_merge import merge_person_aliases

        root = Person.objects.create(name="Root", kinopoisk_person_id=201)
        alias = Person.objects.create(name="Alias", kinopoisk_person_id=201)
        child = Person.objects.create(name="Child", master_person=alias)
        count, master = merge_person_aliases(root.id, [alias.id])
        alias.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual((count, master.id), (1, root.id))
        self.assertEqual(alias.master_person_id, root.id)
        self.assertEqual(child.master_person_id, root.id)

    def test_staff_merge_rejects_conflicting_tmdb_ids(self):
        from app.services.verified_person_merge import merge_person_aliases

        root = Person.objects.create(name="Root", kinopoisk_person_id=301, tmdb_id=301)
        alias = Person.objects.create(name="Alias", kinopoisk_person_id=301, tmdb_id=302)
        with self.assertRaises(ValueError):
            merge_person_aliases(root.id, [alias.id])
