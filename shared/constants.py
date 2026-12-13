from enum import StrEnum

DATE_FORMAT = '%Y-%m-%d'
DATETIME_FORMAT = f'{DATE_FORMAT} %H:%M:%S'
RATING_VALUES = [i / 2 for i in range(2, 21)]


class RedisQueue(StrEnum):
    UPDATE_DETAILS = 'queue:update_details'
    UPDATE_DURATIONS = 'queue:update_durations'
    PRIORITY_RATINGS_SYNC = 'queue:priority_ratings_sync'
    ERRORS = 'queue:errors'


class RedisLock(StrEnum):
    # Browser sessions are the scarce shared resource.  This lock must only
    # be used by tasks that actually open KinoPub/Chrome sessions.
    KINOPUB_BROWSER = 'kinopub_browser_lock'

    # Bulk catalog writers and the database-wide metrics snapshot are
    # serialized because they scan/update the same Show/Person/ShowCrew rows.
    # This prevents the snapshot from competing with a long write batch.
    CATALOG_WRITES = 'catalog_writes_lock'

    # Kept for reset/diagnostics compatibility with workers running the old
    # release.  New code must not acquire this lock.
    KINOPUB_PARSER_GLOBAL = 'kinopub_parser_global_lock'
    BACKUP = 'backup_lock'
    PROCESS_QUEUES = 'process_queues_lock'
    FETCH_PERSON_PHOTOS = 'fetch_person_photos_lock'
    SYNC_POISKKINO_RATINGS = 'sync_poiskkino_ratings'
    SYNC_IMDB_DATA = 'sync_imdb_data'
    EXTERNAL_RATING_WRITES = 'external_rating_writes'
    ENRICH_TMDB_SHOWS = 'enrich_tmdb_shows_lock'
    TMDB_LIBRARY_IMPORT = 'tmdb_library_import_lock'
    METRICS_SNAPSHOT = 'metrics_snapshot_lock'
    METRICS_CACHE_WARMUP = 'metrics_cache_warmup_lock'


class ParserSessionType(StrEnum):
    MAIN = 'main'
    AUX = 'aux'


class DatePrecision(StrEnum):
    EXACT = 'exact'
    MONTH = 'month'
    YEAR = 'year'
    UNKNOWN = 'unknown'


class TaskRunStatus(StrEnum):
    QUEUED = 'QUEUED'
    RUNNING = 'RUNNING'
    SUCCESS = 'SUCCESS'
    FAILURE = 'FAILURE'
    STOPPED = 'STOPPED'


PROFESSIONS_MAPPING_RU = {
    'Актёр': ['актеры', 'Актер', 'В ролях', 'Actor', 'actor', 'Acting'],
    'Актёр дубляжа': ['актеры дубляжа', 'voiceover', 'Voice'],
    'Режиссёр': [
        'режиссеры',
        'Режиссер',
        'Создатель',
        'Режиссёр',
        'Director',
        'director',
        'Directing',
    ],
    'Продюссер': [
        'продюсеры',
        'Producer',
        'producer',
        'Executive Producer',
        'Production',
    ],
    'Сценарист': ['сценаристы', 'Writer', 'writer', 'Writing', 'Screenplay', 'Author'],
    'Художник': ['художники', 'Designer', 'designer', 'Art', 'design'],
    'Монтажёр': ['монтажеры', 'Editor', 'editor', 'Editing'],
    'Оператор': [
        'операторы',
        'Operator',
        'operator',
        'Camera',
        'Director of Photography',
    ],
    'Композитор': [
        'композиторы',
        'Composer',
        'composer',
        'Sound',
        'Original Music Composer',
    ],
}

PROFESSIONS_MAPPING_EN = {
    'Actor': ['actor', 'Actor', 'voice_actor', 'Acting'],
    'Dubbing actor': ['voiceover', 'Voice'],
    'Director': ['director', 'Director', 'Directing'],
    'Producer': ['producer', 'Producer', 'Executive Producer', 'Production'],
    'Writer': ['writer', 'Writer', 'Writing', 'Screenplay', 'Author'],
    'Designer': ['designer', 'Designer', 'design', 'Art'],
    'Editor': ['editor', 'Editor', 'Editing'],
    'Operator': ['operator', 'Operator', 'Camera', 'Director of Photography'],
    'Composer': ['composer', 'Composer', 'Sound', 'Original Music Composer'],
}

