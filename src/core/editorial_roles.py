"""Senior editorial role identity and legacy compatibility.

The remaining registered journal role is editor-in-chief. "editor" is accepted
as a legacy read/assignment token, not installed as a separate role.
"""

EDITOR_IN_CHIEF = "editor-in-chief"
LEGACY_EDITOR = "editor"
SENIOR_EDITOR_SLUGS = (EDITOR_IN_CHIEF, LEGACY_EDITOR)


def can_receive_editor_assignment(account, journal, assignment_type):
    """Check the target's real membership, never the acting user's Active Role."""
    if not journal or not account.is_active:
        return False
    if assignment_type in SENIOR_EDITOR_SLUGS:
        return any(
            account.check_role(journal, slug, staff_override=False)
            for slug in SENIOR_EDITOR_SLUGS
        )
    if assignment_type == "section-editor":
        return account.check_role(journal, "section-editor", staff_override=False)
    return False


def normalize_assignment_type(assignment_type):
    """Preserve the database's independent historical assignment type token."""
    if assignment_type in SENIOR_EDITOR_SLUGS:
        return LEGACY_EDITOR
    if assignment_type == "section-editor":
        return assignment_type
    raise ValueError("Invalid editorial assignment type.")
