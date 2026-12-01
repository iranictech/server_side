"""Approved role catalogue and proposed stage ceilings (not authorization)."""

STAGES = ("submission", "review", "copyediting", "production")
STAGE_LABELS = ("Submission", "Review", "Copyediting", "Production")
STAGE_CODES = frozenset("workflow." + stage for stage in STAGES)
CONFIGURED = "workflow.configured"
DELEGATE_CODE = "roles.manage_permissions"

# name, responsibility level, scope, proposed stage ceiling
ROLE_PROFILES = {
    "journal-staff": ("Journal Staff", "Press administrator", "Whole Press", STAGES),
    "journal-manager": (
        "Journal Manager",
        "Journal administrator",
        "Current journal",
        STAGES,
    ),
    "editor-in-chief": ("Editor-in-Chief", "Senior editor", "Current journal", STAGES),
    "section-editor": (
        "Section Editor",
        "Section editor",
        "Assigned manuscripts",
        STAGES,
    ),
    "reviewer": ("Reviewer", "Reviewer", "Assigned reviews", ("review",)),
    "copyeditor": (
        "Copyeditor",
        "Production assistant",
        "Assigned tasks",
        ("copyediting",),
    ),
    "production": (
        "Production Manager",
        "Production manager",
        "Current journal",
        ("production",),
    ),
    "typesetter": (
        "Typesetter",
        "Production assistant",
        "Assigned tasks",
        ("production",),
    ),
    "proofing-manager": (
        "Proofing Manager",
        "Production manager",
        "Existing proofing scope",
        ("production",),
    ),
    "proofreader": (
        "Proofreader",
        "Production assistant",
        "Assigned tasks",
        ("production",),
    ),
    "author": ("Author", "Author", "Own manuscripts / assigned tasks", STAGES),
    "editorial-board-member": (
        "Editorial Board Member",
        "Non-operational",
        "Editorial board membership",
        (),
    ),
    "reader": ("Reader", "Reader", "Public content", ()),
}
PROTECTED = frozenset(
    ("journal-staff", "journal-manager", "editorial-board-member", "reader")
)


def ceiling(slug):
    profile = ROLE_PROFILES.get(slug)
    return (
        frozenset("workflow." + stage for stage in profile[3])
        if profile
        else frozenset()
    )
