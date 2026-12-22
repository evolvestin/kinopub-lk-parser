import json

from django.core.management.base import BaseCommand, CommandError

from app.models import Person


class Command(BaseCommand):
    help = "List linked people with conflicting TMDB IDs for identity review. Read-only."

    def add_arguments(self, parser):
        parser.add_argument("--after-id", type=int, default=0)
        parser.add_argument("--limit", type=int, default=0)

    def handle(self, *args, **options):
        after = options["after_id"]
        limit = options["limit"]
        if after < 0 or limit < 0:
            raise CommandError("after-id and limit must be nonnegative")

        emitted = 0
        while True:
            # Fetch narrow pages without a self-join over the entire Person table.
            aliases = list(
                Person.objects.filter(
                    id__gt=after, tmdb_id__isnull=False, master_person_id__isnull=False
                )
                .order_by("id")
                .values_list("id", "name", "tmdb_id", "master_person_id")[:1000]
            )
            if not aliases:
                break
            after = aliases[-1][0]
            masters = {
                pid: (name, tmdb, kp, parent)
                for pid, name, tmdb, kp, parent in Person.objects.filter(
                    id__in={row[3] for row in aliases}
                ).values_list("id", "name", "tmdb_id", "kinopoisk_person_id", "master_person_id")
            }
            siblings = {}
            for pid, master_id, tmdb in (
                Person.objects.filter(
                    master_person_id__in=masters, tmdb_id__isnull=False
                ).order_by("id").values_list("id", "master_person_id", "tmdb_id")
            ):
                siblings.setdefault(master_id, (pid, tmdb))
            for pid, name, tmdb, master_id in aliases:
                master = masters.get(master_id)
                if not master:
                    continue
                master_name, master_tmdb, master_kp, parent = master
                if parent is not None:
                    continue
                reference_id, reference_tmdb = master_id, master_tmdb
                if reference_tmdb is None:
                    reference_id, reference_tmdb = siblings[master_id]
                    if reference_id == pid:
                        continue
                if reference_tmdb == tmdb:
                    continue
                self.stdout.write(json.dumps({
                    "alias_id": pid,
                    "alias_name": name,
                    "alias_tmdb_id": tmdb,
                    "master_id": master_id,
                    "master_name": master_name,
                    "master_tmdb_id": master_tmdb,
                    "reference_person_id": reference_id,
                    "reference_tmdb_id": reference_tmdb,
                    "master_kinopoisk_id": master_kp,
                }, ensure_ascii=False))
                emitted += 1
                if limit and emitted >= limit:
                    return
