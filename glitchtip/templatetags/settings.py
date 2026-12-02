from django import template
from django.conf import settings

from glitchtip.utils import glitchtip_origin

register = template.Library()


@register.simple_tag()
def get_domain():
    return settings.GLITCHTIP_URL.geturl()


@register.simple_tag()
def get_origin():
    """The prefix for {% url %} and {% static %}, which already hold BASE_PATH."""
    return glitchtip_origin()
