import statistics
import uuid

from django.contrib.auth.models import User
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.db import models
from django.db.models import Func, JSONField, Q, Value
from django.db.models.functions import Lower, Replace, Trim, Upper

from app.utils import format_user_for_rating, get_proxied_image_url, normalize_country_name
from shared.constants import (
    DATETIME_FORMAT,
    PROFESSION_TRANS_MAP,
    RATING_VALUES,
    RAW_TO_NORMALIZED_EN,
    RAW_TO_NORMALIZED_GENRE,
    RAW_TO_NORMALIZED_RU,
    SERIES_TYPES,
    TaskRunStatus,
    UserRole,
)
from shared.formatters import format_se


class BaseModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        verbose_name = 'Base model'
        verbose_name_plural = 'Base models'


class Code(BaseModel):
    code = models.CharField(max_length=255)
    telegram_message_id = models.IntegerField()
    received_at = models.DateTimeField()
    # IMAP UIDs make email processing idempotent.  A Telegram request can
    # time out after Telegram has already accepted the message; without the
    # source UID the same unseen email is sent to the channel again on every
    # reconnect.
    source_uid = models.CharField(max_length=255, unique=True, null=True, blank=True)

    class Meta:
        verbose_name = 'Code'
        verbose_name_plural = 'Codes'


class Country(BaseModel):
    name = models.CharField(max_length=100, unique=True)
    iso_code = models.CharField(
        max_length=2, null=True, blank=True, help_text='ISO 3166-1 alpha-2 code'
    )
    emoji_flag = models.CharField(max_length=20, null=True, blank=True, help_text='Emoji flag')

    def save(self, *args, **kwargs):
        self.name = normalize_country_name(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        if self.emoji_flag:
            return f'{self.emoji_flag} {self.name}'
        return self.name

    class Meta:
        verbose_name = 'Country'
        verbose_name_plural = 'Countries'
        constraints = [
            models.CheckConstraint(
                condition=models.Q(name=Trim('name')),
                name='country_name_no_outer_whitespace',
            )
        ]


class Genre(BaseModel):
    name = models.CharField(max_length=100, unique=True)

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = 'Genre'
        verbose_name_plural = 'Genres'


class Person(BaseModel):
    name = models.CharField(max_length=255)
    en_name = models.CharField(max_length=255, null=True, blank=True, db_index=True)
    tmdb_id = models.IntegerField(
        null=True, blank=True, unique=True, db_index=True, verbose_name='TMDB ID'
    )
    kinopoisk_person_id = models.IntegerField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Kinopoisk person ID',
        help_text='Source person ID from the existing Poiskkino movie response; not unique locally.',
    )
    tmdb_photo_url = models.URLField(max_length=500, null=True, blank=True, db_index=True)
    kp_photo_url = models.URLField(max_length=500, null=True, blank=True, db_index=True)
    is_photo_fetched = models.BooleanField(default=False, db_index=True)
    master_person = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='aliases'
    )

    @property
    def canonical(self):
        if self.master_person_id and self.master_person_id != self.id:
            return self.master_person
        return self

    @property
    def photo_url(self):
        target = self.canonical
        return get_proxied_image_url(target.tmdb_photo_url or target.kp_photo_url)

    def auto_resolve_kp_duplicate(self):
        from app.services.verified_person_merge import usable_kp_photo

        if not usable_kp_photo(self.kp_photo_url):
            return

        # Moving a root with aliases requires the verified merge service to
        # reparent the entire group. Never create nested aliases on save.
        if self.pk and Person.objects.filter(master_person_id=self.pk).exists():
            return

        def clean(s):
            if not s:
                return ''
            return (
                ' '.join(s.replace('\xa0', ' ').split()).lower().replace('ё', 'е').replace('э', 'е')
            )

        cleaned_name = clean(self.name)
        if not cleaned_name:
            return

        cleaned_en_name = clean(self.en_name)

        candidates = Person.objects.filter(
            kp_photo_url=self.kp_photo_url, master_person__isnull=True
        ).exclude(id=self.id)

        for candidate in candidates:
            # Conflicting TMDB identities require review even when a KP photo matches.
            if self.tmdb_id and candidate.tmdb_id and self.tmdb_id != candidate.tmdb_id:
                continue
            group_tmdb_ids = set(
                Person.objects.filter(master_person_id=candidate.id, tmdb_id__isnull=False)
                .values_list('tmdb_id', flat=True)
            )
            group_tmdb_ids.update(
                value for value in (self.tmdb_id, candidate.tmdb_id) if value is not None
            )
            if len(group_tmdb_ids) > 1:
                continue
            cand_name = clean(candidate.name)

            if cand_name == cleaned_name:
                cand_en_name = clean(candidate.en_name)

                is_exact_match = bool(
                    cleaned_en_name and cand_en_name and cleaned_en_name == cand_en_name
                )

                is_both_empty = not cleaned_en_name and not cand_en_name

                is_special_match = (cleaned_en_name == cleaned_name and not cand_en_name) or (
                    cand_en_name == cleaned_name and not cleaned_en_name
                )

                # Допускаем слияние при совпадении RU-имен:
                # 1. Точное совпадение EN-имен.
                # 2. EN отсутствует у обеих записей.
                # 3. EN отсутствует у одной записи, а у другой дублирует RU-имя.
                if is_exact_match or is_both_empty or is_special_match:
                    self.master_person = candidate.canonical
                    break

    def save(self, *args, **kwargs):
        if not self.master_person_id and self.kp_photo_url:
            self.auto_resolve_kp_duplicate()
        super().save(*args, **kwargs)

    def __str__(self):
        if self.master_person_id and self.master_person_id != self.id:
            return f'{self.name} -> [{self.master_person.name}]'
        return self.name

    class Meta:
        verbose_name = 'Person'
        verbose_name_plural = 'Persons'
        indexes = [
            models.Index(fields=['id'], condition=Q(is_photo_fetched=False), name='idx_person_photo_pending'),
            models.Index(fields=["id"], include=["name", "master_person"], name="idx_person_link_lookup"),
            models.Index(
                fields=["kinopoisk_person_id", "id"],
                condition=Q(master_person__isnull=True, kinopoisk_person_id__isnull=False),
                name="idx_person_root_kp_link",
            ),
            models.Index(
                fields=['id'],
                include=['name', 'tmdb_id', 'master_person'],
                condition=Q(tmdb_id__isnull=False) & Q(master_person__isnull=False),
                name='idx_person_alias_tmdb_audit',
            ),
            models.Index(
                fields=['-updated_at', '-id'],
                name='idx_person_admin_order',
            ),
            models.Index(
                fields=['id'],
                name='idx_person_root_id',
                condition=Q(master_person__isnull=True),
            ),
            models.Index(
                fields=['tmdb_photo_url', 'id'],
                name='idx_person_tmdb_dupe_source_v2',
                condition=Q(master_person__isnull=True)
                & Q(tmdb_photo_url__isnull=False)
                & ~Q(tmdb_photo_url=''),
            ),
            models.Index(
                fields=['kp_photo_url', 'id'],
                name='idx_person_kp_dupe_source_v2',
                condition=Q(master_person__isnull=True)
                & Q(kp_photo_url__isnull=False)
                & ~Q(kp_photo_url=''),
            ),
            models.Index(
                fields=['tmdb_photo_url', 'id'],
                name='idx_person_tmdb_dupe_unres',
                condition=Q(master_person__isnull=True)
                & Q(tmdb_id__isnull=True)
                & Q(tmdb_photo_url__isnull=False)
                & ~Q(tmdb_photo_url=''),
            ),
            models.Index(
                fields=['kp_photo_url', 'id'],
                name='idx_person_kp_dupe_unres',
                condition=Q(master_person__isnull=True)
                & Q(tmdb_id__isnull=True)
                & Q(kp_photo_url__isnull=False)
                & ~Q(kp_photo_url=''),
            ),
            models.Index(
                fields=['tmdb_photo_url', 'tmdb_id'],
                name='idx_person_tmdb_dupe_identity',
                condition=Q(master_person__isnull=True)
                & Q(tmdb_photo_url__isnull=False)
                & ~Q(tmdb_photo_url=''),
            ),
            models.Index(
                fields=['kp_photo_url', 'tmdb_id'],
                name='idx_person_kp_dupe_identity',
                condition=Q(master_person__isnull=True)
                & Q(kp_photo_url__isnull=False)
                & ~Q(kp_photo_url=''),
            ),
            models.Index(
                fields=['-updated_at'],
                name='idx_person_photo_updated',
                condition=Q(is_photo_fetched=True),
            ),
            GinIndex(
                OpClass(Upper('name'), name='gin_trgm_ops'),
                name='idx_person_name_upper_trgm',
            ),
            GinIndex(
                OpClass(Upper('en_name'), name='gin_trgm_ops'),
                name='idx_person_en_name_upper_trgm',
            ),
            models.Index(
                Func(
                    Replace(
                        Replace(
                            Replace(
                                Replace(Lower(Trim('name')), Value('ё'), Value('е')),
                                Value('Ё'),
                                Value('Е'),
                            ),
                            Value('э'),
                            Value('е'),
                        ),
                        Value('Э'),
                        Value('Е'),
                    ),
                    Value(r'\s+'),
                    Value(' '),
                    Value('g'),
                    function='REGEXP_REPLACE',
                ),
                Func(
                    Replace(
                        Replace(
                            Replace(
                                Replace(Lower(Trim('en_name')), Value('ё'), Value('е')),
                                Value('Ё'),
                                Value('Е'),
                            ),
                            Value('э'),
                            Value('е'),
                        ),
                        Value('Э'),
                        Value('Е'),
                    ),
                    Value(r'\s+'),
                    Value(' '),
                    Value('g'),
                    function='REGEXP_REPLACE',
                ),
                name='idx_person_tmdb_norm_names',
                condition=Q(master_person__isnull=True) & Q(tmdb_id__isnull=True),
            ),
            models.Index(
                Func(
                    Replace(
                        Replace(
                            Replace(
                                Replace(Lower(Trim('name')), Value('ё'), Value('е')),
                                Value('Ё'),
                                Value('Е'),
                            ),
                            Value('э'),
                            Value('е'),
                        ),
                        Value('Э'),
                        Value('Е'),
                    ),
                    Value(r'\s+'),
                    Value(' '),
                    Value('g'),
                    function='REGEXP_REPLACE',
                ),
                name='idx_person_norm_name_root_v2',
                condition=Q(master_person__isnull=True),
            ),
        ]