PROFESSION_TRANS_MAP = {
    'Актёр': 'Actor',
    'Актёр дубляжа': 'Dubbing actor',
    'Режиссёр': 'Director',
    'Продюссер': 'Producer',
    'Сценарист': 'Writer',
    'Художник': 'Designer',
    'Монтажёр': 'Editor',
    'Оператор': 'Operator',
    'Композитор': 'Composer',
}

PROFESSIONS_PLURAL_MAP_RU = {
    'Актёр': 'Актёры',
    'Актёр дубляжа': 'Актёры дубляжа',
    'Режиссёр': 'Режиссёры',
    'Продюссер': 'Продюссеры',
    'Сценарист': 'Сценаристы',
    'Художник': 'Художники',
    'Монтажёр': 'Монтажёры',
    'Оператор': 'Операторы',
    'Композитор': 'Композиторы',
    'Создатель': 'Создатели',
    'Другое': 'Другие',
}

RAW_TO_NORMALIZED_RU = {raw: norm for norm, raws in PROFESSIONS_MAPPING_RU.items() for raw in raws}
RAW_TO_NORMALIZED_EN = {raw: norm for norm, raws in PROFESSIONS_MAPPING_EN.items() for raw in raws}

ACTOR_ROLES = PROFESSIONS_MAPPING_RU['Актёр'] + PROFESSIONS_MAPPING_EN['Actor']
DIRECTOR_ROLES = PROFESSIONS_MAPPING_RU['Режиссёр'] + PROFESSIONS_MAPPING_EN['Director']
WRITER_ROLES = PROFESSIONS_MAPPING_RU['Сценарист'] + PROFESSIONS_MAPPING_EN['Writer']
PRODUCER_ROLES = PROFESSIONS_MAPPING_RU['Продюссер'] + PROFESSIONS_MAPPING_EN['Producer']

