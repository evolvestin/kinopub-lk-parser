"""Validate and apply staff-initiated person merges."""
from django.core.cache import cache
from django.db import transaction

from app.models import Person, ShowCrew
from app.services.director_credit_reconciliation import mark_director_stats_dirty
from app.services.metrics import invalidate_duplicate_photo_urls_cache


def usable_kp_photo(value):
    return bool(value and value.strip() and not any(marker in value.lower() for marker in (
        "iphone360_0.jpeg", "no-poster", "no-photo", "avatar_empty"
    )))


def validate_person_merge(master, alias):
    if master.tmdb_id and alias.tmdb_id and master.tmdb_id != alias.tmdb_id:
        raise ValueError("У записей разные TMDB ID. Требуется отдельная проверка.")
    same_id = bool(master.kinopoisk_person_id and
                   master.kinopoisk_person_id == alias.kinopoisk_person_id)
    same_photo = bool(usable_kp_photo(master.kp_photo_url) and
                      master.kp_photo_url == alias.kp_photo_url)
    if not (same_id or same_photo):
        raise ValueError("Нет подтверждённого общего Kinopoisk ID или фото.")


@transaction.atomic
def merge_person_aliases(master_id, alias_ids):
    if not isinstance(alias_ids, (list, tuple, set)):
        raise ValueError("Список alias_ids должен содержать ID записей.")
    try:
        master_id = int(master_id)
        alias_ids = {int(value) for value in alias_ids}
    except (TypeError, ValueError):
        raise ValueError("Некорректный ID записи.") from None
    master = Person.objects.select_for_update().get(pk=master_id)
    seen = set()
    while master.master_person_id:
        if master.id in seen:
            raise ValueError("Обнаружен цикл связей.")
        seen.add(master.id)
        master = Person.objects.select_for_update().get(pk=master.master_person_id)
    ids = set(alias_ids) - {master.id}
    aliases = list(Person.objects.select_for_update().filter(id__in=ids).order_by("id"))
    if len(aliases) != len(ids):
        raise ValueError("Одна из записей не найдена.")
    pending = []
    for alias in aliases:
        if alias.master_person_id == master.id:
            continue
        if alias.master_person_id:
            raise ValueError("Запись уже связана с другой основой.")
        validate_person_merge(master, alias)
        pending.append(alias)
    if not pending:
        return 0, master
    group_tmdb = set(Person.objects.filter(master_person_id=master.id).exclude(tmdb_id__isnull=True).values_list("tmdb_id", flat=True))
    if master.tmdb_id:
        group_tmdb.add(master.tmdb_id)
    group_tmdb.update(p.tmdb_id for p in pending if p.tmdb_id)
    child_ids = list(Person.objects.select_for_update().filter(
        master_person_id__in=[p.id for p in pending]
    ).values_list("id", flat=True))
    group_tmdb.update(Person.objects.filter(id__in=child_ids, tmdb_id__isnull=False).values_list("tmdb_id", flat=True))
    if len(group_tmdb) > 1:
        raise ValueError("В группе обнаружены разные TMDB ID. Требуется отдельная проверка.")
    affected = [p.id for p in pending] + child_ids
    shows = set(ShowCrew.objects.filter(person_id__in=affected).values_list("show_id", flat=True))
    if child_ids:
        Person.objects.filter(id__in=child_ids).update(master_person_id=master.id)
    Person.objects.filter(id__in=[p.id for p in pending]).update(master_person_id=master.id)
    # Keep the indexed canonical credit identity in sync when aliases move.
    # Otherwise a later import can recreate a second director link.
    ShowCrew.objects.filter(person_id__in=affected).update(canonical_person_id=master.id)
    from app.services.director_credit_dedup import deduplicate_director_credits

    show_ids = sorted(shows)
    for start in range(0, len(show_ids), 200):
        deduplicate_director_credits(show_ids[start:start + 200])
    mark_director_stats_dirty(shows)
    def invalidate_caches():
        invalidate_duplicate_photo_urls_cache()
        cache.delete_many([f"user_stats:person:{pid}" for pid in [master.id, *affected]])
    transaction.on_commit(invalidate_caches)
    return len(pending), master