class ShowCrew(BaseModel):
    show = models.ForeignKey('Show', on_delete=models.CASCADE)
    person = models.ForeignKey('Person', on_delete=models.CASCADE)
    canonical_person = models.ForeignKey(
        'Person',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='canonical_crew_rows',
    )
    # TMDB stores the actor's complete character credit here. Some credits
    # contain a long list of aliases, so a fixed varchar limit is unsafe.
    profession = models.TextField(null=True, blank=True, db_index=True)
    en_profession = models.TextField(null=True, blank=True, db_index=True)

    class Meta:
        verbose_name = 'Show Crew Member'
        verbose_name_plural = 'Show Crew Members'
        unique_together = ('show', 'person', 'profession')
        indexes = [
            models.Index(
                fields=["show", "canonical_person", "person"],
                condition=Q(profession__in=["Directing", "Director", "director", "\u0440\u0435\u0436\u0438\u0441\u0441\u0435\u0440", "\u0440\u0435\u0436\u0438\u0441\u0441\u0435\u0440\u044b", "\u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440", "\u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u044b"]) | Q(en_profession__in=["Directing", "Director", "director", "\u0440\u0435\u0436\u0438\u0441\u0441\u0435\u0440", "\u0440\u0435\u0436\u0438\u0441\u0441\u0435\u0440\u044b", "\u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440", "\u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u044b"]),
                name="idx_crew_director_links",
            ),
            models.Index(
                fields=['canonical_person'],
                name='idx_crew_canonical_person',
            ),
            models.Index(fields=['profession', 'show'], name='idx_crew_prof_show'),
            models.Index(fields=['en_profession', 'show'], name='idx_crew_enprof_show'),
            models.Index(fields=['profession', 'canonical_person'], name='idx_crew_prof_canonical'),
            models.Index(
                fields=['en_profession', 'canonical_person'], name='idx_crew_enprof_canonical'
            ),
            models.Index(fields=['show', 'canonical_person'], name='idx_crew_show_canonical'),
            models.Index(fields=['person', 'profession'], name='idx_crew_person_prof'),
            models.Index(fields=['person', 'en_profession'], name='idx_crew_person_enprof'),
        ]

    @property
    def normalized_profession(self):
        if self.profession and self.profession in RAW_TO_NORMALIZED_RU:
            return RAW_TO_NORMALIZED_RU[self.profession]
        if self.en_profession and self.en_profession in RAW_TO_NORMALIZED_EN:
            norm_en = RAW_TO_NORMALIZED_EN[self.en_profession]
            for ru_role, en_role in PROFESSION_TRANS_MAP.items():
                if en_role == norm_en:
                    return ru_role
        return self.profession if self.profession else '-'

    @property
    def normalized_en_profession(self):
        if self.en_profession and self.en_profession in RAW_TO_NORMALIZED_EN:
            return RAW_TO_NORMALIZED_EN[self.en_profession]
        if self.profession and self.profession in RAW_TO_NORMALIZED_RU:
            norm_ru = RAW_TO_NORMALIZED_RU[self.profession]
            return PROFESSION_TRANS_MAP.get(norm_ru, norm_ru)
        return self.en_profession if self.en_profession else '-'

    def __str__(self):
        return f'{self.person.name} - {self.normalized_profession}'


