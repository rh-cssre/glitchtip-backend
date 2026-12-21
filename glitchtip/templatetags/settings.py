from django import template
from django.conf import settings

from glitchtip.utils import absolute_url

register = template.Library()

register.filter("absolute_url", absolute_url)


@register.simple_tag()
def get_domain():
    return settings.GLITCHTIP_URL.geturl()
