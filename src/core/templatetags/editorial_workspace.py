"""Main navigation for the active editorial workspace."""

from django import template

from core.editorial_dashboard import active_editorial_role, build_editorial_queues

register = template.Library()


@register.simple_tag(takes_context=True)
def editorial_sidebar(context):
    request = context.get("request")
    if request is None or not active_editorial_role(request):
        return None
    # The dashboard has already computed its queues and selected state.
    workspace = context.get("editorial_sidebar_data")
    if workspace is not None:
        return workspace
    # Other administrative pages use the same counts, but do not select a
    # queue or interpret their unrelated query-string parameters.
    return build_editorial_queues(request)