class ViewUser(BaseModel):
    telegram_id = models.BigIntegerField(unique=True, null=True, blank=True)
    registration_source = models.CharField(
        max_length=100,
        blank=True,
        default='',
        verbose_name='Источник регистрации',
        help_text='Источник перехода из Telegram deep link, например site.',
    )
    username = models.CharField(max_length=255, null=True, blank=True)
    name = models.CharField(max_length=255, default='')
    language = models.CharField(max_length=10, default='en')
    photo_url = models.URLField(max_length=500, null=True, blank=True)
    is_bot_active = models.BooleanField(default=True, verbose_name='Bot Active')

    screen_width = models.IntegerField(null=True, blank=True)
    screen_height = models.IntegerField(null=True, blank=True)

    role = models.CharField(
        max_length=20, choices=[(r.value, r.name) for r in UserRole], default=UserRole.GUEST
    )
    django_user = models.OneToOneField(
        User, on_delete=models.CASCADE, null=True, blank=True, related_name='view_user'
    )
    role_message_id = models.IntegerField(
        null=True, blank=True, help_text='ID сообщения в админ-канале для управления ролью'
    )
    is_anonymous = models.BooleanField(default=True, verbose_name='Анонимный')
    privacy_choice_made = models.BooleanField(default=False)
    webapp_theme = models.CharField(
        max_length=5,
        choices=[('dark', 'Dark'), ('light', 'Light')],
        default='dark',
    )

    def update_personal_details(
        self,
        username,
        name,
        language,
        is_active=None,
        photo_url=None,
        screen_width=None,
        screen_height=None,
    ):
        updated_fields = []

        if self.username != username:
            self.username = username
            updated_fields.append('username')

        if self.name != name:
            self.name = name
            updated_fields.append('name')

        if self.language != language:
            self.language = language
            updated_fields.append('language')

        if is_active is not None and self.is_bot_active != is_active:
            self.is_bot_active = is_active
            updated_fields.append('is_bot_active')

        if photo_url is not None and self.photo_url != photo_url:
            self.photo_url = photo_url
            updated_fields.append('photo_url')

        if screen_width is not None and self.screen_width != screen_width:
            self.screen_width = screen_width
            updated_fields.append('screen_width')

        if screen_height is not None and self.screen_height != screen_height:
            self.screen_height = screen_height
            updated_fields.append('screen_height')

        if updated_fields:
            self.save()

        return updated_fields

    def delete(self, *args, **kwargs):
        user = self.django_user
        super().delete(*args, **kwargs)
        if user:
            user.delete()

    def __str__(self):
        status_mark = '' if self.is_bot_active else ' [BLOCKED]'
        if self.name:
            return f'{self.name} ({self.role}){status_mark}'
        if self.username:
            return f'{self.username} ({self.role}){status_mark}'
        return f'{self.telegram_id} ({self.role}){status_mark}'

    class Meta:
        verbose_name = 'View User'
        verbose_name_plural = 'View Users'
        ordering = ['telegram_id']


class ViewUserGroup(BaseModel):
    name = models.CharField(max_length=255, unique=True)
    users = models.ManyToManyField(ViewUser, related_name='groups', blank=True)

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = 'View User Group'
        verbose_name_plural = 'View User Groups'


