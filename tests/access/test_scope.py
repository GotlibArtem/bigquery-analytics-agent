from pathlib import Path

import pytest

from analytics_agent.access.exceptions import AccessConfigError, UnknownUserError
from analytics_agent.access.scope import AccessDirectory, load_access_scope
from analytics_agent.settings import PROJECT_ROOT


def write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "users.yaml"
    path.write_text(body)
    return path


def test_load_access_scope_manager_returns_listed_brands(tmp_path: Path) -> None:
    config = write_config(
        tmp_path,
        'users:\n  m:\n    display_name: "M"\n    brands: ["Calvin Klein", "Levi\'s"]\n',
    )

    scope = load_access_scope("m", config)

    assert scope.user_id == "m"
    assert scope.brands == frozenset({"Calvin Klein", "Levi's"})
    assert not scope.is_unrestricted


def test_load_access_scope_star_returns_unrestricted(tmp_path: Path) -> None:
    config = write_config(tmp_path, 'users:\n  ceo:\n    display_name: "CEO"\n    brands: "*"\n')

    scope = load_access_scope("ceo", config)

    assert scope.brands is None
    assert scope.is_unrestricted


def test_load_access_scope_unknown_user_raises(tmp_path: Path) -> None:
    config = write_config(tmp_path, 'users:\n  ceo:\n    display_name: "CEO"\n    brands: "*"\n')

    with pytest.raises(UnknownUserError):
        load_access_scope("intruder", config)


@pytest.mark.parametrize(
    "brands",
    ["[]", '["  "]', '"all"'],
    ids=["empty-list", "blank-name", "unknown-wildcard"],
)
def test_load_access_scope_invalid_brands_raises(tmp_path: Path, brands: str) -> None:
    config = write_config(tmp_path, f'users:\n  m:\n    display_name: "M"\n    brands: {brands}\n')

    with pytest.raises(AccessConfigError):
        load_access_scope("m", config)


def test_load_access_scope_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(AccessConfigError):
        load_access_scope("ceo", tmp_path / "missing.yaml")


def test_repo_users_config_is_valid() -> None:
    scope = load_access_scope("apparel_manager", PROJECT_ROOT / "config" / "users.yaml")

    assert scope.brands == frozenset({"Calvin Klein", "Levi's"})


def test_access_directory_resolves_users_and_rejects_unknown() -> None:
    directory = AccessDirectory(PROJECT_ROOT / "config" / "users.yaml")

    assert directory.scope_for("ceo").is_unrestricted
    assert directory.scope_for("niche_manager").brands == frozenset({"DC Shoes"})
    with pytest.raises(UnknownUserError):
        directory.scope_for("intruder")
