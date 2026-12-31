# memtomem

[English](README.md) · **한국어**

[공식 웹사이트](https://memtomem.com/ko/ltm/) · [English](https://memtomem.com/ltm/) · [작업 인계 체험](https://memtomem.com/ko/ltm/#handoff) · [기술 문서](https://memtomem.com/ko/ltm/overview/) · [Python SDK 문서](https://memtomem.com/ko/developers/memtomem/)

> 한 코딩 에이전트에서 멈춘 작업을 다른 에이전트에서 이어 갈 수 있습니다. memtomem은 한 일, 결정, 다음 할 일을 내 컴퓨터에 Markdown 파일로 저장합니다. 이어받는 에이전트는 이 기록을 현재 Git 저장소와 대조한 뒤 작업을 계속합니다.

<p align="center">
  <img src="docs/assets/handoff-demo-ko.gif" width="720" alt="Claude Code가 재시도 함수를 최대 3번으로 제한하고 jitter는 나중으로 미룬 뒤 /memtomem:handoff save를 실행합니다. Codex CLI가 작업을 이어받아 Git 상태를 대조하고 테스트 5개를 다시 실행한 다음 커밋할지 묻습니다.">
</p>

<p align="center"><sub><code>claude -p</code>와 <code>codex exec</code>의 실제 출력입니다. 시간은 편집했습니다.</sub></p>

저장한 메모는 키워드로 검색할 수 있고, 임베딩을 켜면 의미가 비슷한 메모도 찾을 수 있습니다. 기본 설정에서는 훅 없이 작동하며, 사용자나 에이전트가 memtomem을 호출할 때만 기억이 바뀝니다.

**[브라우저에서 웹 UI 체험하기](https://memtomem.github.io/memtomem/)** — 설치 없이 예시 메모를 검색해 보세요. 입력한 내용은 브라우저 안에만 남습니다.

## 시작하기

명령 한 줄로 memtomem을 설치하고, 코딩 에이전트에 연결하고, 찾은 기억까지 확인할 수 있습니다.

**macOS, Linux**

```bash
curl -fsSL https://raw.githubusercontent.com/memtomem/memtomem/main/install.sh | sh
```

**Windows**

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/memtomem/memtomem/main/install.ps1 | iex"
```

질문도, 관리자 권한도 필요 없습니다. [uv](https://docs.astral.sh/uv/)가 없으면 설치하고(Python 3.12는 필요할 때 uv가 내려받습니다) `memtomem[all]`을 설치한 뒤 `mm setup`을 실행합니다.

- 기억 저장소를 만듭니다. 이미 있으면 기존 설정을 그대로 둡니다.
- Claude Code와 Codex CLI가 남긴 기억 파일을 색인하고, 없으면 첫 메모 하나를 씁니다.
- 설치된 에이전트를 찾아 연결합니다. Claude Code, Codex CLI, Cursor, Antigravity CLI, OpenCode, Kimi Code, Hermes Agent, OpenClaw를 지원합니다.

처음 실행할 때 약 580MB를 내려받습니다(Linux arm64 기준). 의미 검색 모델은 디스크에서 약 490MB를 차지합니다. 모델을 받지 못하면 키워드 검색으로 설정하고, 나중에 의미 검색을 켜는 명령을 출력합니다. 모델 없이 쓰려면 `sh` 뒤에 `-s -- --preset minimal`을 붙이세요. 에이전트 연결을 해제하려면 `mm setup --undo`를 실행하세요. 일부 에이전트는 직접 실행할 명령을 출력합니다. Alpine Linux는 지원하지 않습니다.

한국어 형태소 분석(`kiwipiepy`)이 필요하면 `mm setup` 대신 `mm init`에서 **Korean-optimized**를 고르세요. 먼저 [한국어 메모와 검색](#한국어-메모와-검색)을 읽어 보세요.

직접 하나씩 설치하려면 아래를 따르세요.

먼저 두 가지를 준비하세요.

- [uv](https://docs.astral.sh/uv/getting-started/installation/). 플러그인이 서버를 시작할 때 쓰는 `uvx`도 함께 설치됩니다. uv가 찾거나 내려받을 수 있는 Python 3.12가 필요합니다.
- 플러그인을 추가할 에이전트([Claude Code](https://code.claude.com/docs/en/quickstart) 또는 [Codex CLI](https://learn.chatgpt.com/docs/codex/cli)). 설치하고 로그인한 상태여야 합니다.

memtomem을 MCP 서버로 직접 등록해 둔 적이 있다면, 플러그인을 쓰기 전에 [Keep manual MCP and plugin skills](docs/guides/mcp-clients.md#keep-manual-mcp-and-plugin-skills)를 읽어 보세요.

`mm` CLI를 설치합니다.

```bash
uv tool install --python 3.12 'memtomem[all]'
```

터미널에서 `mm`을 찾지 못하면 `uv tool update-shell`을 실행하고 새 터미널을 여세요.

그다음 쓰는 에이전트에 플러그인을 추가합니다. 작업을 두 에이전트 사이에서 넘기려면 둘 다 설치하세요.

**Claude Code**

```bash
claude plugin marketplace add memtomem/memtomem
claude plugin install memtomem@memtomem
```

**Codex CLI**

```bash
codex plugin marketplace add memtomem/memtomem
codex plugin add memtomem@memtomem
```

마지막으로 프로젝트의 Git 루트에서 기억 저장소를 등록합니다. `.memtomem/memories.local`을 만들고 `.gitignore`에 추가하는 명령입니다.

```bash
mm mem init --scope project_local
```

### 첫 작업 인계

1. 같은 Git 루트에서 새 세션을 열고 평소처럼 작업합니다.
2. 세션을 닫기 전에 Claude Code에서는 `/memtomem:handoff save`, Codex CLI에서는 `$memtomem:memtomem-handoff save`를 실행합니다. 에이전트가 `handoff_id`를 알려 줍니다.
3. 같은 Git 루트에서 다른 세션을 엽니다. 어느 에이전트든 괜찮습니다. Claude Code에서는 `/memtomem:handoff resume <handoff_id>`, Codex CLI에서는 `$memtomem:memtomem-handoff resume <handoff_id>`를 실행합니다. 에이전트가 기록을 현재 저장소와 대조한 뒤 작업을 이어 갑니다.

ID를 잊었다면 Claude Code에서 `/memtomem:brief`, Codex CLI에서 `$memtomem:memtomem-brief`를 실행해 확인하세요.

명령이 보이지 않거나 서버가 응답하지 않으면 [바이브코딩 빠른 시작](docs/guides/vibe-coding-getting-started-ko.md)의 연결 확인 단계를 따라 하세요. 개인 메모를 저장하고 검색하는 방법도 이 가이드에 있습니다.

OpenCode, Kimi Code, Antigravity, Cursor의 설치 방법은 영어 README의 [Coding agents](README.md#coding-agents)에서 확인하세요. 다른 MCP 클라이언트를 사용한다면 [MCP Client Setup](docs/guides/mcp-clients.md)을 참고하세요.

## 세션 루프

플러그인의 세 가지 기능을 사용하면 세션이나 코딩 에이전트를 바꿔도 프로젝트 작업을 이어 갈 수 있습니다.

<p align="center">
  <img src="docs/assets/session-loop.svg" width="480" alt="Claude Code의 첫 세션이 /memtomem:handoff save로 프로젝트의 .memtomem/memories.local Markdown 파일에 체크포인트 기록 하나를 씁니다. Codex CLI의 두 번째 세션은 $memtomem:memtomem-brief로 handoff ID와 업데이트를 확인하고 $memtomem:memtomem-handoff resume으로 체크포인트를 불러옵니다. 작업과 커밋 뒤 Claude Code로 돌아와 /memtomem:harvest가 결정·수정·선호를 같은 파일에 다시 기록합니다.">
</p>

- `handoff save`는 프로젝트의 `.memtomem/memories.local`에 Markdown 기록 하나를 씁니다.
- `brief`는 읽기만 합니다.
- `harvest`는 결정, 버그 수정, 선호를 각각 별도 항목으로 저장합니다.

세 기능을 사용하려면 먼저 [시작하기](#시작하기)의 `mm mem init` 명령으로 프로젝트 기억 저장소를 등록하세요. 저장소를 등록하지 않으면 세 기능 모두 실행을 중단합니다.

세 기능은 직접 호출할 때만 실행됩니다. 작동 방식과 확인 절차, 에이전트별 명령 이름은 [Project workflows](docs/guides/project-workflows.md)에서 확인하세요. 여러 도구를 번갈아 쓴다면 [여러 코딩 에이전트 사이에서 직접 작업 인계하기](docs/guides/integrations/user-controlled-handoff-ko.md)를 참고하세요.

## memtomem의 특징

- **메모는 일반 Markdown 파일입니다.** 직접 읽고 수정하거나 Git으로 변경 이력을 관리할 수 있습니다. 일별 파일(day-file)의 네임스페이스를 포함해 검색 인덱스는 이 `.md` 파일들로 다시 만들 수 있습니다. 태그 수정 내역과 작업 상태는 데이터베이스에만 저장됩니다([인덱스를 다시 만들 때 복원되는 정보](docs/guides/reference.md#what-a-rebuild-restores)).
- **기본 설정에서는 직접 호출할 때만 작동합니다.** CLI에서 `mm add`를 실행하거나 MCP로 `mem_add`, `mem_index` 등을 호출하세요. 클라이언트 훅은 필요할 때 따로 설치하거나 제거할 수 있습니다.
- **여러 도구에서 같은 메모를 찾을 수 있습니다.** Claude Code, Codex CLI, OpenCode, Kimi Code, Antigravity가 하나의 로컬 저장소를 공유합니다. 다른 MCP 클라이언트에서도 이 저장소를 검색할 수 있습니다.

## 데이터는 내 컴퓨터에

memtomem 서버는 내 컴퓨터에서 실행되고, 데이터베이스와 Markdown 파일도 그곳에 남습니다. 기본 설정에서는 BM25 키워드 검색만 사용하며, 검색을 위해 메모 본문을 외부 모델이나 리랭커로 보내지 않습니다.

- 일부 연동 기능은 외부 서비스로 텍스트를 보냅니다. 이 기능들은 직접 설정하기 전까지 꺼져 있습니다.
- 루프백 주소로 보낸 요청도 HTTP 프록시를 거치거나 로컬 서버가 외부 모델에 전달하면 내 컴퓨터 밖으로 나갈 수 있습니다.
- MCP 도구는 요청한 AI 클라이언트에 메모 본문을 돌려줍니다. 그 뒤 클라이언트가 모델 제공업체에 어떤 내용을 보낼지는 memtomem이 제어할 수 없습니다.

설정별 전송 내용과 시점, 목적지는 [What leaves your machine](docs/guides/configuration.md#what-leaves-your-machine)에 정리되어 있습니다.

## 한국어 메모와 검색

`mm init`에서 선택한 프리셋에 따라 검색 방식이 달라집니다.

| Preset | 키워드 검색(BM25) 토크나이저 | 의미 검색 | 모델 다운로드 |
|---|---|---|---|
| **Minimal** | `unicode61` | 없음 | 없음 |
| **English** | `unicode61` | `multilingual-e5-small`(한국어 포함 다국어) | 첫 사용 때 |
| **Korean-optimized** | `kiwipiepy`(한국어 형태소 분석) | `multilingual-e5-small`(English와 같음) | 첫 사용 때 |

- 빠른 시작에서는 모델을 내려받지 않는 Minimal 설정으로 새 저장소를 만듭니다. 의미 검색은 나중에 `mm init`을 다시 실행해 추가할 수 있습니다. 모델과 제공자 비교는 [Embeddings](docs/guides/embeddings.md)에 있습니다.
- **Korean-optimized**를 선택했다면 같은 저장소를 쓰는 모든 프로세스의 실행 환경에 `korean` 추가 패키지(`kiwipiepy`)를 설치하세요.

  Claude Code와 Codex CLI 플러그인은 `memtomem[onnx]`로 서버를 실행합니다. 여기에는 `kiwipiepy`가 없어 서버가 대신 `unicode61`을 사용하고, `mem_status`에 `tokenizer_fallback` 경고가 표시됩니다. 이 서버와 `kiwipiepy`를 쓰는 프로세스가 같은 저장소에 메모를 쓰면 한 인덱스에 두 방식의 토큰이 섞여 한국어 키워드 검색에서 일부 메모가 누락될 수 있습니다.
- 웹 UI(`mm web`)를 사용하려면 `web` 추가 패키지가 필요합니다(`memtomem[all]`에 포함). 브라우저 언어가 한국어면 웹 UI도 한국어로 표시됩니다. 화면에서 언어를 바꾸면 그 선택이 브라우저 언어보다 우선합니다.

## 한국어 자료

| 자료 | 내용 |
|---|---|
| [Python SDK 빠른 시작](https://memtomem.com/ko/developers/memtomem/) | 메모 저장·검색, [저장소 선택](https://memtomem.com/ko/developers/memtomem/stores/), [API 레퍼런스](https://memtomem.com/ko/developers/memtomem/api/) |
| [Claude Code·Codex CLI 바이브코딩 빠른 시작](docs/guides/vibe-coding-getting-started-ko.md) | 플러그인 설치, 첫 기억 저장·검색 |
| [프로젝트 업무별 memtomem 체험](docs/guides/workflow-packages-ko.md) | 개발자, PM·기획자, 새 팀원, 에이전트 운영자를 위한 업무 패키지 |
| [여러 코딩 에이전트 사이에서 직접 작업 인계하기](docs/guides/integrations/user-controlled-handoff-ko.md) | 작업 상태 확인과 다음 단계 승인 절차 |
| [새 세션에서 프로젝트 결정 다시 찾기](examples/onboarding/retry-policy/README.md) | 작은 예제 프로젝트로 결정과 근거 찾기 실습 |
| [예제 노트북](examples/notebooks/README.md) | 한국어 실습 노트북 포함, API 키 없이 실행 |

나머지 가이드는 영어입니다. 전체 목록은 [All guides](docs/guides/README.md)에 있습니다.

## 안정성

memtomem은 베타(`0.x`)입니다. 기능별 변경 조건은 영어 README의 [Stability](README.md#stability)에 있습니다.

## 피드백과 기여

질문과 버그 제보: [Issues](https://github.com/memtomem/memtomem/issues) · [Discussions](https://github.com/memtomem/memtomem/discussions)

기여 방법은 [CONTRIBUTING.md](CONTRIBUTING.md)에 있습니다. 처음이라면 [`good first issue`](https://github.com/memtomem/memtomem/labels/good%20first%20issue) 라벨이 붙은 이슈부터 보세요.

## 라이선스

[Apache License 2.0](LICENSE). 기여는 [Contributor License Agreement](CLA.md) 조건으로 받습니다.