class Show(BaseModel):
    id = models.BigAutoField(primary_key=True)
    kinopub_id = models.IntegerField(
        null=True, blank=True, unique=True, db_index=True, verbose_name='KinoPub ID'
    )
    tmdb_id = models.IntegerField(
        null=True, blank=True, verbose_name='TMDB ID'
    )
    tmdb_director_evidence = models.JSONField(null=True, blank=True, editable=False)
    tmdb_enrichment_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='TMDB enrichment checked at',
    )
    poiskkino_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Poiskkino updated at',
    )
    imdb_id = models.CharField(
        max_length=20, null=True, blank=True, unique=True, db_index=True, verbose_name='IMDb ID'
    )
    title = models.CharField(max_length=255)
    original_title = models.CharField(max_length=255)
    type = models.CharField(max_length=50, default='Series', db_index=True)
    is_3d = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name='Есть 3D-копия',
        help_text='У фильма существует отдельная 3D-версия в источнике KinoPub.',
    )
    year = models.IntegerField(null=True, blank=True, db_index=True)
    status = models.CharField(max_length=50, null=True, blank=True, db_index=True)
    kinopoisk_url = models.URLField(max_length=255, null=True, blank=True)
    # Deprecated compatibility mirror. The authoritative KP rating is
    # ExternalRating.kp; new code must not read or write this field.
    kinopoisk_rating = models.FloatField(null=True, blank=True)
    kinopoisk_votes = models.IntegerField(null=True, blank=True)
    kinopoisk_rating_available = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name='KinoPoisk rating available',
        help_text=(
            'Poiskkino returned this title and currently publishes a KinoPoisk rating for it.'
        ),
    )
    imdb_url = models.URLField(max_length=255, null=True, blank=True)
    imdb_rating = models.FloatField(null=True, blank=True)
    imdb_votes = models.IntegerField(null=True, blank=True)
    imdb_rating_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='IMDb rating updated at',
        help_text='The last time this title\'s IMDb rating, vote count, or availability changed.',
    )
    imdb_rating_available = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name='IMDb rating available',
        help_text='IMDb published a rating for the current title in the latest ratings dataset.',
    )
    tmdb_poster_path = models.CharField(max_length=255, null=True, blank=True)
    plot = models.TextField(null=True, blank=True)
    countries = models.ManyToManyField(Country, blank=True)
    genres = models.ManyToManyField(Genre, blank=True)
    crew = models.ManyToManyField(
        Person,
        through='ShowCrew',
        through_fields=('show', 'person'),
        related_name='shows_as_crew',
        blank=True,
    )
    ignore_collision = models.BooleanField(
        default=False, verbose_name='Игнорировать коллизию в названии'
    )

    @property
    def display_genres(self):
        # `.all()` reuses Django's prefetch cache. Calling `.values_list()` on
        # the related manager bypasses that cache and becomes an N+1 when a
        # list of prefetched shows is serialized.
        names = [genre.name for genre in self.genres.all()]
        seen = set()
        result = []
        for n in names:
            norm = RAW_TO_NORMALIZED_GENRE.get(n, n)
            if norm not in seen:
                seen.add(norm)
                result.append(norm)
        return sorted(result)

    def get_internal_rating_data(self, current_user=None, override_public_user_id=None):
        ratings = getattr(self, '_prefetched_objects_cache', {}).get('ratings')
        if ratings is None:
            ratings = self.ratings.select_related('user').all()
        if not ratings:
            return None, []

        user_ratings_sum = {}
        user_ratings_count = {}
        user_objects = {}

        for rating_entry in ratings:
            user_id = rating_entry.user.id
            if user_id not in user_ratings_sum:
                user_ratings_sum[user_id] = 0.0
                user_ratings_count[user_id] = 0
                user_objects[user_id] = rating_entry.user

            user_ratings_sum[user_id] += rating_entry.rating
            user_ratings_count[user_id] += 1

        user_results = []

        for user_id, total_rating in user_ratings_sum.items():
            user_average = total_rating / user_ratings_count[user_id]
            rater = user_objects[user_id]
            fmt = format_user_for_rating(rater, current_user, override_public_user_id)
            user_results.append(
                {'label': fmt['user'], 'rating': user_average, 'is_anonymous': fmt['is_anonymous']}
            )

        user_averages = [item['rating'] for item in user_results]
        mean_rating = sum(user_averages) / len(user_averages)
        median_rating = statistics.median(user_averages)

        if len(user_averages) <= 1:
            overall_rating = mean_rating
        else:
            weight = min(1.0, (len(user_averages) - 1) / 19)
            overall_rating = (1 - weight) * mean_rating + weight * median_rating

        user_results.sort(key=lambda x: (not x['is_anonymous'], x['rating']), reverse=True)

        return overall_rating, user_results

    def __str__(self):
        if self.title and self.original_title and self.title != self.original_title:
            return f'{self.title} ({self.original_title})'
        return self.title or self.original_title or f'Show {self.id}'

    class Meta:
        verbose_name = 'Show'
        verbose_name_plural = 'Shows'
        constraints = [
            models.UniqueConstraint(
                fields=['tmdb_id', 'type'],
                condition=Q(tmdb_id__isnull=False),
                name='uniq_show_tmdb_type',
            ),
        ]
        indexes = [
            models.Index(
                fields=['id'],
                condition=Q(type__in=SERIES_TYPES, tmdb_id__isnull=True, kinopoisk_url__isnull=False)
                & ~Q(kinopoisk_url=''),
                name='idx_series_link_queue',
            ),
            models.Index(
                fields=['id'], include=['tmdb_id', 'status'],
                condition=Q(type__in=SERIES_TYPES), name='idx_series_scan_queue',
            ),
            models.Index(
                fields=['id'],
                include=['title', 'original_title', 'type', 'year', 'kinopub_id', 'tmdb_id'],
                condition=Q(type__in=SERIES_TYPES, ignore_collision=False, is_3d=False, year__isnull=False)
                & (Q(kinopub_id__isnull=False) | Q(tmdb_id__isnull=False)),
                name='idx_series_health_cover',
            ),
            models.Index(
                Lower(Trim('title')), Lower(Trim('original_title')), models.F('type'), models.F('year'),
                include=['kinopub_id', 'tmdb_id'],
                condition=Q(type__in=SERIES_TYPES, ignore_collision=False, is_3d=False)
                & (Q(kinopub_id__isnull=False) | Q(tmdb_id__isnull=False)),
                name='idx_series_title_candidates',
            ),
            models.Index(
                fields=['-poiskkino_updated_at'],
                name='idx_show_kp_rating_updated',
                condition=Q(poiskkino_updated_at__isnull=False),
            ),
            models.Index(
                fields=['-imdb_rating_updated_at'],
                name='idx_show_imdb_rating_updated',
                condition=Q(imdb_rating_updated_at__isnull=False),
            ),
            models.Index(fields=['type', 'year'], name='idx_show_type_year'),
            models.Index(fields=['status', 'year'], name='idx_show_status_year'),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_kp_type_id',
                condition=Q(kinopub_id__isnull=False),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_missing_imdb',
                condition=Q(imdb_url__isnull=False) & ~Q(imdb_url=''),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_imdb_missing_avail',
                include=['status', 'year'],
                condition=Q(imdb_url__isnull=False)
                & ~Q(imdb_url='')
                & Q(imdb_rating__isnull=True)
                & Q(imdb_rating_available=True),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_kp_detail_available',
                condition=Q(kinopoisk_url__isnull=False)
                & ~Q(kinopoisk_url='')
                & Q(kinopoisk_rating_available=True),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_kp_unrated_v2',
                condition=Q(kinopoisk_url__isnull=False)
                & ~Q(kinopoisk_url='')
                & Q(kinopoisk_rating_available=False)
                & Q(poiskkino_updated_at__isnull=False),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_tmdb_type_id',
                condition=Q(tmdb_id__isnull=False) & Q(kinopub_id__isnull=True),
            ),
            models.Index(
                fields=['updated_at', 'id'],
                include=['tmdb_id', 'type'],
                name='idx_show_tmdb_enrich_queue',
                condition=Q(tmdb_id__isnull=False)
                & Q(tmdb_enrichment_checked_at__isnull=True),
            ),
            models.Index(
                fields=['updated_at', 'id'],
                include=['imdb_id', 'type'],
                name='idx_show_imdb_enrich_q',
                condition=Q(tmdb_id__isnull=True)
                & Q(imdb_id__isnull=False)
                & Q(kinopub_id__isnull=True)
                & Q(tmdb_enrichment_checked_at__isnull=True),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_kp_missing_plot',
                condition=Q(kinopub_id__isnull=False) & (Q(plot__isnull=True) | Q(plot='')),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_kp_missing_year',
                condition=Q(kinopub_id__isnull=False) & Q(year__isnull=True),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_kp_missing_status',
                condition=Q(kinopub_id__isnull=False) & (Q(status__isnull=True) | Q(status='')),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_kp_missing_imdb_id',
                condition=Q(kinopub_id__isnull=False) & (Q(imdb_id__isnull=True) | Q(imdb_id='')),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_tmdb_missing_year',
                condition=Q(tmdb_id__isnull=False)
                & Q(kinopub_id__isnull=True)
                & Q(year__isnull=True),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_tmdb_missing_status',
                condition=Q(tmdb_id__isnull=False)
                & Q(kinopub_id__isnull=True)
                & (Q(status__isnull=True) | Q(status='')),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_tmdb_missing_plot',
                condition=Q(tmdb_id__isnull=False)
                & Q(kinopub_id__isnull=True)
                & (Q(plot__isnull=True) | Q(plot='')),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_missing_tmdb',
                condition=Q(kinopub_id__isnull=False) & Q(tmdb_id__isnull=True),
            ),
            models.Index(
                fields=['type', 'id'],
                name='idx_show_tmdb_no_kp',
                condition=Q(tmdb_id__isnull=False)
                & (Q(kinopoisk_url__isnull=True) | Q(kinopoisk_url='')),
            ),
            GinIndex(
                OpClass(Upper('title'), name='gin_trgm_ops'),
                name='idx_show_title_upper_trgm',
            ),
            GinIndex(
                OpClass(Upper('original_title'), name='gin_trgm_ops'),
                name='idx_show_original_upper_trgm',
            ),
            GinIndex(
                OpClass(Upper('plot'), name='gin_trgm_ops'),
                name='idx_show_plot_upper_trgm',
            ),
        ]


