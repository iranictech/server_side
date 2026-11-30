from django import template
from core.gold_workflow_role_matrix import available

register = template.Library()


@register.simple_tag(takes_context=True)
def can_configure_role_matrix(context):
    return available(context.get("request"))