GENRES_MAPPING = {
    'Короткометражка': ['короткометражка', 'Короткометражка'],
    'Ток-шоу': ['ток-шоу', 'Ток-шоу'],
    'Документальный': ['документальный', 'Документальный'],
    'Детектив': ['детектив', 'Детектив'],
    'Приключения': ['приключения', 'Приключения'],
    'Семейный': ['семейный', 'Семейный'],
    'Триллер': ['триллер', 'Триллер'],
    'Драма': ['драма', 'Драма'],
    'Комедия': ['комедия', 'Комедия'],
    'История': ['история', 'История', 'Исторический'],
    'Ужасы': ['ужасы', 'Ужасы'],
    'Эротика': ['для взрослых', 'Эротика'],
    'Военный': ['военный', 'Военный', 'Война и Политика', 'война и политика'],
    'Мультфильм': ['мультфильм', 'Мультфильм'],
    'Мюзикл': ['мюзикл', 'Мюзикл', 'Музыкальный'],
    'Концерт': ['концерт'],
    'Нуар': ['фильм-нуар', 'Нуар'],
    'Музыка': ['музыка', 'Музыка'],
    'Боевик': ['боевик', 'Боевик', 'Боевик и Приключения'],
    'Вестерн': ['вестерн', 'Вестерн'],
    'Мелодрама': ['мелодрама', 'Мелодрама'],
    'Новости': ['новости', 'Новости'],
    'Спорт': ['спорт', 'Спорт'],
    'Биография': ['биография', 'Биография'],
    'Детский': ['детский', 'Детский'],
    'Фантастика': ['фантастика', 'Фантастика', 'НФ и Фэнтези'],
    'Церемония': ['церемония'],
    'Реалити-шоу': ['реальное ТВ', 'Реалити-шоу'],
    'Аниме': ['аниме', 'Аниме'],
    'Криминал': ['криминал', 'Криминал'],
    'Фэнтези': ['фэнтези', 'Фэнтези'],
    'ТВ фильм': ['ТВ фильм', 'телевизионный фильм', 'ТВ-фильм', 'телефильм'],
    'Игра': ['игра', 'Игра'],
    'Мыльная опера': ['мыльная опера', 'Мыльная опера'],
    'Он и она': ['Он и она'],
    'Интеллектуальные': ['Интелектуальные'],
    'K-pop': ['K-pop'],
    'New Age': ['New Age'],
    'Industrial': ['Industrial'],
    'Easy Listening': ['Easy Listening'],
    'Trip-Hop': ['Trip-Hop'],
    'Кулинария': ['Кулинария'],
    'Reggae': ['Reggae'],
    'Chillout': ['Chillout'],
    'Latin': ['Latin'],
    'World': ['World'],
    'Развлекательные': ['Развлекательные'],
    'Обучающее видео': ['Обучающее видео'],
    'Пришельцы': ['Пришельцы'],
    'Курсы': ['Курсы'],
    'Вселенная': ['Вселенная'],
    'Мода': ['Мода'],
    'Лженаука': ['Лженаука'],
    'Физиология': ['Физиология'],
    'Экология': ['Экология'],
    'Выживание': ['Выживание'],
    'Бизнес': ['Бизнес'],
    'Золото': ['Золото'],
    'Психология': ['Психология'],
    'Строительство': ['Строительство'],
    'Хобби': ['Хобби'],
    'Автомобили': ['Автомобили'],
    'Религия': ['Религия'],
    'Открытия': ['Открытия'],
    'Флот': ['Флот'],
    'Авиация': ['Авиация'],
    'Фотография': ['Фотография'],
    'Океан': ['Океан'],
    'Техника': ['Техника'],
    'Наука': ['Наука'],
    'Все обо всем': ['Все обо всем'],
    'Катастрофы': ['Катастрофы'],
    'Литература': ['Литература'],
    'Знаменитости': ['Знаменитости'],
    'Downtempo': ['Downtempo'],
    'Dance': ['Dance'],
    'Country': ['Country'],
    'Кино': ['Кино'],
    'Путешествия': ['Путешествия'],
    'Trance': ['Trance'],
    'Искусство': ['Искусство'],
    'Progressive': ['Progressive'],
    'Космос': ['Космос'],
    'Политика': ['Политика'],
    'Opera': ['Opera'],
    'Балет': ['Балет'],
    'Instrumental': ['Instrumental'],
    'Classical': ['Classical'],
    'Природа': ['Природа'],
    'Мир животных': ['Мир животных'],
    'Jazz': ['Jazz'],
    'Blues': ['Blues'],
    'House': ['House'],
    'Hip-Hop/Rap': ['Hip-Hop/Rap'],
    'Indie': ['Indie'],
    'R&B/Soul': ['R&B/Soul'],
    'Electronic': ['Electronic'],
    'Metal': ['Metal'],
    'Pop': ['Pop'],
    'Rock': ['Rock'],
    'Folk': ['Folk'],
    'Vocal': ['Vocal'],
    'Alternative': ['Alternative'],
    'Оружие / Война': ['Оружие / Война'],
    'Дорама': ['Дорама'],
    'IT технологии': ['IT технологии'],
    'Водевиль': ['Водевиль'],
    'Стендап': ['Стендап'],
    'Спектакль': ['Спектакль'],
    'Люди': ['Люди'],
    'Аномалии': ['Аномалии'],
    'Мистика': ['Мистика'],
    'Расследование': ['Расследование'],
    'Здоровье и медицина': ['Здоровье и медицина'],
    'Эксклюзив': ['Эксклюзив'],
}

RAW_TO_NORMALIZED_GENRE = {raw: norm for norm, raws in GENRES_MAPPING.items() for raw in raws}