class ShowPoster(BaseModel):
    SOURCE_KINOPUB = 'kinopub'
    SOURCE_TMDB = 'tmdb'
    SOURCE_KINOPOISK = 'kinopoisk'
    SOURCE_CHOICES = (
        (SOURCE_KINOPUB, 'KinoPub'),
        (SOURCE_TMDB, 'TMDB'),
        (SOURCE_KINOPOISK, 'Kinopoisk'),
    )

    show = models.ForeignKey(Show, on_delete=models.CASCADE, related_name='posters')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    variant = models.CharField(
        max_length=20,
        default='',
        blank=True,
        help_text='Например, main или 3d для разных копий одного источника.',
    )
    external_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    url = models.URLField(max_length=1000, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['source', 'external_id'],
                condition=models.Q(external_id__isnull=False),
                name='uniq_show_poster_source_external_id',
            ),
            models.UniqueConstraint(
                fields=['show', 'source', 'variant'],
                name='uniq_show_poster_variant',
            ),
        ]
        indexes = [
            models.Index(fields=['show', 'source'], name='app_showpos_show_id_0d20d2_idx')
        ]
        verbose_name = 'Show poster'
        verbose_name_plural = 'Show posters'


class ViewHistory(BaseModel):
    SOURCE_MANUAL = 'manual'
    SOURCE_KINOPUB = 'kinopub'
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, 'Manual'),
        (SOURCE_KINOPUB, 'KinoPub'),
    ]

    show = models.ForeignKey(Show, on_delete=models.CASCADE)
    view_date = models.DateField(null=True, blank=True, db_index=True)
    date_precision = models.CharField(max_length=10, default='exact')
    season_number = models.IntegerField(default=0, null=True, blank=True)
    episode_number = models.IntegerField(default=0, null=True, blank=True)
    users = models.ManyToManyField(ViewUser, related_name='history', blank=True)
    is_checked = models.BooleanField(default=True, verbose_name='Учтено')
    telegram_message_id = models.IntegerField(null=True, blank=True)
    source = models.CharField(
        max_length=10,
        choices=SOURCE_CHOICES,
        default=SOURCE_MANUAL,
        db_index=True,
        verbose_name='Источник',
    )

    class Meta:
        indexes = [
            models.Index(
                fields=['is_checked', 'view_date'],
                name='idx_view_checked_date',
            ),
        ]
        unique_together = [['show', 'view_date', 'season_number', 'episode_number']]
        verbose_name = 'View history record'
        verbose_name_plural = 'View history records'


class SeriesTmdbLink(models.Model):
    show = models.OneToOneField(Show, on_delete=models.CASCADE, related_name='series_tmdb_link')
    tmdb_id = models.PositiveIntegerField(db_index=True)
    evidence_url = models.URLField(max_length=500)
    title_verified = models.BooleanField(default=False)
    title_checked_at = models.DateTimeField(null=True)


class SeriesPersonIdentity(models.Model):
    """Verified cross-source identity used only for series participation."""

    tmdb_person = models.OneToOneField(Person, on_delete=models.CASCADE, related_name='series_identity')
    local_person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name='series_identity_links')
    evidence_url = models.URLField(max_length=500)
    verified_at = models.DateTimeField(auto_now=True)


class SeriesParticipation(models.Model):
    """Source-reported episode count for one person and role in a series."""

    show = models.ForeignKey(Show, on_delete=models.CASCADE)
    person = models.ForeignKey(Person, on_delete=models.CASCADE)
    role = models.CharField(max_length=100)
    source = models.CharField(max_length=30)
    episode_count = models.PositiveIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['show', 'person', 'role', 'source'], name='uniq_series_participation'
            ),
        ]


class SeriesParticipationScan(models.Model):
    show = models.ForeignKey(Show, on_delete=models.CASCADE)
    source = models.CharField(max_length=30)
    available = models.BooleanField(default=True)
    fetched_at = models.DateTimeField(auto_now=True)
    fingerprint = models.CharField(max_length=64, blank=True, default='')
    episode_data = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['show', 'source'], name='uniq_series_participation_scan'),
        ]


class ShowDuration(BaseModel):
    show = models.ForeignKey(Show, on_delete=models.CASCADE)
    season_number = models.IntegerField(null=True, blank=True)
    episode_number = models.IntegerField(null=True, blank=True)
    duration_seconds = models.IntegerField()
    is_estimated = models.BooleanField(
        default=False, db_index=True, verbose_name='Оценочная длительность'
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['show', 'season_number', 'episode_number'],
                name='uniq_show_duration_position',
                nulls_distinct=False,
            ),
        ]
        indexes = [
            models.Index(fields=['-updated_at'], name='idx_showduration_updated'),
        ]
        verbose_name = 'Show duration'
        verbose_name_plural = 'Show durations'


class LogEntry(BaseModel):
    level = models.CharField(max_length=10)
    module = models.CharField(max_length=100)
    message = models.TextField()
    traceback = models.TextField(blank=True, null=True)

    def __str__(self):
        return (
            f'[{self.created_at.strftime(DATETIME_FORMAT)}]'
            f' [{self.level}] {self.module}: {self.message}'
        )

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Log entry'
        verbose_name_plural = 'Log entries'
        indexes = [
            models.Index(
                fields=['-created_at'],
                name='idx_log_parser_finished',
                condition=Q(message__contains='Parser session finished'),
            ),
            models.Index(
                fields=['-created_at'],
                name='idx_log_error_created',
                condition=Q(level__in=['ERROR', 'CRITICAL']),
            ),
            models.Index(
                fields=['-created_at'],
                name='idx_log_imdb_sync',
                condition=Q(
                    module='syncimdbdata',
                    level='INFO',
                ),
            ),
        ]


class UserRating(BaseModel):
    RATING_CHOICES = [(r, str(int(r)) if r.is_integer() else str(r)) for r in RATING_VALUES]

    user = models.ForeignKey(ViewUser, on_delete=models.CASCADE, related_name='ratings')
    show = models.ForeignKey(Show, on_delete=models.CASCADE, related_name='ratings')
    season_number = models.IntegerField(null=True, blank=True)
    episode_number = models.IntegerField(null=True, blank=True)
    rating = models.FloatField(choices=RATING_CHOICES)

    class Meta:
        verbose_name = 'User Rating'
        verbose_name_plural = 'User Ratings'
        unique_together = ('user', 'show', 'season_number', 'episode_number')
        indexes = [
            models.Index(
                fields=['user', 'show', 'season_number', 'episode_number'],
                name='app_userrat_user_id_22de90_idx',
            ),
            models.Index(
                fields=['show', 'season_number', 'episode_number'],
                name='idx_userrat_show_se_ep',
            ),
            models.Index(
                fields=['show', 'user'],
                name='idx_userrat_show_user',
            ),
        ]

    def __str__(self):
        suffix = ''
        if self.season_number and self.episode_number:
            suffix = f' ({format_se(self.season_number, self.episode_number)})'
        return f'{self.user.name}: {self.show.title}{suffix} - {self.rating}'


