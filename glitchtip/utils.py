import random
import string

from django.conf import settings


def get_random_string(length=16):
    letters = string.ascii_lowercase
    result_str = "".join(random.choice(letters) for i in range(length))
    return result_str


def absolute_url(path: str) -> str:
    """Prefix a URL path with GLITCHTIP_URL.

    reverse(), {% url %} and {% static %} hold BASE_PATH only while a script
    prefix is set, as it is in a request but not in a worker. A path that
    already holds it gets only GLITCHTIP_URL's origin, so BASE_PATH appears once.
    """
    url = settings.GLITCHTIP_URL
    base_path = (settings.FORCE_SCRIPT_NAME or "").rstrip("/")
    if base_path and (path == base_path or path.startswith(base_path + "/")):
        return f"{url.scheme}://{url.netloc}{path}"
    return url.geturl().rstrip("/") + path