RAW_TO_NORMALIZED_COUNTRY = {
    'Afghanistan': 'Афганистан',
    'Albania': 'Албания',
    'Algeria': 'Алжир',
    'American Samoa': 'Американское Самоа',
    'Andorra': 'Андорра',
    'Angola': 'Ангола',
    'Anguilla': 'Ангилья',
    'Antarctica': 'Антарктида',
    'Antigua and Barbuda': 'Антигуа и Барбуда',
    'Argentina': 'Аргентина',
    'Armenia': 'Армения',
    'Aruba': 'Аруба',
    'Australia': 'Австралия',
    'Austria': 'Австрия',
    'Azerbaijan': 'Азербайджан',
    'Bahamas': 'Багамы',
    'Bahrain': 'Бахрейн',
    'Bangladesh': 'Бангладеш',
    'Barbados': 'Барбадос',
    'Belarus': 'Беларусь',
    'Belgium': 'Бельгия',
    'Belize': 'Белиз',
    'Benin': 'Бенин',
    'Bermuda': 'Бермуды',
    'Bhutan': 'Бутан',
    'Bolivia': 'Боливия',
    'Bosnia and Herzegovina': 'Босния и Герцеговина',
    'Botswana': 'Ботсвана',
    'Bouvet Island': 'Остров Буве',
    'Brazil': 'Бразилия',
    'British Indian Ocean Territory': 'Британская территория в Индийском океане',
    'British Virgin Islands': 'Виргинские Острова (Великобритания)',
    # Display-level aliases. Source country rows remain separate in the DB;
    # these mappings only prevent the metadata metric and UI from treating
    # known translations/spellings as different logical countries.
    'Американские Виргинские острова': 'Виргинские Острова (США)',
    'Виргинские Острова': 'Виргинские Острова (США)',
    'U.S. Virgin Islands': 'Виргинские Острова (США)',
    'U.S. Outlying Islands': 'Внешние малые острова США',
    'United States': 'США',
    'Hong Kong SAR China': 'Гонконг',
    'Democratic Republic of the Congo (Kinshasa)': 'Конго (ДРК)',
    'Republic of the Congo (Brazzaville)': 'Конго',
    'Trinidad & Tobago': 'Тринидад и Тобаго',
    'Palestinian Territories': 'Палестина',
    'Kyrgyzstan': 'Кыргызстан',
    'Syria': 'Сирия',
    'Laos': 'Лаос',
    'Bosnia & Herzegovina': 'Босния и Герцеговина',
    'Macau SAR China': 'Макао',
    'Faroe Islands': 'Фарерские острова',
    'Côte d’Ivoire': 'Кот-д’Ивуар',
    'Vatican City': 'Ватикан',
    'Brunei': 'Бруней',
    'Myanmar (Burma)': 'Мьянма',
    'Réunion': 'Реюньон',
    'Brunei Darussalam': 'Бруней',
    'Bulgaria': 'Болгария',
    'Burkina Faso': 'Буркина-Фасо',
    'Burma': 'Мьянма',
    'Burundi': 'Бурунди',
    'Cambodia': 'Камбоджа',
    'Cameroon': 'Камерун',
    'Canada': 'Канада',
    'Cape Verde': 'Кабо-Верде',
    'Cayman Islands': 'Каймановы Острова',
    'Central African Republic': 'ЦАР',
    'Chad': 'Чад',
    'Chile': 'Чили',
    'China': 'Китай',
    'Christmas Island': 'Остров Рождества',
    'Cocos Islands': 'Кокосовые острова',
    'Colombia': 'Колумбия',
    'Comoros': 'Коморы',
    'Congo': 'Конго',
    'Cook Islands': 'Острова Кука',
    'Costa Rica': 'Коста-Рика',
    "Cote D'Ivoire": 'Кот-д’Ивуар',
    'Croatia': 'Хорватия',
    'Cuba': 'Куба',
    'Cyprus': 'Кипр',
    'Czech Republic': 'Чехия',
    'Czechoslovakia': 'Чехословакия',
    'Denmark': 'Дания',
    'Djibouti': 'Джибути',
    'Dominica': 'Доминика',
    'Dominican Republic': 'Доминикана',
    'East Germany': 'Германия',
    'East Timor': 'Восточный Тимор',
    'Ecuador': 'Эквадор',
    'Egypt': 'Египет',
    'El Salvador': 'Сальвадор',
    'Equatorial Guinea': 'Экваториальная Гвинея',
    'Eritrea': 'Эритрея',
    'Estonia': 'Эстония',
    'Ethiopia': 'Эфиопия',
    'Faeroe Islands': 'Фарерские острова',
    'Falkland Islands': 'Фолклендские острова',
    'Fiji': 'Фиджи',
    'Finland': 'Финляндия',
    'France': 'Франция',
    'French Guiana': 'Французская Гвиана',
    'French Polynesia': 'Французская Полинезия',
    'French Southern Territories': 'Французские Южные территории',
    'Gabon': 'Габон',
    'Gambia': 'Гамбия',
    'Georgia': 'Грузия',
    'Germany': 'Германия',
    'Ghana': 'Гана',
    'Gibraltar': 'Гибралтар',
    'Greece': 'Греция',
    'Grenada': 'Гренада',
    'Greenland': 'Гренландия',
    'Guadaloupe': 'Гваделупа',
    'Guam': 'Гуам',
    'Guatemala': 'Гватемала',
    'Guinea': 'Гвинея',
    'Guinea-Bissau': 'Гвинея-Бисау',
    'Guyana': 'Гайана',
    'Haiti': 'Гаити',
    'Heard and McDonald Islands': 'Острова Херд и Макдональд',
    'Holy See': 'Ватикан',
    'Honduras': 'Гондурас',
    'Hong Kong': 'Гонконг',
    'Hungary': 'Венгрия',
    'Iceland': 'Исландия',
    'India': 'Индия',
    'Indonesia': 'Индонезия',
    'Iran': 'Иран',
    'Iraq': 'Ирак',
    'Ireland': 'Ирландия',
    'Israel': 'Израиль',
    'Italy': 'Италия',
    'Jamaica': 'Ямайка',
    'Japan': 'Япония',
    'Jordan': 'Иордания',
    'Kazakhstan': 'Казахстан',
    'Kenya': 'Кения',
    'Kiribati': 'Кирибати',
    'Kosovo': 'Косово',
    'Kuwait': 'Кувейт',
    'Kyrgyz Republic': 'Кыргызстан',
    "Lao People's Democratic Republic": 'Лаос',
    'Latvia': 'Латвия',
    'Lebanon': 'Ливан',
    'Lesotho': 'Лесото',
    'Liberia': 'Либерия',
    'Libyan Arab Jamahiriya': 'Ливия',
    'Liechtenstein': 'Лихтенштейн',
    'Lithuania': 'Литва',
    'Luxembourg': 'Люксембург',
    'Macao': 'Макао',
    'Macedonia': 'Северная Македония',
    'Madagascar': 'Мадагаскар',
    'Malawi': 'Малави',
    'Malaysia': 'Малайзия',
    'Maldives': 'Мальдивы',
    'Mali': 'Мали',
    'Malta': 'Мальта',
    'Marshall Islands': 'Маршалловы Острова',
    'Martinique': 'Мартиника',
    'Mauritania': 'Мавритания',
    'Mauritius': 'Маврикий',
    'Mayotte': 'Майотта',
    'Mexico': 'Мексика',
    'Micronesia': 'Микронезия',
    'Moldova': 'Молдавия',
    'Monaco': 'Монако',
    'Mongolia': 'Монголия',
    'Montenegro': 'Черногория',
    'Montserrat': 'Монтсеррат',
    'Morocco': 'Марокко',
    'Mozambique': 'Мозамбик',
    'Myanmar': 'Мьянма',
    'Namibia': 'Намибия',
    'Nauru': 'Науру',
    'Nepal': 'Непал',
    'Netherlands': 'Нидерланды',
    'Netherlands Antilles': 'Антильские Острова',
    'New Caledonia': 'Новая Каледония',
    'New Zealand': 'Новая Зеландия',
    'Nicaragua': 'Никарагуа',
    'Niger': 'Нигер',
    'Nigeria': 'Нигерия',
    'Niue': 'Ниуэ',
    'Norfolk Island': 'Остров Норфолк',
    'North Korea': 'Северная Корея',
    'Northern Ireland': 'Великобритания',
    'Northern Mariana Islands': 'Северные Марианские Острова',
    'Norway': 'Норвегия',
    'Oman': 'Оман',
    'Pakistan': 'Пакистан',
    'Palau': 'Палау',
    'Palestinian Territory': 'Палестина',
    'Panama': 'Панама',
    'Papua New Guinea': 'Папуа — Новая Гвинея',
    'Paraguay': 'Парагвай',
    'Peru': 'Перу',
    'Philippines': 'Филиппины',
    'Pitcairn Island': 'Острова Питкэрн',
    'Poland': 'Польша',
    'Portugal': 'Португалия',
    'Puerto Rico': 'Пуэрто Рико',
    'Qatar': 'Катар',
    'Reunion': 'Реюньон',
    'Romania': 'Румыния',
    'Russia': 'Россия',
    'Rwanda': 'Руанда',
    'Samoa': 'Самоа',
    'San Marino': 'Сан-Марино',
    'Sao Tome and Principe': 'Сан-Томе и Принсипи',
    'Saudi Arabia': 'Саудовская Аравия',
    'Senegal': 'Сенегал',
    'Serbia': 'Сербия',
    'Serbia and Montenegro': 'Сербия и Черногория',
    'Seychelles': 'Сейшелы',
    'Sierra Leone': 'Сьерра-Леоне',
    'Singapore': 'Сингапур',
    'Slovakia': 'Словакия',
    'Slovenia': 'Словения',
    'Solomon Islands': 'Соломоновы Острова',
    'Somalia': 'Сомали',
    'South Africa': 'ЮАР',
    'South Georgia and the South Sandwich Islands': 'Южная Георгия и Южные Сандвичевы Острова',
    'South Korea': 'Южная Корея',
    'South Sudan': 'Южный Судан',
    'Soviet Union': 'СССР',
    'Spain': 'Испания',
    'Sri Lanka': 'Шри-Ланка',
    'St. Helena': 'Остров Святой Елены',
    'St. Kitts and Nevis': 'Сент-Китс и Невис',
    'St. Lucia': 'Сент-Люсия',
    'St. Pierre and Miquelon': 'Сен-Пьер и Микелон',
    'St. Vincent and the Grenadines': 'Сент-Винсент и Гренадины',
    'Sudan': 'Судан',
    'Suriname': 'Суринам',
    'Svalbard & Jan Mayen Islands': 'Шпицберген и Ян-Майен',
    'Swaziland': 'Эсватини',
    'Sweden': 'Швеция',
    'Switzerland': 'Швейцария',
    'Syrian Arab Republic': 'Сирия',
    'Taiwan': 'Тайвань',
    'Tajikistan': 'Таджикистан',
    'Tanzania': 'Танзания',
    'Thailand': 'Таиланд',
    'Timor-Leste': 'Восточный Тимор',
    'Тимор-Лесте': 'Восточный Тимор',
    'Togo': 'Того',
    'Tokelau': 'Токелау',
    'Tonga': 'Тонга',
    'Trinidad and Tobago': 'Тринидад и Тобаго',
    'Tunisia': 'Тунис',
    'Turkey': 'Турция',
    'Turkmenistan': 'Туркменистан',
    'Turks and Caicos Islands': 'Теркс и Кайкос',
    'Tuvalu': 'Тувалу',
    'US Virgin Islands': 'Виргинские Острова (США)',
    'Uganda': 'Уганда',
    'Ukraine': 'Украина',
    'United Arab Emirates': 'ОАЭ',
    'United Kingdom': 'Великобритания',
    'United States Minor Outlying Islands': 'Внешние малые острова США',
    'United States of America': 'США',
    'Uruguay': 'Уругвай',
    'Uzbekistan': 'Узбекистан',
    'Vanuatu': 'Вануату',
    'Venezuela': 'Венесуэла',
    'Vietnam': 'Вьетнам',
    'Wallis and Futuna Islands': 'Уоллис и Футуна',
    'Western Sahara': 'Западная Сахара',
    'Yemen': 'Йемен',
    'Yugoslavia': 'Югославия',
    'Zaire': 'Заир',
    'Zambia': 'Замбия',
    'Zimbabwe': 'Зимбабве',
    'Босния': 'Босния и Герцеговина',
    'Босния-Герцеговина': 'Босния и Герцеговина',
    'Вьетнам Северный': 'Северный Вьетнам',
    'Германия (ГДР)': 'Германия',
    'Германия (ФРГ)': 'Германия',
    'Доминика': 'Доминикана',
    'Доминиканская Республика': 'Доминикана',
    'Корея': 'Южная Корея',
    'Корея Северная': 'Северная Корея',
    'Корея Южная': 'Южная Корея',
    'Македония': 'Северная Македония',
    'Югославия (ФР)': 'Югославия',
}