class TaskRun(BaseModel):
    STATUS_CHOICES = [
        (TaskRunStatus.QUEUED.value, 'В очереди'),
        (TaskRunStatus.RUNNING.value, 'Выполняется'),
        (TaskRunStatus.SUCCESS.value, 'Успешно'),
        (TaskRunStatus.FAILURE.value, 'Ошибка'),
        (TaskRunStatus.STOPPED.value, 'Остановлено'),
    ]

    command = models.CharField(max_length=255)
    arguments = models.CharField(max_length=255, blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=TaskRunStatus.QUEUED)
    output = models.TextField(blank=True, null=True)
    error_message = models.TextField(blank=True, null=True)
    celery_task_id = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Task Run'
        verbose_name_plural = 'Task Runs'

    def __str__(self):
        return f'{self.command} ({self.status})'


class TelegramLog(BaseModel):
    raw_data = models.JSONField(default=dict)
    is_alive = models.BooleanField(default=True, verbose_name='Alive')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Telegram Log'
        verbose_name_plural = 'Telegram Logs'
        indexes = [
            models.Index(fields=['created_at']),
        ]

    def __str__(self):
        direction = self.raw_data.get('direction', '?')
        chat_id = self.raw_data.get('chat_id', '?')
        msg_id = self.raw_data.get('message_id', '?')
        return f'[{direction}] {chat_id}:{msg_id}'


class WebAppAnalyticsEvent(models.Model):
    """A privacy-conscious event emitted by the Telegram WebApp client."""

    user = models.ForeignKey(
        'app.ViewUser', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='webapp_analytics_events',
    )
    session_id = models.UUIDField()
    event_type = models.CharField(max_length=32)
    route = models.CharField(max_length=255, blank=True, default='')
    target = models.CharField(max_length=100, blank=True, default='')
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=['user', '-created_at'], name='wa_event_user_created_idx'),
            models.Index(fields=['session_id', '-created_at'], name='wa_event_sess_created_idx'),
        ]
        ordering = ['-created_at']


class HealthMetricReview(models.Model):
    """A scoped review decision. A changed fingerprint invalidates the decision."""

    kind = models.CharField(max_length=32)
    subject = models.CharField(max_length=64)
    fingerprint = models.CharField(max_length=64)
    reason = models.CharField(max_length=100)
    reviewed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['kind', 'subject'], name='uniq_health_review_subject'),
        ]


class HealthUserPopulationAggregate(models.Model):
    """Constant-size user counters used by fast and strict health reports."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    bot_users_total = models.PositiveBigIntegerField(default=0)
    bot_users_active = models.PositiveBigIntegerField(default=0)
    webapp_users_total = models.PositiveBigIntegerField(default=0)
    bot_users_active_24h = models.PositiveBigIntegerField(default=0)
    webapp_users_active_24h = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)


class HealthWebAppUser(models.Model):
    """One row per user who has generated at least one WebApp analytics event."""

    user = models.OneToOneField(
        'app.ViewUser', on_delete=models.CASCADE, primary_key=True,
        related_name='health_webapp_user',
    )
    first_seen_at = models.DateTimeField(auto_now_add=True)


class HealthUserActivity(models.Model):
    SOURCE_TELEGRAM_BOT = 'telegram_bot'
    SOURCE_WEBAPP = 'webapp'
    SOURCE_CHOICES = [
        (SOURCE_TELEGRAM_BOT, 'Telegram bot'),
        (SOURCE_WEBAPP, 'WebApp'),
    ]

    user = models.ForeignKey('app.ViewUser', on_delete=models.CASCADE)
    source = models.CharField(max_length=16, choices=SOURCE_CHOICES)
    last_seen_at = models.DateTimeField()
    active_24h = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'source'], name='uniq_health_user_activity_source'
            ),
        ]
        indexes = [
            models.Index(
                fields=['source', 'active_24h', 'last_seen_at'],
                name='health_user_active_seen_idx',
            ),
        ]


class SharedStat(BaseModel):
    id = models.CharField(max_length=50, primary_key=True, default=uuid.uuid4)
    data = models.JSONField()

    class Meta:
        verbose_name = 'Shared Stat'
        verbose_name_plural = 'Shared Stats'

    def __str__(self):
        return f'Snapshot {self.id}'


class ExternalRating(BaseModel):
    show = models.OneToOneField(Show, on_delete=models.CASCADE, related_name='ext_rating')
    kp = models.FloatField(null=True, blank=True)
    imdb = models.FloatField(null=True, blank=True)
    tmdb = models.FloatField(null=True, blank=True)
    film_critics = models.FloatField(null=True, blank=True)
    russian_film_critics = models.FloatField(null=True, blank=True)
    await_rating = models.FloatField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=['show'],
                name='idx_ext_rating_kp',
                condition=Q(kp__isnull=False),
            ),
        ]
        verbose_name = 'External Rating'
        verbose_name_plural = 'External Ratings'

    def __str__(self):
        return f'External Ratings for {self.show.id}'


class PublicArticle(BaseModel):
    slug = models.SlugField(max_length=150, unique=True)
    title = models.CharField(max_length=255)
    description = models.CharField(max_length=300)
    body = models.TextField()
    content_blocks = JSONField(default=list, blank=True)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)


class PublicVisit(models.Model):
    session_id = models.UUIDField(unique=True)
    ip_address = models.GenericIPAddressField(blank=True, db_index=True, null=True, unpack_ipv4=True)
    visitor_fingerprint = models.CharField(max_length=64, blank=True, db_index=True)
    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    last_seen_at = models.DateTimeField(auto_now_add=True)
    active_seconds = models.PositiveIntegerField(default=0)
    pageviews = models.PositiveIntegerField(default=1)
    pages = JSONField(default=list, blank=True)
    referrer_host = models.CharField(max_length=255, blank=True)
    user_agent = models.CharField(max_length=512, blank=True)
    accept_language = models.CharField(max_length=150, blank=True)
    browser = models.CharField(max_length=100, blank=True)
    operating_system = models.CharField(max_length=100, blank=True)
    device_type = models.CharField(max_length=24, blank=True)


class SiteMetric(BaseModel):
    key = models.CharField(max_length=100, db_index=True)
    data = JSONField()

    class Meta:
        verbose_name = 'Site Metric'
        verbose_name_plural = 'Site Metrics'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['key', 'created_at']),
        ]

    def __str__(self):
        return f'{self.key} at {self.created_at.strftime(DATETIME_FORMAT)}'


class PostgresQueryStatState(models.Model):
    """Most recently observed cumulative pg_stat_statements counters."""

    database_oid = models.BigIntegerField()
    user_oid = models.BigIntegerField()
    query_id = models.BigIntegerField()
    is_toplevel = models.BooleanField(default=True)
    query = models.TextField()
    counters = models.JSONField(default=dict)
    observed_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=('database_oid', 'user_oid', 'query_id', 'is_toplevel'),
                name='uniq_pg_query_stat_identity',
            )
        ]


class PostgresQuerySample(models.Model):
    """Per-interval deltas for normalized statements, retained for analysis."""

    sampled_at = models.DateTimeField(db_index=True)
    database_name = models.CharField(max_length=128)
    user_name = models.CharField(max_length=128)
    query_id = models.BigIntegerField()
    is_toplevel = models.BooleanField(default=True)
    query = models.TextField()
    calls = models.BigIntegerField(default=0)
    execution_time_ms = models.FloatField(default=0)
    rows = models.BigIntegerField(default=0)
    shared_blks_hit = models.BigIntegerField(default=0)
    shared_blks_read = models.BigIntegerField(default=0)
    temp_blks_read = models.BigIntegerField(default=0)
    temp_blks_written = models.BigIntegerField(default=0)
    wal_bytes = models.BigIntegerField(default=0)

    class Meta:
        ordering = ('-sampled_at',)
        indexes = [
            models.Index(fields=('query_id', '-sampled_at'), name='idx_pg_query_sample_query'),
        ]


class PostgresLoadSample(models.Model):
    """Database-wide workload counters captured once per collector interval."""

    sampled_at = models.DateTimeField(db_index=True)
    metrics = models.JSONField(default=dict)

    class Meta:
        ordering = ('-sampled_at',)


class PersonMetricSummary(models.Model):
    """Compact per-canonical-person inputs for the global metrics snapshot."""

    canonical_person = models.OneToOneField(
        Person,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name='metric_summary',
    )
    show_types = ArrayField(models.TextField(), default=list, blank=True)
    ru_roles = ArrayField(models.TextField(), default=list, blank=True)
    en_roles = ArrayField(models.TextField(), default=list, blank=True)
    kp_waiting_person_ids = ArrayField(
        models.BigIntegerField(), default=list, blank=True
    )

    class Meta:
        verbose_name = 'Person metric summary'
        verbose_name_plural = 'Person metric summaries'


class PersonMetricSummaryDirty(models.Model):
    """Canonical person IDs whose compact metric row needs recomputing."""

    canonical_person_id = models.BigIntegerField(primary_key=True)


class PersonMetricSummaryState(models.Model):
    """Readiness marker for the one-time summary backfill."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    ready = models.BooleanField(default=False)
    rebuilt_at = models.DateTimeField(null=True, blank=True)
    root_person_count = models.BigIntegerField(default=0)
    ru_known_person_count = models.BigIntegerField(default=0)
    en_known_person_count = models.BigIntegerField(default=0)
    used_person_count = models.BigIntegerField(default=0)
    non_root_used_person_count = models.BigIntegerField(default=0)


