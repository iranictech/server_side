from django import template
from core.gold_operation_permissions import can_operation, can_manage_operations

register = template.Library()


@register.simple_tag(takes_context=True)
def gold_can_operation(context, code):
    return can_operation(context.get("request"), code)


@register.simple_tag(takes_context=True)
def gold_can_manage_operations(context):
    return can_manage_operations(context.get("request"))


@register.simple_tag(takes_context=True)
def gold_granted_workflow_stages(context):
    from core.gold_workflow_operations import stage_links

    return stage_links(context.get("request"))


@register.simple_tag(takes_context=True)
def gold_can_editor_action(context, article, action):
    from core.gold_editor_assignment_permissions import editor_action_allowed

    return editor_action_allowed(context.get("request"), article, action)
