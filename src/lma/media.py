import json
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import Field

from lma.archives import payload_kind
from lma.errors import LmaError
from lma.models import Artifact, Case, Id, Model, ToolResult
from lma.storage import Storage

INPUT_OPTIONS = [
    "-protocol_whitelist",
    "pipe",
    "-format_whitelist",
    "mov,matroska,webm,wav,mp3,flac,ogg,avi",
    "-probesize",
    "8388608",
    "-analyzeduration",
    "5000000",
    "-i",
    "pipe:0",
]


class MediaArgs(Model):
    artifact_id: Id


class FramesArgs(MediaArgs):
    method: Literal["interval"] = "interval"
    interval_seconds: int = Field(default=3, ge=1, le=60)
    max_frames: int = Field(default=8, ge=1, le=16)


class MediaTools:
    def __init__(self, storage: Storage):
        self.storage = storage

    def _input(self, case: Case, artifact_id: str) -> tuple[Artifact, Path]:
        artifact = self.storage.get_artifact(case, artifact_id)
        if artifact.origin != "user_input":
            raise LmaError(
                "isolated_worker_required",
                "수집한 미디어의 네이티브 분석에는 격리 워커가 필요합니다.",
                status="unavailable",
            )
        path = self.storage.blob_path(artifact.sha256)
        try:
            with path.open("rb") as stream:
                header = stream.read(512)
        except OSError as exc:
            raise LmaError("media_error", "보관한 원본 파일을 읽을 수 없습니다.") from exc
        if payload_kind(header, "") != "media_candidate":
            raise LmaError("unsupported_type", "지원하는 오디오·영상 컨테이너를 찾을 수 없습니다.")
        return artifact, path

    @staticmethod
    def _process(executable: str, source: Path, args: list[str]) -> subprocess.CompletedProcess:
        command = shutil.which(executable)
        if not command:
            raise LmaError(
                "media_tool_unavailable",
                f"{executable}을(를) 찾을 수 없습니다.",
                status="unavailable",
            )
        try:
            with source.open("rb") as stream:
                result = subprocess.run(
                    [command, *args],
                    stdin=stream,
                    capture_output=True,
                    timeout=25,
                    check=False,
                    cwd=source.parent,
                )
        except subprocess.TimeoutExpired as exc:
            raise LmaError("media_timeout", "미디어 검사 시간이 초과되었습니다.") from exc
        except OSError as exc:
            raise LmaError(
                "media_error", "보관 미디어를 읽거나 분석을 시작할 수 없습니다."
            ) from exc
        if result.returncode != 0:
            raise LmaError("media_invalid", "미디어 컨테이너를 읽을 수 없습니다.")
        return result

    def metadata(self, case: Case, args: MediaArgs) -> ToolResult:
        artifact, path = self._input(case, args.artifact_id)
        result = self._process(
            "ffprobe",
            path,
            [
                "-v",
                "error",
                *INPUT_OPTIONS,
                "-show_entries",
                "format=format_name,duration,size:stream=index,codec_type,codec_name,width,height,"
                "sample_rate,channels,duration,avg_frame_rate",
                "-of",
                "json",
            ],
        )
        try:
            data = json.loads(result.stdout)
        except ValueError as exc:
            raise LmaError("media_error", "FFprobe 검사 결과를 읽을 수 없습니다.") from exc
        if not data.get("streams"):
            raise LmaError("media_invalid", "읽을 수 있는 미디어 스트림이 없습니다.")
        if self.storage.inspect_blob(artifact) != (artifact.sha256, artifact.size):
            raise LmaError("file_integrity", "미디어가 보관 기록의 해시와 일치하지 않습니다.")
        with self.storage.connect(write=True) as conn:
            previous = conn.execute(
                "SELECT id, data_json FROM evidence WHERE case_id = ? AND artifact_id = ? "
                "AND json_extract(data_json, '$.kind') = 'media_probe' ORDER BY seq DESC LIMIT 1",
                (case.id, artifact.id),
            ).fetchone()
            locator = {"sha256": artifact.sha256, "ffprobe": data}
            if previous and json.loads(previous["data_json"])["locator"] == locator:
                evidence_id = previous["id"]
            else:
                evidence_id = self.storage.record_evidence(
                    conn,
                    case,
                    "media_probe",
                    "FFprobe에서 미디어 컨테이너와 스트림을 확인함",
                    artifact_id=artifact.id,
                    locator=locator,
                ).id
        return ToolResult(
            provider="ffprobe",
            items=[
                {
                    "artifact_id": artifact.id,
                    "sha256": artifact.sha256,
                    "integrity_status": "valid_container",
                    "evidence_ids": [evidence_id],
                    **data,
                }
            ],
            artifact_ids=[artifact.id],
        )

    def frames(self, case: Case, args: FramesArgs) -> ToolResult:
        artifact, path = self._input(case, args.artifact_id)
        self.storage.staging.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=self.storage.staging, prefix="frames-") as directory:
            target = Path(directory)
            filters = (
                f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{args.interval_seconds})'"
                ",scale=320:-2,showinfo"
            )
            result = self._process(
                "ffmpeg",
                path,
                [
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "info",
                    "-nostats",
                    "-threads",
                    "1",
                    *INPUT_OPTIONS,
                    "-an",
                    "-vf",
                    filters,
                    "-fps_mode",
                    "vfr",
                    "-frames:v",
                    str(args.max_frames),
                    "-c:v",
                    "mjpeg",
                    str(target / "frame-%03d.jpg"),
                ],
            )
            frames = sorted(target.glob("frame-*.jpg"))
            stamps = re.findall(rb"pts_time:\s*(-?[\d.]+(?:e[+-]?\d+)?)", result.stderr)
            if len(stamps) != len(frames):
                raise LmaError(
                    "frame_timestamps", "추출한 프레임을 원본 시각과 연결할 수 없습니다."
                )
            records = []
            for frame, stamp in zip(frames, stamps, strict=True):
                with frame.open("rb") as stream:
                    data = self.storage.stage_blob(
                        stream, min(512 * 1024, case.budget.max_input_bytes)
                    )
                records.append((frame.name, float(stamp), data))
        items = []
        with self.storage.connect(write=True) as conn:
            for name, timestamp, (key, size) in records:
                derived = self.storage.register_artifact(
                    conn,
                    case,
                    key,
                    size,
                    name,
                    mime="image/jpeg",
                    origin="derived_analysis",
                    parent_id=artifact.id,
                    metadata={"pts_seconds": timestamp, "tool": "ffmpeg"},
                )
                evidence = self.storage.record_evidence(
                    conn,
                    case,
                    "video_frame",
                    "영상의 대표 프레임",
                    artifact_id=derived.id,
                    locator={"pts_seconds": timestamp, "source_artifact_id": artifact.id},
                )
                items.append(
                    {
                        "artifact_id": derived.id,
                        "pts_seconds": timestamp,
                        "evidence_ids": [evidence.id],
                        "source_artifact_id": artifact.id,
                    }
                )
        return ToolResult(
            status="ok" if items else "empty",
            provider="ffmpeg",
            items=items,
            artifact_ids=[item["artifact_id"] for item in items],
        )