class PersonMetricAggregate(models.Model):
    """Small grouped rollups consumed by the global snapshot."""

    kind = models.CharField(max_length=16)
    language = models.CharField(max_length=2, blank=True, default='')
    name = models.TextField()
    value = models.BigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['kind', 'language', 'name'],
                name='uniq_person_metric_aggregate_dimension',
            ),
        ]


class PersonKpWaitingSummary(models.Model):
    """Source person IDs currently waiting for a KP rating lookup."""

    person_id = models.BigIntegerField(primary_key=True)


class PersonPhotoMetricSummary(models.Model):
    """Small per-person flags used for avatar counters in global snapshots."""

    person_id = models.BigIntegerField(primary_key=True)
    has_tmdb_photo = models.BooleanField(default=False)
    has_kp_photo = models.BooleanField(default=False)
    photo_fetched = models.BooleanField(default=False)
    kp_waiting = models.BooleanField(default=False)


class PersonPhotoMetricDirty(models.Model):
    """People whose photo metric flags need refreshing."""

    person_id = models.BigIntegerField(primary_key=True)


class PersonPhotoGroup(models.Model):
    """Unresolved duplicate-photo groups among root people."""

    source = models.CharField(max_length=4)
    photo_url = models.TextField()
    root_count = models.BigIntegerField(default=0)
    unresolved_count = models.BigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['source', 'photo_url'],
                name='uniq_person_photo_group_source_url',
            ),
        ]
        indexes = [
            models.Index(
                fields=['source', '-root_count', 'photo_url'],
                name='idx_personphotogroup_page',
            ),
        ]


class PersonPhotoGroupDirty(models.Model):
    """Photo URLs whose duplicate-group counters need refreshing."""

    source = models.CharField(max_length=4)
    photo_url = models.TextField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['source', 'photo_url'],
                name='uniq_person_photo_group_dirty_source_url',
            ),
        ]


class PersonPhotoMetricState(models.Model):
    """Compact counters and readiness for person-photo dashboard metrics."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    ready = models.BooleanField(default=False)
    rebuilt_at = models.DateTimeField(null=True, blank=True)
    has_tmdb_photo = models.BigIntegerField(default=0)
    kp_only = models.BigIntegerField(default=0)
    tmdb_none = models.BigIntegerField(default=0)
    no_kp = models.BigIntegerField(default=0)
    tmdb_wait = models.BigIntegerField(default=0)
    all_none = models.BigIntegerField(default=0)
    kp_wait = models.BigIntegerField(default=0)
    all_none_wait = models.BigIntegerField(default=0)
    tmdb_duplicate_groups = models.BigIntegerField(default=0)
    kp_duplicate_groups = models.BigIntegerField(default=0)


class ShowMetricSummary(models.Model):
    """Per-show flags used to maintain compact global catalog aggregates."""

    show_id = models.BigIntegerField(primary_key=True)
    show_type = models.TextField(blank=True, default='')
    show_year = models.IntegerField(null=True, blank=True)
    status = models.TextField(blank=True, default='')
    metrics = ArrayField(models.TextField(), default=list, blank=True)


class ShowMetricSummaryDirty(models.Model):
    """Shows whose global metric flags need to be recalculated."""

    show_id = models.BigIntegerField(primary_key=True)


class ShowMetricAggregate(models.Model):
    """Pre-grouped global catalog counts, maintained from dirty shows."""

    metric_key = models.CharField(max_length=48)
    show_type = models.TextField(blank=True, default='')
    show_year = models.IntegerField(null=True, blank=True)
    status = models.TextField(blank=True, default='')
    value = models.BigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['metric_key', 'show_type', 'show_year', 'status'],
                name='uniq_show_metric_aggregate_dimension',
                nulls_distinct=False,
            ),
        ]


class ShowMetricSummaryState(models.Model):
    """Readiness marker for the one-time catalog summary backfill."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    ready = models.BooleanField(default=False)
    rebuilt_at = models.DateTimeField(null=True, blank=True)


