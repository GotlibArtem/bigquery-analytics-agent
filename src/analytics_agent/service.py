"""Base service object: inputs are dataclass fields, call as `Service(...)()`."""

from abc import ABC, abstractmethod
from collections.abc import Callable


class BaseService[T](ABC):
    def __call__(self) -> T:
        self.validate()
        return self.act()

    def get_validators(self) -> list[Callable[[], None]]:
        return []

    def validate(self) -> None:
        for validator in self.get_validators():
            validator()

    @abstractmethod
    def act(self) -> T: ...
