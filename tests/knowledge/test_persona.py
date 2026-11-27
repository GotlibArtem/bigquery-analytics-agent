import os
from pathlib import Path

from analytics_agent.knowledge.persona import MAX_PERSONA_LENGTH, PersonaStore


def test_persona_change_is_picked_up_without_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "persona.md"
    path.write_text("Tone: formal.")
    store = PersonaStore(path)
    first = store.current()

    path.write_text("Tone: playful.")
    os.utime(path, (1, 2_000_000_000))  # a later modification time

    assert first == "Tone: formal."
    assert store.current() == "Tone: playful."


def test_persona_drops_editor_notes_and_is_capped(tmp_path: Path) -> None:
    path = tmp_path / "persona.md"
    path.write_text("# note for editors\nTone: plain.\n" + "x" * 5000)

    text = PersonaStore(path).current()

    assert text.startswith("Tone: plain.")
    assert "note for editors" not in text
    assert len(text) == MAX_PERSONA_LENGTH


def test_persona_missing_file_means_no_persona(tmp_path: Path) -> None:
    assert PersonaStore(tmp_path / "none.md").current() == ""
    assert PersonaStore(None).current() == ""
