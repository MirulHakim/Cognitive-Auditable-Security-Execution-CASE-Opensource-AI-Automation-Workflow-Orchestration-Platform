from src.security.models import Role, has_permission, permissions_for


def test_roles_are_lowercase_in_db_and_uppercase_in_audit():
    assert Role.from_db("ADMIN") is Role.ADMIN
    assert Role.from_db("auditor") is Role.AUDITOR
    assert Role.ADMIN.audit_value == "ADMIN"


def test_auditor_owns_export_and_admin_does_not():
    assert has_permission(Role.AUDITOR, "audit:export") is True
    assert has_permission(Role.ADMIN, "audit:export") is False
    assert has_permission(Role.OPERATOR, "audit:export") is False


def test_every_human_role_can_read_and_verify_the_audit_trail():
    for role in (Role.ADMIN, Role.OPERATOR, Role.AUDITOR):
        assert has_permission(role, "audit:read") is True
        assert has_permission(role, "audit:verify") is True


def test_admin_has_member_management_and_operator_does_not():
    assert has_permission(Role.ADMIN, "users:manage") is True
    assert has_permission(Role.OPERATOR, "users:manage") is False


def test_only_admin_and_operator_can_permanently_delete_templates():
    assert has_permission(Role.ADMIN, "template:delete") is True
    assert has_permission(Role.OPERATOR, "template:delete") is True
    assert has_permission(Role.AUDITOR, "template:delete") is False


def test_permission_list_is_sorted_and_stable():
    permissions = permissions_for(Role.OPERATOR)
    assert list(permissions) == sorted(permissions)
    assert "workflow:start" in permissions
    assert "audit:export" not in permissions
