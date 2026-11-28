# LostMediaAgent 구현 계획

기준 문서는 `LostMediaAgent_PROJECT_SPEC.md` v1.0(2026-11-27)이다. 이 계획은 명세의 P0–P3, 인수 기준, 단계별 GitHub 조사 결과를 구현 순서로 정리한다. 저장소 후보는 공개 문서 기준이며 설치, 고정 버전의 라이선스, 실시간 연동은 채택 과정에서 확인한다.

## 목표와 로컬 사용 범위

기억, URL, 영상 ID, 로컬 파일을 한 사건에 넣으면 Codex가 공개 출처를 조사하고, 확보한 파일과 검색 근거를 보존하고, 새 단서로 후속 작업을 생성한다. 같은 Windows 사용자 프로필의 Codex가 사용자 Skill을 발견하고, 현재 프로젝트에서 설치된 `lma` 또는 사용자 범위 MCP를 호출한다. 기본 사건 저장소는 프로젝트 간 공유한다. Windows 로컬 환경에서 검증하며, 격리 실행이 필요한 기능은 해당 환경이 준비될 때 추가한다. 공개 배포와 출시 절차는 범위에서 제외한다.

| 구현 범위 | Codex가 사용할 기능 |
| --- | --- |
| **기본 조사** | 사건·증거 관리, 공개 검색과 아카이브, 기본 미디어 검사, 중단·재개, 후보 판정, 로컬 보고서와 보존 묶음을 사용한다. |
| **확장 조사** | 다국어 검색, 공개 스레드 복원, Flashpoint·APK 분석, OCR·ASR, 음원·이미지 비교를 사용한다. |
| **후속 분석** | 영상 구간 대조와 아카이브 사이트 복원을 추가한다. 모델 기반 유사 검색, 음원 분리, 외부 역이미지 검색은 실제 조사에서 필요한 경우 선택한다. |

후속 작업은 확인된 URL·영상 ID·제목 같은 명시적 단서를 기준으로 생성한다. Codex가 그 밖의 조사 계획을 세우고, 실행 가능한 항목은 공통 큐에 등록한다.

## 구현에 적용하는 스킬

