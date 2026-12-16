# memtomem

[English](README.md) · **한국어**

[공식 웹사이트](https://memtomem.com/ko/ltm/) · [English](https://memtomem.com/ltm/) · [작업 인계 체험](https://memtomem.com/ko/ltm/#handoff) · [기술 문서](https://memtomem.com/ko/ltm/overview/) · [Python SDK 문서](https://memtomem.com/ko/developers/memtomem/)

> AI 코딩 에이전트를 위한 로컬 우선 장기 기억입니다. 기억은 내가 소유하는 Markdown 파일로 남고, 키워드 검색과 의미 검색을 함께 써서 다시 찾습니다. 핵심 사용 방식은 기본적으로 hook 없이 동작합니다. 기억은 사용자나 에이전트가 memtomem을 호출할 때만 바뀝니다.

**[브라우저에서 Web UI 체험하기](https://memtomem.github.io/memtomem/)**: 합성 노트로 동작하는 데모입니다. 설치할 것이 없고, 입력한 내용은 페이지 밖으로 나가지 않습니다.

## 시작하기

Claude Code나 Codex CLI를 쓴다면 [Claude Code·Codex CLI 바이브코딩 빠른 시작](docs/guides/vibe-coding-getting-started-ko.md)을 따라가세요. 플러그인 설치부터 첫 기억 저장·검색까지를 10~15분 안에 마치는 것을 목표로 안내합니다.

필요한 것은 두 가지입니다.

- [uv](https://docs.astral.sh/uv/getting-started/installation/). 플러그인이 서버를 시작할 때 쓰는 `uvx`도 함께 설치됩니다. uv가 찾거나 내려받을 수 있는 Python 3.12가 필요합니다.
- 플러그인을 추가할 에이전트([Claude Code](https://code.claude.com/docs/en/quickstart) 또는 [Codex CLI](https://learn.chatgpt.com/docs/codex/cli)). 설치하고 로그인한 상태여야 합니다.

OpenCode, Kimi Code, Antigravity, Cursor는 각자의 설치 절차가 있습니다. 영어 README의 [Coding agents](README.md#coding-agents)를 보세요. 그 밖의 MCP 클라이언트는 [MCP Client Setup](docs/guides/mcp-clients.md)에 있습니다.

## 세션 루프

플러그인 워크플로 세 가지가 프로젝트의 기억을 한 세션에서 다음 세션으로, 한 코딩 에이전트에서 다른 에이전트로 이어 줍니다.

<p align="center">
  <img src="docs/assets/session-loop.svg" width="480" alt="Claude Code의 첫 세션이 /memtomem:handoff save로 프로젝트의 .memtomem/memories.local Markdown 파일에 체크포인트 기록 하나를 씁니다. Codex CLI의 두 번째 세션은 $memtomem-brief로 handoff ID와 업데이트를 확인하고 $memtomem-handoff resume으로 체크포인트를 불러옵니다. 작업과 커밋 뒤 Claude Code로 돌아와 /memtomem:harvest가 결정·수정·선호를 같은 파일에 다시 기록합니다.">
</p>

- `handoff save`는 프로젝트의 `.memtomem/memories.local`에 Markdown 기록 하나를 씁니다.
- `brief`는 읽기만 합니다.
- `harvest`는 결정, 버그 수정, 선호를 각각 별도 항목으로 저장합니다.

셋 다 프로젝트 기억 저장소가 등록되어 있어야 하며, 없으면 멈춥니다. 등록 명령은 [빠른 시작의 해당 절](docs/guides/vibe-coding-getting-started-ko.md#프로젝트-전용-기억-저장소-만들기)에 있고, 프로젝트의 Git 루트에서 실행합니다.

셋 다 직접 호출할 때만 실행되고, 백그라운드에서 도는 것은 없습니다. 모드와 확인 절차, 에이전트별 이름은 [Project workflows](docs/guides/project-workflows.md)에 있습니다. 여러 코딩 에이전트를 번갈아 쓴다면 [사용자 주도 멀티 코딩 에이전트 Handoff 운영 가이드](docs/guides/integrations/user-controlled-handoff-ko.md)를 보세요.

## memtomem의 특징

- **파일은 내 것으로 남습니다.** 기억은 읽고, 고치고, 버전 관리할 수 있는 일반 `.md` 파일입니다. 검색 인덱스는 이 파일들로 다시 만들어지며 day-file 네임스페이스도 포함됩니다. 태그 편집과 작업 상태는 데이터베이스에만 있습니다([재구성으로 복원되는 것](docs/guides/reference.md#what-a-rebuild-restores)).
- **기본은 명시적 호출입니다.** 기억 작업은 CLI나 MCP 호출(`mm add`, `mem_add`, `mem_index`) 같은 명시적인 동작으로 실행됩니다. 선택 사항인 클라이언트 hook은 따로 설치하고 제거할 수 있는 통합이며, 숨은 기본 동작이 아닙니다.
- **저장소 하나를 여러 도구가 씁니다.** Claude Code, Codex CLI, OpenCode, Kimi Code, Antigravity가 로컬 저장소 하나를 함께 쓰고, 어떤 MCP 클라이언트든 그 저장소를 검색할 수 있습니다.

## 데이터는 내 컴퓨터에

memtomem 서버는 내 컴퓨터에서 실행되고, 데이터베이스와 Markdown 파일도 그곳에 남습니다. 기본 설정(BM25 검색만 사용, LLM 없음, reranker 없음)에서는 서버가 메모 본문을 어디에도 보내지 않습니다.

- 일부 선택형 provider는 외부 서비스로 텍스트를 보냅니다. 각각은 직접 설정하기 전까지 꺼져 있습니다.
- loopback 주소로 보낸 요청도 HTTP 프록시를 거치도록 환경이 설정되어 있거나, 로컬 서버가 요청을 호스팅 모델로 넘기면 내 컴퓨터 밖으로 나갈 수 있습니다.
- 이와 별개로 MCP 도구는 호출한 AI 클라이언트에 메모 본문을 돌려줍니다. 그 클라이언트가 자기 모델 provider에 무엇을 보내는지는 memtomem이 제어하지 않습니다.

설정마다 무엇을, 언제, 어디로 보내는지는 [What leaves your machine](docs/guides/configuration.md#what-leaves-your-machine)에 정리되어 있습니다.

## 한국어 메모와 검색

`mm init`의 preset이 검색 방식을 정합니다.

| Preset | 키워드 검색(BM25) 토크나이저 | 의미 검색 | 모델 다운로드 |
|---|---|---|---|
| **Minimal** | `unicode61` | 없음 | 없음 |
| **English** | `unicode61` | `multilingual-e5-small`(한국어 포함 다국어) | 첫 사용 때 |
| **Korean-optimized** | `kiwipiepy`(한국어 형태소 분석) | `multilingual-e5-small`(English와 같음) | 첫 사용 때 |

- 빠른 시작은 새 저장소를 모델 다운로드가 없는 Minimal로 시작합니다. 의미 검색은 나중에 `mm init`을 다시 실행해 추가할 수 있습니다. 모델과 provider 비교는 [Embeddings](docs/guides/embeddings.md)에 있습니다.
- Korean-optimized preset은 그 저장소를 쓰는 모든 프로세스에 `korean` extra(`kiwipiepy`)가 설치되어 있어야 합니다. Claude Code·Codex CLI 플러그인의 서버는 `memtomem[onnx]`로 실행되어 `kiwipiepy`가 없습니다. 그래서 이 preset의 저장소에서는 플러그인 서버가 `unicode61`로 대신 처리하고, 그 서버의 `mem_status`가 `tokenizer_fallback` 경고를 표시합니다. 플러그인 서버와 `kiwipiepy`가 있는 프로세스가 같은 저장소에 기억을 쓰면 한 검색 인덱스에 두 토큰 형식이 섞여, 한국어 키워드 검색이 메모를 놓칠 수 있습니다.
- Web UI(`mm web`)는 `web` extra가 필요합니다(`memtomem[all]`에 포함). 브라우저 언어가 한국어면 Web UI가 한국어로 표시됩니다. 화면에서 언어를 바꾸면 그 선택이 브라우저 언어보다 우선합니다.

## 한국어 자료

| 자료 | 내용 |
|---|---|
| [Python SDK 빠른 시작](https://memtomem.com/ko/developers/memtomem/) | 메모 저장·검색, [저장소 선택](https://memtomem.com/ko/developers/memtomem/stores/), [API 레퍼런스](https://memtomem.com/ko/developers/memtomem/api/) |
| [Claude Code·Codex CLI 바이브코딩 빠른 시작](docs/guides/vibe-coding-getting-started-ko.md) | 플러그인 설치, 첫 기억 저장·검색 |
| [프로젝트 업무별 memtomem 체험](docs/guides/workflow-packages-ko.md) | 개발자, PM·기획자, 새 팀원, 에이전트 운영자를 위한 업무 패키지 |
| [사용자 주도 멀티 코딩 에이전트 Handoff 운영 가이드](docs/guides/integrations/user-controlled-handoff-ko.md) | 여러 코딩 에이전트를 오가며 작업 이어 가기 |
| [새 세션에서 프로젝트 결정 다시 찾기](examples/onboarding/retry-policy/README.md) | 작은 예제 프로젝트로 결정과 근거 찾기 실습 |
| [예제 노트북](examples/notebooks/README.md) | 한국어 실습 노트북 포함, API 키 없이 실행 |

나머지 가이드는 영어입니다. 전체 목록은 [All guides](docs/guides/README.md)에 있습니다.

## 안정성

memtomem은 베타(`0.x`)입니다. 어떤 기능이 어떤 조건으로 바뀌는지는 영어 README의 [Stability](README.md#stability)에 있습니다.

## 피드백과 기여

질문과 버그 제보: [Issues](https://github.com/memtomem/memtomem/issues) · [Discussions](https://github.com/memtomem/memtomem/discussions)

기여 방법은 [CONTRIBUTING.md](CONTRIBUTING.md)에 있습니다. 처음이라면 [`good first issue`](https://github.com/memtomem/memtomem/labels/good%20first%20issue) 라벨이 붙은 이슈부터 보세요.

## 라이선스

[Apache License 2.0](LICENSE). 기여는 [Contributor License Agreement](CLA.md) 조건으로 받습니다.
