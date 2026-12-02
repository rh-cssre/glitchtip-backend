import random
import string

from django.conf import settings


def get_random_string(length=16):
    letters = string.ascii_lowercase
    result_str = "".join(random.choice(letters) for i in range(length))
    return result_str


def glitchtip_origin() -> str:
    """GLITCHTIP_URL without its path, which holds BASE_PATH."""
    url = settings.GLITCHTIP_URL
    return f"{url.scheme}://{url.netloc}"


def absolute_url(path: str) -> str:
    """Prefix a path that already holds BASE_PATH, such as one from reverse() or the request, with GLITCHTIP_URL's origin."""
    return glitchtip_origin() + path
