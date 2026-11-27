"""The persona: tone and report style, owned by the business, changed without a deploy.

A plain text file that non-developers edit (config/persona.md). It is re-read when it
changes, so the next answer uses the new tone; no restart, no release. It can change how
the agent writes, never what it may access or do: the text is length-capped, goes into a
labelled lower-priority section of the instruction, and every safety rule is enforced in
code regardless of what it says. Production: the prompt registry with versions, preview
and rollback behind an admin form (docs/design.md §6.8); this class is its read side.
"""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_PERSONA_LENGTH = 1500


class PersonaStore:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.loaded_mtime: float | None = None
        self.text = ""

    def current(self) -> str:
        """The persona text in effect now; empty if there is none or it cannot be read."""
        if self.path is None:
            return ""
        try:
            mtime = self.path.stat().st_mtime
            if mtime != self.loaded_mtime:
                self.text = self.clean(self.path.read_text(encoding="utf-8"))
                self.loaded_mtime = mtime
                logger.info("persona_loaded", extra={"length": len(self.text)})
        except OSError:
            self.text, self.loaded_mtime = "", None  # no persona is a valid state
        return self.text

    @staticmethod
    def clean(raw: str) -> str:
        """Drop comment lines (notes to editors) and cap the length."""
        lines = [line.rstrip() for line in raw.splitlines() if not line.lstrip().startswith("#")]
        return "\n".join(lines).strip()[:MAX_PERSONA_LENGTH]
