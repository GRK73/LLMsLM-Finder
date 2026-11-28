import os
import re
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from lma.errors import LmaError

SKILL_NAME = "lost-media-investigation"
INSTALL_MARKER = ".lost-media-agent-install"
MAX_FILES = 32
MAX_BYTES = 1024**2
REQUIRED = {"SKILL.md", "references/tools.md", "references/archive-lookup.md"}


def _allowed(name: str) -> bool:
    return name == "SKILL.md" or bool(re.fullmatch(r"references/[a-z0-9][a-z0-9_-]*\.md", name))


def _check(files: dict[str, bytes]) -> None:
    if (
        not REQUIRED <= files.keys()
        or not 0 < len(files) <= MAX_FILES
        or sum(map(len, files.values())) > MAX_BYTES
    ):
        raise LmaError("invalid_skill_package", "Skill의 필수 파일 또는 크기 제한을 확인하세요.")
    texts = {}
    for name, body in files.items():
        if not _allowed(name):
            raise LmaError("invalid_skill_package", "예상한 Skill 파일 경로만 사용할 수 있습니다.")
        try:
            texts[name] = body.decode("utf-8")
        except UnicodeError as exc:
            raise LmaError(
                "invalid_skill_package", "Skill 파일은 UTF-8로 저장해야 합니다."
            ) from exc
    frontmatter = texts["SKILL.md"].splitlines()
    if not frontmatter or frontmatter[0] != "---":
        raise LmaError("invalid_skill_package", "SKILL.md의 메타데이터를 확인하세요.")
    try:
        end = frontmatter.index("---", 1)
    except ValueError as exc:
        raise LmaError("invalid_skill_package", "SKILL.md의 메타데이터를 확인하세요.") from exc
    if f"name: {SKILL_NAME}" not in frontmatter[1:end]:
        raise LmaError("invalid_skill_package", "LostMediaAgent 조사 Skill 패키지를 지정하세요.")


def pack(source: Path, archive: Path) -> Path:
    if archive.suffix.lower() != ".skill":
        raise LmaError("invalid_input", "패키지의 확장자로 .skill을 사용하세요.")
    try:
        source = source.resolve()
        candidates = [source / "SKILL.md", *sorted((source / "references").glob("*.md"))]
        files = {}
        for path in candidates:
            if path.is_symlink() or path.resolve().parent not in {source, source / "references"}:
                raise LmaError(
                    "invalid_skill_package", "Skill 원본 폴더의 일반 파일만 패키징합니다."
                )
            if path.stat().st_size > MAX_BYTES:
                raise LmaError("invalid_skill_package", "Skill 파일이 크기 제한을 초과했습니다.")
            files[path.relative_to(source).as_posix()] = path.read_bytes()
        _check(files)
        archive = archive.absolute()
        archive.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=archive.parent, prefix=".skill-") as temp:
            staged = Path(temp) / "package.skill"
            with ZipFile(staged, "w", compression=ZIP_DEFLATED) as zipped:
                for name, body in sorted(files.items()):
                    entry = ZipInfo(f"{SKILL_NAME}/{name}")
                    zipped.writestr(entry, body, compress_type=ZIP_DEFLATED)
            os.replace(staged, archive)
    except OSError as exc:
        raise LmaError(
            "skill_file_error", "Skill 원본 또는 패키지 경로를 읽고 쓸 수 없습니다."
        ) from exc
    return archive


def _read_archive(archive: Path) -> dict[str, bytes]:
    prefix = f"{SKILL_NAME}/"
    try:
        with ZipFile(archive) as zipped:
            entries = zipped.infolist()
            if (
                not 0 < len(entries) <= MAX_FILES
                or sum(entry.file_size for entry in entries) > MAX_BYTES
            ):
                raise LmaError(
                    "invalid_skill_package",
                    "Skill 패키지의 항목 수 또는 크기가 제한을 초과했습니다.",
                )
            files = {}
            for entry in entries:
                name = entry.filename.removeprefix(prefix)
                mode = entry.external_attr >> 16
                if (
                    not entry.filename.startswith(prefix)
                    or not _allowed(name)
                    or name in files
                    or stat.S_ISLNK(mode)
                    or entry.flag_bits & 1
                ):
                    raise LmaError(
                        "invalid_skill_package", "Skill 패키지에 허용되지 않는 항목이 있습니다."
                    )
                files[name] = zipped.read(entry)
    except (OSError, BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise LmaError("invalid_skill_package", ".skill 패키지를 읽을 수 없습니다.") from exc
    _check(files)
    return files


def install(archive: Path, skills_root: Path | None = None) -> Path:
    files = _read_archive(archive)
    root = (skills_root or Path.home() / ".agents" / "skills").resolve()
    target = root / SKILL_NAME
    try:
        root.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            if target.resolve() != target or not (target / INSTALL_MARKER).is_file():
                raise LmaError("skill_conflict", "같은 이름의 기존 Skill 설치가 있습니다.")
        for name in files:
            current = target / name
            if current.resolve() != current:
                raise LmaError(
                    "skill_conflict", "기존 Skill에 다른 경로를 가리키는 항목이 있습니다."
                )
        with TemporaryDirectory(dir=root, prefix=".lma-install-") as temp:
            stage = Path(temp) / SKILL_NAME
            (stage / "references").mkdir(parents=True)
            for name, body in files.items():
                (stage / name).write_bytes(body)
            (stage / INSTALL_MARKER).write_text("lost-media-agent\n", encoding="utf-8")
            if not target.exists():
                os.replace(stage, target)
            else:
                (target / "references").mkdir(exist_ok=True)
                for name in sorted(files, key=lambda value: value == "SKILL.md"):
                    os.replace(stage / name, target / name)
    except OSError as exc:
        raise LmaError("skill_file_error", "사용자 Skill 폴더에 설치할 수 없습니다.") from exc
    return target
