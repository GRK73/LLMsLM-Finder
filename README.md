# LostMediaAgent

Codex가 사용하는 로컬 로스트미디어 조사 도구입니다. 단서, 출처, 확보한 파일과 검증 결과를 같은 Windows 사용자 프로필의 사건 저장소에 기록합니다. 구현 범위와 검증 기록은 [구현 계획](IMPLEMENTATION_PLAN.md)을 참고하세요.

같은 사용자 프로필에서 Codex 채팅을 열고 `$lost-media-investigation`과 조사 단서를 입력하세요. [사용자 Skill의 원본](skills/lost-media-investigation/SKILL.md)은 이 저장소에서 관리합니다. 기존 조사를 이어갈 때는 사건 ID를 같이 전달하세요. 저장된 사건은 `lma case list --json`으로 조회합니다.

## 로컬 설치

Finder의 PowerShell에서 다음 명령을 실행하면 독립 실행용 wheel과 `dist/lost-media-investigation.skill`을 만들고, `lma`와 사용자 Skill을 설치합니다. `-RegisterMcp`는 같은 `lma`를 Codex의 사용자 범위 MCP로 등록합니다.

```powershell
.\scripts\install-local.ps1 -RegisterMcp
```

사용자 Skill의 설치 위치는 `$HOME/.agents/skills/lost-media-investigation`입니다. 기존 `.skill` 파일로 Skill만 설치할 때는 `lma skill install <패키지 경로>`를 사용합니다.

미리 만든 [프로그램 설치 파일](dist/lost_media_agent-0.1.0.dev1-py3-none-any.whl)과 [Skill 패키지](dist/lost-media-investigation.skill)도 같은 저장소에서 받을 수 있습니다.

## 로컬 코어

설치에는 Python 3.11 이상과 uv가 필요합니다. 이후 아래 명령은 어느 프로젝트 폴더의 PowerShell에서도 실행할 수 있습니다.

```powershell
lma doctor --json
$case = (lma case create --objective "오래된 게임 광고 조사" --media-type game --json |
    ConvertFrom-Json).items[0].id
lma case add-file $case .\advertisement.png
lma investigate $case --mode offline
lma status $case
lma tool call evidence.list --case $case
```

`lma doctor --json`의 `workspace` 값이 현재 사건 저장소입니다. Windows 기본값은 `%LOCALAPPDATA%\LostMediaAgent\workspace`입니다. `LMA_WORKSPACE` 또는 `lma --workspace <경로>`로 다른 저장소를 지정할 수 있습니다. 이전에 프로젝트 안의 `workspace`를 사용했다면 그 경로를 직접 지정하세요. CLI와 stdio MCP의 기본 저장소는 같습니다. MCP와 REST에서 파일을 가져오려면 `LMA_IMPORT_DIR`을 지정하고 파일 이름을 전달하세요. 로컬 REST는 `LMA_API_TOKEN`을 설정한 뒤 `lma api`로 시작하며 요청에는 같은 값을 Bearer 토큰으로 전달합니다.

조사 절차는 [프로젝트 Skill](skills/lost-media-investigation/SKILL.md)에 있습니다. [도구 참조](skills/lost-media-investigation/references/tools.md)는 등록소 변경 후 `uv run --locked lma tool docs --output skills/lost-media-investigation/references/tools.md`로 갱신합니다.

## 공개 검색과 원문

`SEARXNG_URL`을 JSON 출력을 활성화한 SearXNG 인스턴스의 기본 URL로 설정하세요. PowerShell 7.3 이상에서는 아래처럼 호출할 수 있습니다.

```powershell
$env:SEARXNG_URL = "http://localhost:8080"
lma tool call search.web --case $case --args '{"query":"오래된 게임 광고"}'
lma tool call web.fetch --case $case --args '{"url":"https://example.org/"}'
lma tool call search.history --case $case
```

`search.import`로 호스트 검색 결과를 단서로 가져올 수 있습니다. `web.fetch`는 HTML·RSS·Atom·일반 텍스트 원문을 보관하고, `web.extract_links`는 원문 자료 ID에서 발견된 링크를 읽습니다. 현재 수집기는 표준 HTTP를 사용합니다.

## 아카이브와 영상 ID

```powershell
$case = (lma case create --objective "오래된 공개 영상 조사" --media-type video --json |
    ConvertFrom-Json).items[0].id
lma case add-clue $case --type video_id --value jNQXAC9IVRw
lma investigate $case
lma export $case --format markdown
```

URL 단서는 `--type url`로 등록합니다. 개별 아카이브 도구는 [도구 참조](skills/lost-media-investigation/references/tools.md)에서 확인할 수 있습니다. Wayback과 Common Crawl의 목록 조회에서 반환한 캡처 ID를 각 공급자의 회수 도구에 입력하세요. 도구는 HTML, 이미지, 미디어 후보, 일부 응답을 구분해 보관합니다.

Internet Archive 파일 보관을 허용하려면 사건 생성 시 `--allow-archive-download`를 지정하세요. 파일 이름은 `archive.ia_metadata`에서 확인합니다. `media.metadata`와 `vision.frames`는 로컬에서 등록한 오디오·영상 파일을 분석하며 FFprobe·FFmpeg가 필요합니다. 수집한 아카이브 파일의 네이티브 검사는 격리 워커 연결이 필요합니다.

## 후보 판정과 로컬 보존

`candidate.create`로 조사할 판본을 등록하고, `candidate.link`로 원문의 근거와 반증을 연결합니다. `candidate.verify`는 식별·확보·무결성을 각각 기록합니다. `hash_verified`에는 별도로 보관한 신뢰 가능한 원문의 SHA-256 값과 후보 파일이 일치해야 합니다.

```powershell
lma export $case --format bundle
lma export $case --format bundle --include-artifact $artifactId
```

패키지는 사건 폴더 아래 `exports`에 만듭니다. 기본 묶음에는 기록과 체크섬이 들어가며, 원본은 `--include-artifact`로 지정한 파일만 복사합니다. `report.verify_bundle`은 해당 사건의 묶음을 다시 해시합니다. 구조화된 CLI 인자는 `--args-file`로 UTF-8 JSON 파일을 전달할 수 있습니다.
