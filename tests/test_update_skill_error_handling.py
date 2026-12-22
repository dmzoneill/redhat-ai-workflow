"""Unit tests for scripts/update_skill_error_handling.py (SonarCloud S8707)."""

from pathlib import Path

import pytest

from scripts.update_skill_error_handling import update_skill_file

SAMPLE_SKILL = """\
steps:
  - name: check_pods
    tool: kubectl_get_pods
    on_error: continue
  - name: optional_note
    tool: custom_non_heal_tool
    on_error: continue
"""


def test_update_skill_file_rejects_path_traversal(tmp_path: Path) -> None:
    """Paths escaping allowed_dir must be rejected with ValueError."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    outside_file = tmp_path / "outside.yaml"
    outside_file.write_text(SAMPLE_SKILL, encoding="utf-8")

    with pytest.raises(ValueError, match="must reside within"):
        update_skill_file(Path("../outside.yaml"), dry_run=True, allowed_dir=skills_dir)

    with pytest.raises(ValueError, match="must reside within"):
        update_skill_file(outside_file, dry_run=True, allowed_dir=skills_dir)


def test_update_skill_file_converts_auto_heal_and_keeps_others(tmp_path: Path) -> None:
    """Auto-heal tools are converted on apply while other tools stay continue."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    skill_file = skills_dir / "deploy.yaml"
    skill_file.write_text(SAMPLE_SKILL, encoding="utf-8")

    dry = update_skill_file(skill_file, dry_run=True, allowed_dir=skills_dir)
    assert dry["converted"] == 1
    assert dry["kept"] == 1
    assert dry["tools_converted"] == ["kubectl_get_pods"]
    assert dry["tools_kept"] == ["custom_non_heal_tool"]
    assert "on_error: auto_heal" not in skill_file.read_text(encoding="utf-8")

    applied = update_skill_file(skill_file, dry_run=False, allowed_dir=skills_dir)
    assert applied["converted"] == 1
    updated_text = skill_file.read_text(encoding="utf-8")
    assert "on_error: auto_heal  # K8s cluster - may need kube_login" in updated_text
    assert updated_text.count("on_error: continue") == 1
