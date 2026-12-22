"""Keep a resident poll bound to its admitted workspace grant."""

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(slots=True)
class ResidentWorkspaceGrant:
    revision: str
    read_current: Callable[[], str | None]
    changed: bool = field(default=False, init=False)

    def is_current(self) -> bool:
        if not self.changed:
            self.changed = self.read_current() != self.revision
        return not self.changed
