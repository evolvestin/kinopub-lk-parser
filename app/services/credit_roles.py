from shared.constants import PROFESSION_TRANS_MAP, RAW_TO_NORMALIZED_EN, RAW_TO_NORMALIZED_RU


def credit_role(job):
    name = (job or '').strip().casefold()
    if name in ('director', 'режиссёр', 'режиссер'):
        return 'director'
    if name in ('writer', 'screenplay', 'teleplay', 'story', 'сценарист'):
        return 'writer'
    normalized = {raw.casefold(): value for raw, value in RAW_TO_NORMALIZED_EN.items()}
    normalized.update({
        raw.casefold(): PROFESSION_TRANS_MAP[value]
        for raw, value in RAW_TO_NORMALIZED_RU.items() if value in PROFESSION_TRANS_MAP
    })
    return normalized.get(name, name).casefold()[:100] or None
