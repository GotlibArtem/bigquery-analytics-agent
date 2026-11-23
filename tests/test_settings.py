import pytest
from pydantic import ValidationError

from analytics_agent.settings import Settings


@pytest.mark.parametrize("salt", ["", "short-salt"], ids=["empty", "too-short"])
def test_settings_weak_pseudonym_salt_fails_closed(salt: str) -> None:
    # An empty salt makes customer_key = SHA256(user_id): reversible by brute force.
    with pytest.raises(ValidationError):
        Settings(_env_file=None, pseudonym_salt=salt)


def test_settings_strong_pseudonym_salt_is_accepted() -> None:
    settings = Settings(_env_file=None, pseudonym_salt="x" * 64)

    assert len(settings.pseudonym_salt.get_secret_value()) == 64