class UserStatsAggregate(models.Model):
    """Per-user, per-period materialized aggregates and detail projections."""

    SCOPE_PERSONAL = 'personal'
    SCOPE_GROUP = 'group'
    SCOPE_CHOICES = (
        (SCOPE_PERSONAL, 'Personal'),
        (SCOPE_GROUP, 'Group'),
    )

    user = models.ForeignKey('ViewUser', on_delete=models.CASCADE, related_name='stats_aggregates')
    scope = models.CharField(max_length=12, choices=SCOPE_CHOICES)
    year = models.IntegerField(null=True, blank=True)
    aggregates = models.JSONField(default=dict)
    details = models.JSONField(default=dict)
    generated_at = models.DateTimeField(auto_now=True)
    ready = models.BooleanField(default=False)
    dirty = models.BooleanField(default=False)
    dirty_version = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'scope', 'year'],
                name='uniq_user_stats_aggregate_period',
                nulls_distinct=False,
            ),
        ]
        indexes = [
            models.Index(
                fields=['id'],
                name='user_stats_dirty_id_idx',
                condition=Q(dirty=True),
            ),
        ]


class WishlistFolder(BaseModel):
    user = models.ForeignKey(ViewUser, on_delete=models.CASCADE, related_name='wishlist_folders')
    name = models.CharField(max_length=100, blank=True)
    icon = models.CharField(max_length=50, default='folder')
    color = models.CharField(max_length=20, default='#60a5fa')
    sort_order = models.IntegerField(default=0)
    is_deleted = models.BooleanField(default=False)

    class Meta:
        verbose_name = 'Wishlist Folder'
        verbose_name_plural = 'Wishlist Folders'
        ordering = ['sort_order', 'id']

    def __str__(self):
        return f'{self.user} - {self.name}'


class WishlistItem(BaseModel):
    user = models.ForeignKey(
        ViewUser, on_delete=models.CASCADE, related_name='wishlist_items', null=True, blank=True
    )
    folder = models.ForeignKey(
        WishlistFolder, on_delete=models.SET_NULL, null=True, blank=True, related_name='items'
    )
    show = models.ForeignKey(Show, on_delete=models.CASCADE)
    sort_order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    include_in_stats = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Wishlist Item'
        verbose_name_plural = 'Wishlist Items'
        ordering = ['-sort_order', '-id']
        indexes = [
            models.Index(
                fields=['folder', 'is_active'],
                name='idx_wl_folder_active',
            ),
            models.Index(
                fields=['user', 'is_active', 'include_in_stats'],
                name='idx_wl_user_stats',
            ),
            models.Index(
                fields=['user', 'show', 'is_active'],
                name='idx_wl_user_show_active',
            ),
            models.Index(
                fields=['show', 'is_active'],
                name='idx_wl_show_active',
            ),
        ]

    def __str__(self):
        folder_name = self.folder.name if self.folder else 'Deleted Folder'
        return f'{self.show.title} in {folder_name}'


class CasinoSpin(BaseModel):
    user = models.ForeignKey(ViewUser, on_delete=models.CASCADE, related_name='casino_spins')
    show = models.ForeignKey(Show, on_delete=models.CASCADE)
    is_deleted = models.BooleanField(default=False)

    class Meta:
        verbose_name = 'Casino Spin'
        verbose_name_plural = 'Casino Spins'
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['user', 'is_deleted', 'created_at'],
                name='idx_casino_user_deleted',
            ),
        ]

    def __str__(self):
        return f'{self.user} - {self.show.title} at {self.created_at}'


class MutedShowNotification(BaseModel):
    user = models.ForeignKey(ViewUser, on_delete=models.CASCADE, related_name='muted_notifications')
    show = models.ForeignKey(Show, on_delete=models.CASCADE, related_name='muted_by_users')
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = ('user', 'show')
        verbose_name = 'Muted Show Notification'
        verbose_name_plural = 'Muted Show Notifications'
        indexes = [
            models.Index(
                fields=['user', 'is_active'],
                name='idx_muted_user_active',
            ),
        ]

    def __str__(self):
        status = 'muted' if self.is_active else 'unmuted'
        return f'{self.user} {status} {self.show.title}'


class RejectedPersonPhoto(BaseModel):
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name='rejected_photos')
    photo_url = models.URLField(max_length=500, db_index=True)

    class Meta:
        unique_together = ('person', 'photo_url')
        verbose_name = 'Rejected Person Photo'
        verbose_name_plural = 'Rejected Person Photos'

    def __str__(self):
        return f'{self.person.name} - {self.photo_url}'


class RuntimeSetting(models.Model):
    class ValueType(models.TextChoices):
        STRING = 'string', 'Text'
        INTEGER = 'integer', 'Integer'
        BOOLEAN = 'boolean', 'Boolean'

    key = models.CharField(max_length=100, unique=True)
    production_value = models.TextField('Production value', blank=True, default='')
    development_value = models.TextField(
        'Local override',
        blank=True,
        help_text='Optional override. Leave empty to use the Production value.',
    )
    value_type = models.CharField(
        max_length=16, choices=ValueType.choices, default=ValueType.STRING
    )
    is_secret = models.BooleanField(default=False)
    description = models.CharField(max_length=255, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('key',)
        verbose_name = 'Runtime setting'
        verbose_name_plural = 'Runtime settings'

    def __str__(self):
        return self.key

    def value_for_environment(self, environment):
        if environment == 'DEV' and self.development_value != '':
            return self.development_value
        return self.production_value

    def typed_value(self, environment):
        value = self.value_for_environment(environment)
        if self.value_type == self.ValueType.INTEGER:
            return int(value)
        if self.value_type == self.ValueType.BOOLEAN:
            return value.strip().lower() in {'1', 'true', 'yes', 'on'}
        return value


class TelegramBackup(models.Model):
    class Status(models.TextChoices):
        UPLOADING = 'uploading', 'Загружается'
        UPLOADED = 'uploaded', 'Загружен'
        FAILED = 'failed', 'Ошибка'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_filename = models.CharField(max_length=255)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    part_count = models.PositiveIntegerField(default=0)
    manifest_message_id = models.BigIntegerField(null=True, blank=True)
    manifest_file_id = models.CharField(max_length=512, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.UPLOADING)
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)
        verbose_name = 'Telegram backup'
        verbose_name_plural = 'Telegram backups'

    def __str__(self):
        return f'{self.source_filename} · {self.created_at:%Y-%m-%d %H:%M:%S}'


class TelegramBackupPart(models.Model):
    backup = models.ForeignKey(
        TelegramBackup,
        on_delete=models.CASCADE,
        related_name='parts',
    )
    part_number = models.PositiveIntegerField()
    filename = models.CharField(max_length=255)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    message_id = models.BigIntegerField()
    file_id = models.CharField(max_length=512)
    file_unique_id = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ('part_number',)
        verbose_name = 'Telegram backup part'
        verbose_name_plural = 'Telegram backup parts'
        constraints = [
            models.UniqueConstraint(
                fields=('backup', 'part_number'),
                name='unique_telegram_backup_part',
            )
        ]

    def __str__(self):
        return f'{self.backup_id} · часть {self.part_number}'