PERMANENT_ADMIN_IDS = frozenset({396978030})


class UserRole(StrEnum):
    GUEST = 'guest'
    VIEWER = 'viewer'
    ADMIN = 'admin'


class ShowType(StrEnum):
    SERIES = 'serial'
    MOVIE = 'movie'
    MOVIE_3D = '3d'
    DOCUMENTARY_MOVIE = 'documovie'
    DOCUMENTARY_SERIES = 'docuserial'
    TV_SHOW = 'tvshow'
    CONCERT = 'concert'


SHOW_TYPE_MAPPING = {
    ShowType.SERIES: 'Series',
    ShowType.MOVIE: 'Movie',
    ShowType.CONCERT: 'Concert',
    ShowType.DOCUMENTARY_MOVIE: 'Documentary Movie',
    ShowType.DOCUMENTARY_SERIES: 'Documentary Series',
    ShowType.TV_SHOW: 'TV Show',
    ShowType.MOVIE_3D: '3D Movie',
}

SHOW_TYPE_DISPLAY_RU = {
    'Series': 'Сериал',
    'Movie': 'Фильм',
    'Concert': 'Концерт',
    'Documentary Movie': 'Док. фильм',
    'Documentary Series': 'Док. сериал',
    'TV Show': 'ТВ-шоу',
    '3D Movie': '3D фильм',
}

