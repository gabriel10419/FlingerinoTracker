"""Game names as shown by emulators."""
import re

# '(Disc 1)', '[Disc 2 of 3 - Bonus]', '(Disco 1)', '[ディスク1/2]', but not '(Bonus Disc)' or 'Demo Disc 2'
_DISC = re.compile(
    r'\s*[(\[（【]\s*(?:disco|dis[ck]|cd|dvd|ディスク)[\s\-#.]*(?:\d+|[a-f]|i{1,3}|iv)'
    r'(?:\s*(?:of|de|/)\s*\d+)?(?:\s*[-–:,][^)\]）】]*)?\s*[)\]）】]', re.IGNORECASE)


def without_disc(name):
    """All discs of a game are the same game."""
    return re.sub(r'\s+', ' ', _DISC.sub('', name)).strip() or name


def normalize_title(text):
    return re.sub(r'\s+', ' ', text).strip().lower()
