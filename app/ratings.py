"""Content ratings as ages, so two ratings from different systems can be compared.

age(r) is the youngest viewer a rating is meant for. None = unknown (no rating, "Not Rated",
or a code we don't know); unknown is never treated as kid-safe.
"""
import re

AGES = {
    # US TV
    'TV-Y': 0, 'TV-G': 0, 'TV-Y7': 7, 'TV-Y7-FV': 7, 'TV-PG': 8, 'TV-14': 14, 'TV-MA': 17,
    # US film
    'G': 0, 'PG': 8, 'PG-13': 13, 'R': 17, 'NC-17': 18,
}
# Each rating system least to most strict; a hold writes a rating from the item's own system.
FILM = ['G', 'PG', 'PG-13', 'R', 'NC-17']
TV = ['TV-Y', 'TV-G', 'TV-Y7', 'TV-Y7-FV', 'TV-PG', 'TV-14', 'TV-MA']
UNKNOWN = {'', 'NR', 'NOT RATED', 'UNRATED', 'APPROVED', 'PASSED', 'NONE'}


def age(rating):
    if not rating:
        return None
    r = rating.strip().upper()
    if r in UNKNOWN:
        return None
    if r in AGES:
        return AGES[r]
    # Plex writes non-US ratings as "gb/15", "de/12", "au/MA 15+", ...
    m = re.match(r'^[a-z]{2}/(.+)$', rating.strip(), re.I)
    if m:
        inner = m.group(1).upper()
        if inner in AGES:
            return AGES[inner]
        if inner in ('U', 'G', 'L', 'AL', '0', 'TP', 'ALL'):
            return 0
        n = re.search(r'(\d{1,2})', inner)
        if n:
            return int(n.group(1))
    return None


def stricter(a, b):
    """The stricter of two ratings (by age); unknowns lose to knowns."""
    aa, ab = age(a), age(b)
    if aa is None:
        return b
    if ab is None:
        return a
    return a if aa >= ab else b


def looser(new, old):
    """True when `new` lets in younger viewers than `old` (both known)."""
    an, ao = age(new), age(old)
    return an is not None and ao is not None and an < ao


def ladder(kind):
    """The rating system a movie, show or episode is rated in."""
    return FILM if kind == 'movie' else TV
