"""Render an authorized answer link, preserving a review-page one-click token."""

from django import template

register = template.Library()


@register.simple_tag
def render_review_answer(answer, access_code=None, edited=False):
    return answer.render_answer(edited=edited, access_code=access_code)
