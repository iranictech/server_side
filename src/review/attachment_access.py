"""Access policy for a review answer attachment, not just its unguessable file ID.

Mirror the audiences of the existing review templates. An explicit one-click
credential is separate from the file UUID and belongs to a review assignment.
"""

from review import models
from review.const import ReviewerDecisions as RD
from submission import models as submission_models


def _reviewer_access(article, attachment, visible_version, assignments):
    """Own original response or an expressly shared, visible response."""
    target = attachment.answer.assignment
    assignments = assignments.filter(date_declined__isnull=True).exclude(
        decision=RD.DECISION_WITHDRAWN.value
    )
    if (
        article.stage in submission_models.REVIEW_ACCESSIBLE_STAGES
        and not attachment.edited
        and assignments.filter(pk=target.pk).exists()
    ):
        return "reviewer"
    if not visible_version:
        return None
    if article.journal.get_setting(
        "general", "display_completed_reviews_in_additional_rounds"
    ):
        previous = article.completed_reviews_with_decision_previous_rounds
        if (
            previous.filter(pk=target.pk).exists()
            and article.stage in submission_models.REVIEW_ACCESSIBLE_STAGES
            and assignments.filter(
                review_round=article.current_review_round_object(),
                is_complete=False,
                date_complete__isnull=True,
            ).exists()
        ):
            return "shared"
    if (
        article.reviews_shared
        and article.journal.get_setting("general", "enable_share_reviews_decision")
        and article.completed_reviews_with_decision.filter(pk=target.pk).exists()
        and article.completed_reviews_with_decision.filter(
            pk__in=assignments.values("pk"),
        ).exists()
    ):
        return "shared"
    return None


def attachment_access(request, attachment):
    """Return authorized audience, or None. No access by UUID alone."""
    answer = attachment.answer
    assignment = answer.assignment
    article = assignment.article
    journal = getattr(request, "journal", None)
    if (
        journal is None
        or journal.pk != article.journal_id
        or not attachment.file
        or attachment.file.article_id != article.pk
    ):
        return None

    # Match the author's/shared/public templates: edited content supersedes
    # the original, including when an edited answer has no replacement file.
    visible_version = answer.author_can_see and attachment.edited == bool(
        answer.edited_answer
    )
    if (
        visible_version
        and article.is_published
        and not journal.disable_front_end
        and assignment.decision != RD.DECISION_WITHDRAWN.value
        and article.public_reviews.filter(pk=assignment.pk).exists()
    ):
        return "public"

    user = request.user
    is_active = user.is_authenticated and user.is_active
    if is_active:
        if user.is_staff:
            return "editor"
        is_editor = (
            user.has_senior_editor_role(request)
            or user.has_active_manager_authority(request)
            or (user.is_section_editor(request) and user in article.section_editors())
        )
        if is_editor and (
            not article.user_is_author(user) or article.editor_override(user)
        ):
            return "editor"
        if (
            visible_version
            and user.has_active_role(request, "author", staff_override=False)
            and article.user_is_author(user)
            and assignment.is_complete
            and assignment.for_author_consumption
            and assignment.decision != RD.DECISION_WITHDRAWN.value
        ):
            return "author"
        if user.has_active_role(request, "reviewer", staff_override=False):
            audience = _reviewer_access(
                article,
                attachment,
                visible_version,
                article.reviewassignment_set.filter(reviewer=user),
            )
            if audience:
                return audience

    # A one-click review link may authenticate an anonymous reviewer, but the
    # token is scoped to the article and current review context, not file UUID.
    # A signed-in user cannot use another role/account's token to bypass Active Role.
    code = request.GET.get("access_code")
    if (
        not code
        or len(code) > 100
        or article.stage not in submission_models.REVIEW_ACCESSIBLE_STAGES
        or not journal.get_setting("general", "enable_one_click_access")
    ):
        return None
    assignments = models.ReviewAssignment.objects.filter(
        article=article,
        access_code=code,
        reviewer__isnull=False,
    )
    if user.is_authenticated:
        if not is_active or not user.has_active_role(
            request, "reviewer", staff_override=False
        ):
            return None
        assignments = assignments.filter(reviewer=user)
    # Reject ambiguous legacy tokens instead of choosing one.
    if assignments.count() != 1:
        return None
    return _reviewer_access(article, attachment, visible_version, assignments)
