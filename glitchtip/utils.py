import random
import string

from django.conf import settings


def get_random_string(length=16):
    letters = string.ascii_lowercase
    result_str = "".join(random.choice(letters) for i in range(length))
    return result_str


def absolute_url(path: str) -> str:
    """Prefix a path from reverse(), which already holds BASE_PATH, with GLITCHTIP_URL's origin."""
    url = settings.GLITCHTIP_URL
    return f"{url.scheme}://{url.netloc}{path}"
