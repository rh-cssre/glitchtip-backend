"""django-prometheus middleware run on the event loop; see glitchtip.middleware.

Every hook only updates in-process (or mmap-backed multiprocess) metrics.
"""

from django_prometheus import middleware

from glitchtip.middleware import InlineMiddleware


class PrometheusBeforeMiddleware(
    InlineMiddleware, middleware.PrometheusBeforeMiddleware
):
    pass


class PrometheusAfterMiddleware(InlineMiddleware, middleware.PrometheusAfterMiddleware):
    async def aprocess_view(self, request, view_func, *view_args, **view_kwargs):
        return super().process_view(request, view_func, *view_args, **view_kwargs)

    async def aprocess_template_response(self, request, response):
        return super().process_template_response(request, response)
