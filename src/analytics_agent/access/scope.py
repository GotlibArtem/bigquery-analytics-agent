"""AccessScope (user -> brands) loaded from config/users.yaml. Never taken from the chat."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ValidationError, field_validator

from analytics_agent.access.exceptions import AccessConfigError, UnknownUserError

ALL_BRANDS = "*"


@dataclass(frozen=True)
class AccessScope:
    user_id: str
    display_name: str
    brands: frozenset[str] | None  # None = all brands (CEO)

    @property
    def is_unrestricted(self) -> bool:
        return self.brands is None


class UserEntry(BaseModel):
    display_name: str
    brands: Literal["*"] | list[str]

    @field_validator("brands")
    @classmethod
    def brands_not_empty(cls, value: Literal["*"] | list[str]) -> Literal["*"] | list[str]:
        if value == ALL_BRANDS:
            return value
        names = [name.strip() for name in value]
        if not names or not all(names):
            raise ValueError("brands must be '*' or a non-empty list of brand names")
        return names


class AccessConfig(BaseModel):
    users: dict[str, UserEntry]


def load_access_scope(user_id: str, config_path: Path) -> AccessScope:
    try:
        raw = yaml.safe_load(config_path.read_text())
        config = AccessConfig.model_validate(raw)
    except FileNotFoundError as exc:
        raise AccessConfigError(f"Access config not found: {config_path.name}") from exc
    except (yaml.YAMLError, ValidationError) as exc:
        raise AccessConfigError(f"Invalid access config: {exc}") from exc

    entry = config.users.get(user_id)
    if entry is None:
        raise UnknownUserError(f"Unknown user '{user_id}'")

    brands = None if entry.brands == ALL_BRANDS else frozenset(entry.brands)
    return AccessScope(user_id=user_id, display_name=entry.display_name, brands=brands)


class AccessDirectory:
    """Process-wide access map: one deployed agent serves every user.

    Production: Firestore `access/{user_id}` synced from IdP groups, with a short cache.
    """

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.cache: dict[str, AccessScope] = {}

    def scope_for(self, user_id: str) -> AccessScope:
        if user_id not in self.cache:
            self.cache[user_id] = load_access_scope(user_id, self.config_path)
        return self.cache[user_id]