| 범위 | 스킬 | 적용 방식 |
| --- | --- | --- |
| 조사 Skill 제작 | 설치된 `skill-creator` | 호출 조건과 증거 기준은 `SKILL.md`에 두고, 도구 계약은 실제 등록소에서 생성한다. 기본 구조 검증과 CLI 호출 검증을 수행한다. |
| Codex 사용자 연결 | 설치된 `openai-docs` | 사용자 프로필의 `.agents/skills`를 사용하고, 설치된 Codex의 app-server에서 서로 다른 경로의 Skill 발견을 확인한다. |
| 도구 공개와 호환성 검증 | [Anthropic mcp-builder](https://github.com/anthropics/skills/blob/main/skills/mcp-builder/SKILL.md) | Python 구현 가이드의 도구 설명, 입력·출력 스키마와 부작용 힌트를 적용한다. 실제 stdio 클라이언트에서 발견·호출·오류 응답을 검사한다. |
| 아카이브 어댑터 | [Internet Archive 공식 Skill](https://github.com/internetarchive/internet-archive-skills) | 3단계에서 공개 아이템 검색·메타데이터·다운로드를 확인할 때 참고한다. |
| APK·소프트웨어 판본 확인 | 설치된 `reverse-engineer-anything` | 5단계에서 허가된 파일의 정적 분석 근거가 필요할 때 적용한다. |

## 구현 기록

- **1단계 로컬 코어 구현 및 fixture 검증.** Windows/Python 3.12에서 잠금 파일 설치와 Ruff를 확인했다. SQLite·CAS, 사건·증거, 실행권·재시도·중지·재개, CLI·REST·stdio MCP의 공통 계약을 연결했다. Windows 로컬 시험 5건은 실제 자식 프로세스 종료 후 작업 재개와 실제 MCP SDK 클라이언트의 호출을 포함한다. `skill-creator` 검사와 도구 문서 생성을 확인했다. 배포용 호스트에서의 Skill 자동 발견과 WSL2/Docker·원격 CI 실행은 후속 확인 항목이다.
- **2단계 검색·정적 원문 수집 구현 및 검증.** `search.web`의 SearXNG JSON 연동, `search.import`의 호스트 결과 등록, `search.history`의 조회 이력, `web.fetch`와 `web.extract_links`를 연결했다. HTML·RSS·Atom·일반 텍스트와 Open Graph·JSON-LD 메타데이터를 처리하며, 원시 응답을 CAS에 보관하고 증거 ID를 발급한다. 공개 주소 정책, 리다이렉트의 대상 주소 검사, robots.txt, 크기 제한과 오프라인 사건 제한을 적용했다.
- **검증 범위.** Windows/Python 3.12에서 Ruff, 전체 시험 10건, Skill 구조 검사와 wheel 빌드가 통과했다. SearXNG 요청·응답은 로컬 HTTP 계약 fixture에서 검사했고, 공개 HTTPS 원문 수집은 `example.org`와 IANA 페이지에서 파일·증거 등록까지 확인했다. 운영 SearXNG 인스턴스 연동과 Playwright 렌더링은 남아 있다.
- **3단계 아카이브 연동과 기본 미디어 검사 구현.** Wayback CDX와 재생 응답, Common Crawl CDXJ와 엄격한 206·`Content-Range` 검사 및 WARC 파싱, Internet Archive 검색·메타데이터·공개 파일 저장, YouTube Video Finder v5를 공통 도구 등록소에 연결했다. 캡처 ID, 공급자 다이제스트, 보관 파일 SHA-256, 증거 ID를 기록한다. Internet Archive 공식 Skill의 검색 → 메타데이터 → 파일 확인 흐름을 적용했으며, 공개 파일 저장은 사건 단위 허용을 사용한다.
- **3단계 후속 작업 및 보고서.** URL·영상 ID·제목 단서와 저장된 웹 원문의 미디어 링크를 제한된 작업으로 등록한다. 캡처 검사와 일부 전문 조회 결과를 큐에 추가하고 중복을 제거한다. 기본 Markdown·JSON 보고서는 작업과 증거, 파일을 내보낸다. FFprobe·FFmpeg로 사용자 등록 파일의 컨테이너와 대표 프레임을 검사하며 프레임의 원본 PTS와 파일 계보를 보존한다.
- **3단계 검증 범위.** Windows/Python 3.12의 전체 시험 21건, Ruff, Skill 구조 검사와 wheel 빌드가 통과했다. 실시간으로 Wayback 목록·HTML 캡처, Common Crawl `CC-MAIN-2024-51` 색인·WARC 범위 회수, Internet Archive 검색·메타데이터·공개 썸네일 다운로드, YouTube Video Finder 후보 응답을 확인했다. 최신 Common Crawl 색인의 HTTP 502는 별도 기록했으며, 502 뒤 다른 색인 조회와 429에서 중지하는 동작은 fixture로 확인했다.
- **3단계 인수 잔여 항목.** 수집된 미디어의 네이티브 디코딩에는 격리 워커가 필요하다. 이번 검증은 로컬 샘플 컨테이너와 프레임, 공개 아카이브 HTML·썸네일, 전문 영상 후보 응답까지 포함한다.
- **4단계 로컬 범위로 조정.** 사용자 요청에 따라 Codex가 Finder 프로젝트에서 사용하는 로컬 도구로 범위를 정했다. 프로젝트 Skill을 `.agents/skills`에 연결했고, 기존 로컬 CLI를 기본 호출 경로로 기록했다.
- **4단계 증거 판정과 보존 구현.** 후보별 식별·확보·무결성의 세 축, 지지·반증과 동일 출처 묶기, 저장 바이트 재해시 및 별도 원문의 외부 SHA-256 확인을 추가했다. Markdown·JSON 보고서는 근거와 반증, 검색·실행 이력, 파일 계보를 담는다. 로컬 보존 패키지의 기본값은 기록·체크섬이며 명시한 사건 파일만 복사한다.
- **4단계 검증 범위.** Windows/Python 3.12에서 Ruff와 전체 시험 27건, 두 Skill 구조 검사를 통과했다. 현재 작업 환경에서 CLI로 오프라인 사건 생성 → 파일 등록 → 후보 판정 → 패키지 내보내기 → 5개 파일 재해시를 실행했다. Codex 0.148.0 app-server는 프로젝트 Skill을 활성 상태로 발견했다. 별도로 띄운 app-server의 기본 Windows 샌드박스에서 명령을 시작하는 시험은 실패했다. Finder의 현재 터미널 호출 경로를 확인했고, 수집 미디어 네이티브 검사에는 격리 워커가 남아 있다.
- **사용자 범위 설치.** `dist/lost-media-investigation.skill`과 독립 실행용 wheel을 생성했다. `lma`를 Windows 사용자 PATH에 설치하고, Skill을 `$HOME/.agents/skills`에 설치하고, `lost-media-agent`를 Codex 사용자 범위 stdio MCP로 등록했다. 기본 사건 저장소는 `%LOCALAPPDATA%\LostMediaAgent\workspace`다.
- **다른 프로젝트에서 검증.** Finder 밖 두 경로에서 설치된 `lma`가 같은 기본 저장소를 사용했고, Codex app-server는 Finder 밖 두 경로에서 사용자 Skill을 활성 상태로 발견했다. 같은 실행 파일을 연결한 Codex app-server에서 MCP 도구 38개가 로드됐고, 설치된 MCP의 상태 확인, 오프라인 사건 생성, 사건 조회를 Finder 밖에서 직접 호출했다. 전체 시험 30건을 통과했다.

## 1단계 · 로컬 코어와 공통 도구 계약

**대상 이슈** `LMA-001`–`LMA-007`, `LMA-013` 기반

- Python 프로젝트, 잠금 파일, 오프라인 fixture CI를 만든다. `Case`, `Clue`, `Task`, `Evidence`, `Artifact`, `Candidate`, `ToolRequest`, `ToolResult`의 공통 모델과 SQLite 마이그레이션을 정의한다.
- 입력을 임시 파일로 받은 뒤 크기와 SHA-256을 확인하고 내용 주소 기반 저장소(CAS)에 원자적으로 등록한다. 중복 파일은 바이트를 공유하며 사건 접근 권한과 원본·파생물 계보는 각각 기록한다.
- SQLite에 작업 상태와 예산을 저장한다. 작업 중복 키, 실행권 만료, 재시도, 일시 중지, 재개, 취소를 먼저 검증한다. 실행 중 프로세스를 종료하는 fixture로 누락 작업과 중복 실행 여부를 확인한다.
- 공통 등록소와 서비스에서 인자, 사건별 권한, 파일과 요청 한도를 검증한다. CLI·MCP·REST에 동일한 결과 상태와 스키마를 적용하고 `doctor`로 설치와 provider 가용성을 보고한다. 프로그램에 등록된 스키마를 바탕으로 Skill 도구 문서를 생성한다.

**완료 기준** 로컬 fixture 하나로 사건 생성 → 파일 등록 → 작업 실행 → 강제 종료 후 재개 → 증거 조회가 가능하다. CLI·MCP·REST의 계약 fixture가 같은 정규화 결과를 반환하고, 대상 호스트 한 곳에서 Skill과 MCP 또는 CLI 연결을 확인한다.

참고 저장소 [Pydantic](https://github.com/pydantic/pydantic), [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), [Huey](https://github.com/coleifer/huey). Huey는 SQLite 작업 큐와 재시도 구현의 참고 후보로 둔다.

## 2단계 · 웹 검색과 원문 수집

**대상 이슈** `LMA-008`, `LMA-015` 일부

- `search.web`에 SearXNG 또는 대체 공개 검색 provider 한 개를 연결한다. 검색어, 언어, 기간, 조회 결과 범위, 결과 수와 실패 상태를 기록한다. 호스트 검색 결과도 같은 스키마로 가져올 수 있게 한다.
- `web.fetch`는 공개 API·RSS 또는 표준 HTTP로 접근하고, 자바스크립트 렌더링이 필요한 공개 페이지에만 Playwright를 붙인다. 응답 본문에서 제목, 발행일, 인용 가능한 본문, 메타데이터, 링크를 추출한다.
- `insane-search`에서 공개 출처별 수집 경로와 한 응답에 본문·수집 이력을 담는 방식을 참고한다. LMA는 요청 URL, 최종 URL, 수집 시각, 사용한 경로, 상태, 원시 응답 참조를 보관한다. 접근 제한은 `blocked`로 기록하고 별도로 접근 가능한 공식 출처나 아카이브를 새 작업으로 등록한다.
- 웹 요청과 리다이렉트마다 대상 주소 정책을 적용하고 응답 크기·시간을 제한한다. 검색 결과의 스니펫은 단서로 등록하고 원문에서 확인한 관찰에는 별도 증거 ID를 부여한다.

**완료 기준** 검색어 하나로 후보 URL을 얻고, 원문에서 추출한 링크를 증거와 함께 조회할 수 있다. 빈 검색 결과, 접근 차단, 의존성 미설치, 요청 실패를 각각 재현하는 계약 시험을 통과한다.

참고 저장소 [insane-search](https://github.com/fivetaku/insane-search), [SearXNG](https://github.com/searxng/searxng), [Trafilatura](https://github.com/adbar/trafilatura), [extruct](https://github.com/scrapinghub/extruct), [feedparser](https://github.com/kurtmckee/feedparser), [Playwright Python](https://github.com/microsoft/playwright-python).

## 3단계 · 아카이브 조회와 전문 영상 검색

**대상 이슈** `LMA-009`–`LMA-012`, `LMA-014`

- Wayback은 CDX 목록 조회와 실제 캡처 회수를 개별 도구로 제공한다. Common Crawl은 인덱스가 반환한 범위에 대해 `206 Partial Content`와 길이를 확인한 뒤 WARC를 파싱한다. Internet Archive는 아이템 검색, 파일 목록, 권한이 확인된 파일 다운로드를 연결한다.
- `youtubevideofinder`를 영상 ID 조회 어댑터의 우선 후보로 검증한다. ID가 공식 주소나 신뢰할 수 있는 메타데이터와 연결되는지 확인하고, 실제 재생 가능한 파일, 썸네일, 제목 정보의 확보 상태를 기록한다.
- 내려받은 응답에서 크기, 파일 유형, SHA-256과 파싱 결과를 검사한다. FFprobe로 컨테이너를 검사하고 FFmpeg로 대표 프레임을 추출한다. 보존한 원본에는 변환을 적용하지 않는다.
- 웹 원문·아카이브·전문 도구에서 확인된 URL, 영상 ID, 제목을 다음 작업에 연결한다. 이미 시도한 작업은 조회 이력에서 찾아 중복을 제거한다.

**완료 기준** 영상 ID 하나로 검색 → 아카이브 캡처 → 확보 확인 → 증거 보고서가 이어진다. 고정 fixture에 온전한 영상, 썸네일만 있는 캡처, 메타데이터만 있는 캡처, 파일 주소의 HTML 오류 응답을 포함한다. 세 아카이브 경로의 계약 시험과 키 없이 사용할 수 있는 공개 경로의 소량 실시간 확인을 진행한다.

참고 저장소 [cdx_toolkit](https://github.com/commoncrawl/cdx_toolkit), [warcio](https://github.com/webrecorder/warcio), [internetarchive](https://github.com/jjjake/internetarchive), [youtubevideofinder](https://github.com/TheTechRobo/youtubevideofinder), [youtube-video-recovery](https://github.com/spiffelight/youtube-video-recovery), [FFmpeg](https://github.com/FFmpeg/FFmpeg).

## 4단계 · 증거 검증과 Codex 로컬 사용

**대상 이슈** `LMA-013`, `LMA-029`의 MVP 범위

- 후보마다 **식별**, **확보 범위**, **무결성** 상태를 기록하고 각 판단에 근거 ID를 연결한다. 동일한 원출처에 의존하는 미러와 인용을 묶고, 반증과 미해결 항목을 보고서에 표시한다.
- Markdown·JSON 보고서에 검색 이력, 실패·차단 경로, 시점, 캡처와 파일 ID, 파일 해시를 포함한다. 보존 묶음은 명세의 `manifest.json`, `evidence.jsonl`, `queries.jsonl`, `report.md`, 허용 파일, `SHA256SUMS`를 생성한다. BagIt과 RO-Crate는 교환용 포맷이 필요한 경우의 추가 후보로 둔다.
- Codex가 사용자 Skill을 발견하고 다른 작업 폴더에서도 로컬 CLI 또는 사용자 범위 MCP를 호출할 수 있게 연결한다. 파일 분석 격리, 주소·경로 검사, 원문과 지시 구분, 외부 전송 제한을 실제 활성 기능의 범위에서 검증한다.

**완료 기준** 텍스트·URL과 이미지·오디오·영상의 사건 입력이 동작한다. 단계 1–3의 연결, 증거 보고서, 원본 재해시, 취소·재개·예산, 보안 시험이 모두 통과한다. 파일의 자체 SHA-256은 보고서에 기록하고, 신뢰할 수 있는 외부 기준 해시와 일치할 때 `hash_verified`로 판정한다.

참고 저장소 [bagit-python](https://github.com/LibraryOfCongress/bagit-python), [ro-crate-py](https://github.com/ResearchObject/ro-crate-py).

## 5단계 · 다국어·커뮤니티·게임·미디어 확장

**대상 이슈** `LMA-015`–`LMA-024`, `LMA-030`

| 구현 묶음 | 작업과 완료 기준 | 참고 저장소 |
| --- | --- | --- |
| 다국어·공개 커뮤니티 | 한국어·중국어 중심으로 검색어를 확장하고 네이버를 연결한다. 원문과 번역 후보를 저장한다. 스레드에서 공개 원문·인용·누락 댓글과 부모 관계를 표시한다. | [OpenCC](https://github.com/BYVoid/OpenCC), [네이버 Open API](https://github.com/naver/naver-openapi-guide), [Hacker News API](https://github.com/HackerNews/API), [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift) |
| 옛 게임·APK | Flashpoint와 공개 카탈로그에서 후보를 찾고 정적 분석으로 패키지명, 버전, 서명 정보, 추가 데이터 목록을 확인한다. 동명 게임 두 개와 APK만 남은 fixture를 판별한다. | [Flashpoint Database API](https://github.com/FlashpointProject/flashpoint-database-api), [Androguard](https://github.com/androguard/androguard) |
| 미디어 단서·후보 대조 | OCR 좌표와 ASR 시점을 증거에 남긴다. 외부 지문 검색과 로컬 음원 비교의 결과를 구별하고, 로컬 비교에서 일치 구간을 반환한다. 이미지 해시 일치와 오탐을 검증한다. | [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [Chromaprint](https://github.com/acoustid/chromaprint), [audfprint](https://github.com/dpwe/audfprint), [ImageHash](https://github.com/JohannesBuchner/imagehash) |
| 전문 검색 확대 | 희귀 미디어 후보와 공개 재생목록의 유실 제목을 지원한다. 각 어댑터에서 성공·빈 결과·비가용을 구분한다. | [obscurity-engine](https://github.com/kylevision/obscurity-engine), [PLDL](https://github.com/hiretyler/PLDL), [archive-scout-VPS](https://github.com/CocoaCockatiel/archive-scout-VPS) |
| Codex 조사 흐름 | 도구와 근거 ID가 들어간 구조화 작업을 큐에 제출한다. 사건, 후보, 증거, 남은 예산, 중지·재개를 프로젝트 Skill과 로컬 명령으로 다룬다. | 기존 Agent Skill과 CLI |

**완료 기준** 광고 이미지에서 OCR 문구를 뽑아 과거 배포 페이지와 게임 판본을 찾는 fixture를 끝까지 실행한다. 추가 데이터가 없으면 누락 상태를 보고한다. 독립 음원 fixture에서 일치 구간을 반환하고, 같은 사건의 검색 기록과 증거를 Codex가 조회한다.

## 6단계 · 영상 구간 대조, 사이트 복원과 로컬 인수

**대상 이슈** `LMA-025`–`LMA-030`

- 프레임 순서와 타임스탬프로 후보 영상의 일치 구간과 시간 오차를 측정한다. 재인코딩, 자르기, 자막 추가, 반복 인트로가 포함된 양성·음성 fixture로 평가한다.
- 캡처별 HTML과 종속 리소스를 복원하고, 확보·누락·차단 상태와 리소스별 캡처 시점을 내보낸다. 여러 시점을 사용한 결과에는 합성 스냅샷 표시를 붙인다. 로컬 재생의 외부 네트워크 요청 차단을 검증한다.
- 기준 데이터셋과 평가 조건을 명시하고 정확도, 오탐, 후보 Recall@5, 일치 구간 오차를 기록한다. 명세에 제시된 품질 수치는 평가 목표로 사용한다. 공급자 제한과 설치·모델 요구 사항은 실제 검증 결과에 맞춰 기록한다.

**완료 기준** 명세 §20의 로컬 사용 조건과 매체별 인수 조건을 다시 검증한다. 프로젝트 Skill과 CLI에서 같은 사건 및 증거를 열 수 있고, 영상 구간·사이트 리소스별 결과를 원본과 실행 기록으로 추적할 수 있다.

참고 저장소 [PySceneDetect](https://github.com/Breakthrough/PySceneDetect), [Meta ThreatExchange의 vPDQ](https://github.com/meta/ThreatExchange), [pywb](https://github.com/webrecorder/pywb), [ReplayWeb.page](https://github.com/webrecorder/replayweb.page).

## 첫 작업 묶음

1. `LMA-001`–`LMA-003`으로 프로젝트와 SQLite·CAS를 만들고, 로컬 파일 한 개를 사건에 등록해 SHA-256과 출처를 조회한다.
2. `LMA-004`–`LMA-007`로 공통 도구 계약을 붙이고, 같은 사건을 CLI에서 생성한 뒤 MCP에서 조회한다. 작업 중단 후 재개를 고정 fixture로 검증한다.
3. `LMA-008`–`LMA-014`의 연동을 한 사건에 이어 붙인다. 검색 결과에서 과거 URL을 얻고, 아카이브와 전문 영상 도구로 확인하고, 확보 상태와 근거가 들어간 보고서를 내보낸다.

명세의 `archive.recover_site`에는 도구 목록의 P1과 작업 분해표의 P2가 함께 표기되어 있다. 사이트 전체 복원과 안전한 재생은 후속 분석에 배치하며, 개별 캡처와 payload 확보는 기본 조사에 포함한다.
