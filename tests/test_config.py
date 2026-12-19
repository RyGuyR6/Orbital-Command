from config import DEFAULT_ROLE, ROLES


def test_default_role_is_managed():
    assert DEFAULT_ROLE in {name for name, _, _ in ROLES}


def test_removed_roles_are_not_managed():
    names = {name.casefold() for name, _, _ in ROLES}
    assert "partner" not in names
    assert "veteran" not in names

