"""The audited suites; counts are the minimum stable-baseline coverage."""

SUITES = {
    "gold-regression": (151, [
        "core.tests.test_gold_editor_assignment_permissions",
        "core.tests.test_gold_unified_matrix",
        "core.tests.test_gold_custom_roles",
        "core.tests.test_gold_operation_permissions",
        "core.tests.test_gold_role_matrix",
        "core.tests.test_gold_editorial_dashboard",
        "core.tests.test_gold_assignment_labels",
        "core.tests.test_gold_editor_merge",
        "core.tests.test_gold_journal_management",
        "core.tests.test_gold_manager_ui",
        "security.test_editor_in_chief_port",
        "core.tests.test_role_permissions",
    ]),
    "policy-acceptance": (21, ["core.tests.test_gold_workflow_audit"]),
    "native-security": (247, [
        "security.test_security", "core.tests.test_files", "core.tests.test_middleware",
    ]),
    "submission": (52, [
        "submission.tests.test_workflow", "submission.tests.test_forms",
        "submission.tests.test_views",
    ]),
    "review": (15, ["review.tests"]),
    "reviewer-matching": (143, ["reviewer_matching.tests"]),
    "copyediting": (5, ["copyediting.tests"]),
    "production": (4, ["production.tests"]),
    "typesetting": (18, ["typesetting.tests"]),
    "proofing": (6, ["proofing.tests"]),
    "publication": (12, ["journal.tests.test_views", "journal.tests.test_models"]),
    "api": (2, ["api.tests.test_api"]),
    "core-admin": (148, [
        "core.tests.test_views", "core.tests.test_models", "core.tests.test_forms",
    ]),
    "main-workspace": (7, ["core.tests.test_gold_main_workspace"]),
    "object-scope": (67, ["core.tests.test_gold_object_scope_validation"]),
    "object-scope-concurrency": (1, ["core.tests.test_gold_object_scope_concurrent"]),
}