SHOW_STATUS_DISPLAY_RU = {
    'Finished': 'Завершен',
    'Ongoing': 'В эфире',
    'Filming': 'Съемки',
    'Post Production': 'Постпродакшен',
    'Pre Production': 'Препродакшен',
}

SHOW_TYPES_TRACKED_VIA_NEW_EPISODES = [
    ShowType.SERIES,
    ShowType.DOCUMENTARY_SERIES,
    ShowType.TV_SHOW,
]

SERIES_TYPES = [SHOW_TYPE_MAPPING[t] for t in SHOW_TYPES_TRACKED_VIA_NEW_EPISODES]


SHOW_STATUS_MAPPING = {
    'окончен': 'Finished',
    'в эфире': 'Ongoing',
    'COMPLETED': 'Finished',
    'completed': 'Finished',
    'FILMING': 'Filming',
    'filming': 'Filming',
    'POST_PRODUCTION': 'Post Production',
    'post-production': 'Post Production',
    'PRE_PRODUCTION': 'Pre Production',
    'pre-production': 'Pre Production',
    'UNKNOWN': None,
}


MONTHS_MAP = {
    'Январь': '01',
    'January': '01',
    'Февраль': '02',
    'February': '02',
    'Март': '03',
    'March': '03',
    'Апрель': '04',
    'April': '04',
    'Май': '05',
    'May': '05',
    'Июнь': '06',
    'June': '06',
    'Июль': '07',
    'July': '07',
    'Август': '08',
    'August': '08',
    'Сентябрь': '09',
    'September': '09',
    'Октябрь': '10',
    'October': '10',
    'Ноябрь': '11',
    'November': '11',
    'Декабрь': '12',
    'December': '12',
}
