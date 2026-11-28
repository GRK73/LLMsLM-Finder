from pathlib import Path
from zipfile import ZipFile

import pytest

from lma.errors import LmaError
from lma.service import Service
from lma.skill_package import SKILL_NAME, install, pack
from lma.storage import default_workspace

SKILL_SOURCE = Path(__file__).resolve().parents[1] / "skills" / SKILL_NAME


def test_skill_package_round_trip_without_project_paths(tmp_path):
    archive = pack(SKILL_SOURCE, tmp_path / "portable.skill")
    skills = tmp_path / "user" / ".agents" / "skills"
    with ZipFile(archive) as zipped:
        paths = zipped.namelist()
        assert f"{SKILL_NAME}/SKILL.md" in paths
        assert all(name.startswith(SKILL_NAME + "/") for name in paths)
    installed = install(archive, skills)
    assert installed.parent == skills
    assert (installed / "SKILL.md").read_bytes() == (SKILL_SOURCE / "SKILL.md").read_bytes()
    assert (installed / "references" / "tools.md").is_file()
    assert install(archive, skills) == installed


def test_skill_install_rejects_unexpected_members_and_existing_unmanaged_skill(tmp_path):
    archive = pack(SKILL_SOURCE, tmp_path / "portable.skill")
    skills = tmp_path / "skills"
    target = skills / SKILL_NAME
    target.mkdir(parents=True)
    entry = target / "SKILL.md"
    entry.write_text("User-managed content", encoding="utf-8")
    with pytest.raises(LmaError) as conflict:
        install(archive, skills)
    assert conflict.value.result.error.code == "skill_conflict"
    assert entry.read_text(encoding="utf-8") == "User-managed content"
    with ZipFile(archive, "a") as zipped:
        zipped.writestr(f"{SKILL_NAME}/unexpected.py", b"extra member")
    with pytest.raises(LmaError) as invalid:
        install(archive, tmp_path / "other")
    assert invalid.value.result.error.code == "invalid_skill_package"


def test_default_workspace_shared_between_project_folders(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    first, second = tmp_path / "project-a", tmp_path / "project-b"
    first.mkdir()
    second.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.delenv("LMA_WORKSPACE", raising=False)
    monkeypatch.chdir(first)
    base = default_workspace()
    created = Service.from_env().call({"tool": "case.create", "args": {"objective": "shared case"}})
    cid = created.items[0]["id"]
    monkeypatch.chdir(second)
    assert default_workspace() == base
    assert Service.from_env().storage.get_case(cid).objective == "shared case"
    assert not (first / "workspace").exists()
    assert not (second / "workspace").exists()
    monkeypatch.setenv("LMA_WORKSPACE", str(tmp_path / "configured"))
    assert Service.from_env().storage.root == tmp_path / "configured"
    assert Service.from_env(tmp_path / "explicit").storage.root == tmp_path / "explicit"
