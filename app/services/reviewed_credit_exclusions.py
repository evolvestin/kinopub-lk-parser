"""Source credits independently verified to belong to a different person.

Keys use TMDB media type, title ID, person ID and credit kind. Keep entries
specific to the source credit so other work by the person remains importable.
"""

TMDB_CREDIT_EXCLUSIONS = {
    # Philip Williams, Dr Arthur Fulmine in Peppergrass is the Toronto actor.
    # His agency's resume lists the role at
    # https://www.stage32.com/sites/stage32.com/files/resumes/2825820655499357449_16307292727403.pdf
    # TMDB person 3302848 also includes a 1920 film credit of the same name.
    ("movie", 896125, 3302848, "cast"),
}


def is_excluded_tmdb_credit(media_type, show_tmdb_id, person_tmdb_id, kind):
    return (media_type, show_tmdb_id, person_tmdb_id, kind) in TMDB_CREDIT_EXCLUSIONS
