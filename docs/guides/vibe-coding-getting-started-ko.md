# Claude Code·Codex CLI 바이브코딩 빠른 시작

**대상**: Claude Code 또는 Codex CLI에서 코딩을 시작했고, memtomem은
처음 사용하는 사람

**목표**: 10~15분 안에 기억 하나를 저장하고, 새 세션에서도 출처와
함께 다시 찾기

English version: [Claude Code & Codex CLI plugin quickstart](plugin-quickstart.md)

memtomem은 AI가 이전 대화와 프로젝트 결정을 세션 너머에서도 찾아
쓸 수 있게 해 주는 Markdown-first 장기 기억 도구입니다. 이 가이드는
복잡한 검색 설정 없이 플러그인과 기본 키워드 검색만으로 첫 성공을 만듭니다.

## 이 가이드에서 할 일

1. `uvx`와 평소 쓰는 AI 도구 하나를 확인합니다.
2. 사용자 기억 저장소를 한 번 초기화합니다.
3. Claude Code 또는 Codex CLI 플러그인 하나만 설치합니다.
4. 개인 선호 하나를 저장하고 같은 단어로 검색합니다.
5. 새 세션에서 출처와 함께 다시 찾습니다.

처음에는 기존 프로젝트 전체를 인덱싱하거나 임베딩·자동화를 설정하지
않습니다. 작은 성공을 먼저 확인한 뒤 필요한 기능만 추가합니다.

## 먼저 알아둘 세 가지

| 놓을 곳 | 적합한 내용 | 특징 |
|---|---|---|
| 현재 대화 | 지금 풀고 있는 문제, 임시 아이디어 | 새 세션에서 사라질 수 있음 |
| `CLAUDE.md` / `AGENTS.md` | 반드시 지켜야 할 프로젝트 규칙과 검증 명령 | 작업 시작부터 적용되는 지침 |
| memtomem | 과거 결정, 조사 결과, 반복 절차 | 필요할 때 직접 저장하고 여러 도구에서 같은 저장소를 검색 |

- **항상 지켜야 하는 규칙**은 `CLAUDE.md`나 `AGENTS.md`에 둡니다.
- **나중에 찾아볼 결정과 근거**는 memtomem에 둡니다.
- **아직 검토 중인 생각**은 대화에만 두고 확정된 뒤 저장합니다.

memtomem은 대화 전체를 자동으로 녹화하지 않습니다. 기본 플러그인에서
기억 저장과 인덱싱은 사용자가 요청했을 때만 실행됩니다.

## 1. 준비: 평소 쓰는 도구 하나만 확인

터미널에서 `uv`와 `uvx`를 확인합니다.

```bash
uv --version
uvx --version
```

명령을 찾지 못하면 [uv 공식 설치 안내](https://docs.astral.sh/uv/getting-started/installation/)를
따른 뒤 터미널을 새로 여세요. 첫 실행에는 정확히 고정된 패키지를 내려받을
네트워크 연결이 필요하고, 아래 명령은 uv에 Python 3.12를 요청합니다(무엇이
필요한지는 2단계에서 설명합니다). 임베딩 모델이나 API key는 필요하지 않습니다.

그다음 평소 쓰는 도구 **하나만** 확인합니다.

```bash
claude --version  # Claude Code를 쓸 때
codex --version   # Codex CLI를 쓸 때
```

아직 설치하지 않았다면 설치 과정을 이 문서에 중복하지 않고 공식 안내를
따릅니다.

- [Claude Code 공식 빠른 시작](https://code.claude.com/docs/en/quickstart)
- [Codex CLI 공식 문서](https://learn.chatgpt.com/docs/codex/cli)

설치와 로그인을 마친 뒤 이 페이지로 돌아오세요.

## 2. 공통 준비: 사용자 기억 저장소를 한 번 초기화

Claude Code와 Codex CLI 중 어느 쪽을 쓰더라도 완전히 새 환경에서는
다음 두 명령을 한 번 실행합니다.

**이미 저장된 기억이나 설정이 있다면 초기화 명령은 건너뛰세요.** 대신 무엇을
실행할지는 설정이 어디에 있는지에 따라 다릅니다.

- 예전 초기화가 쓴 `~/.memtomem/config.json`에 있다면: 아래 상태 명령만
  실행하세요. 기존 ONNX/E5 설정이 보이는 것은 정상입니다. 이 체험을 위해 기존
  모델이나 DB를 바꾸지 않습니다.
- `~/.memtomem/config.d/` fragment나 `MEMTOMEM_*` 환경 변수에만 있다면: 두 명령
  모두 실행하지 않습니다. 대신 이 단계 끝에 나온 대로 설정을 미리 봅니다.
  `mm status`는 `config.json`이 없으면 그 설정이 저장소를 지정하고 있어도
  `memtomem is not configured`라고 알립니다. 이때 초기화하면 새로 쓰인
  `config.json`이 fragment에서 지정한 database path, 기억 디렉터리, 임베딩 모델을
  덮어써서 이미 있는 저장소가 비어 보일 수 있습니다. 환경 변수는 자기가 지정한
  설정에서는 여전히 우선하지만, 지정하지 않은 설정(기억 디렉터리 등)은 초기화가
  채워 넣습니다.

```bash
uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' mm init --preset minimal --non-interactive --mcp skip
uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' mm status
```

이 명령과 플러그인이 서버를 띄우는 명령은 `--python 3.12`를 넘기므로,
uv가 찾거나 내려받을 수 있는 Python 3.12가 필요합니다. 기본 설정에서는
Python 3.12를 찾지 못하면 uv가 내려받지만, uv가 Python을 스스로 내려받지
않도록 설정된 경우(uv 설정의 `python-downloads = "never"` 또는 `"manual"`)
더 새로운 Python만 있는 컴퓨터에서는 `No interpreter found for Python 3.12`로
멈추고 플러그인 서버도 시작되지 않습니다. 오프라인인 uv도 Python을 내려받을
수 없으므로, 패키지가 이미 캐시돼 있어도 Python 3.12를 미리 설치해 두지
않았다면 플러그인 서버가 시작되지 않습니다. 먼저 Python 3.12를 설치하세요
(`uv python install 3.12`는 `"manual"`에서는 내려받고 `"never"`에서는
거부됩니다). 또는 플러그인 대신, [시작 가이드의 Quickstart](getting-started.md#quickstart)를
따라 지금 있는 Python으로 memtomem을 설치하고 저장소를 준비한 뒤(이미 저장된
기억이나 설정이 있다면 그 가이드의 설치 명령만 실행합니다), [MCP 클라이언트 수동
설정](mcp-clients.md)에 나온 대로 쓰는 도구에 `memtomem-server`를 등록하세요.

`--mcp skip`은 다음 단계의 플러그인이 MCP 연결을 제공하므로 다른
클라이언트 설정을 건드리지 않겠다는 뜻입니다.
기존 ONNX 설정도 사용할 수 있도록 필요한 패키지를 함께 설치하지만,
새 저장소는 임베딩 모델 없는 BM25 기본 설정으로 시작합니다.

상태 명령을 실행했다면 출력에서 다음을 확인합니다.

- storage와 database path(기억 저장 위치), 사용자 계층 쓰기 경로(`User sources`의 첫 항목)가 표시된다.
- source와 chunk(검색된 문서 조각) 수가 0이어도 정상이다.
- `provider=none` 또는 BM25-only는 오류가 아니라 기본 키워드 검색 상태다.

database path와 사용자 계층 쓰기 경로는 나중에 두 도구가 같은 저장소를 보는지 확인할 때 사용합니다.

설정이 `config.d/` fragment나 `MEMTOMEM_*` 환경 변수에만 있다면 대신 다음으로
미리 봅니다.

```bash
uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' mm config show
```

경고가 나오면(일부는 stderr로 나옵니다) fragment나 설정이 쓴 대로 적용되지
않았다는 뜻입니다. 이 미리 보기는 이 터미널이 보는 설정만 보여 주고 플러그인
서버는 다른 환경 변수를 볼 수 있으므로 최종 확인이 아닙니다. 기억을 저장하기 전에
[3단계](#실제-연결-확인하기)나 [4단계](#4-경로-b-codex-cli-플러그인-설치)의
플러그인 status 확인으로 database path와 사용자 계층 쓰기 경로(`User sources`)가
설정에 적은 값인지 확인하세요.

## 3. 경로 A: Claude Code 플러그인 설치

### 설치 전: 이 프로젝트에서 사용할 연결 하나 고르기

터미널을 **온보딩 프로젝트 루트**에서 엽니다. 다음 진단도 같은 폴더에서 실행합니다.

```bash
uvx --python 3.12 --from "memtomem[all]==0.8.0" mm doctor --claude-mcp
```

플러그인은 `mm`을 PATH에 설치하지 않으므로 위의 고정 버전 명령을 사용합니다.
CLI를 별도로 설치했다면 `mm doctor --claude-mcp`도 같은 진단입니다.

이 명령은 MCP **등록 충돌**을 확인합니다. 종료 코드 `0`은 감지된 충돌 없음,
`1`은 중복 위험, `2`는 확인 불완전입니다. `0`이 실제 MCP 연결 성공을 뜻하지는 않습니다.
별도 `[all]` 환경에서 진단해도 플러그인 서버의 패키지를 설치하거나 고치지는 않습니다.

설치 전에는 진단 도구가 현재 버전에 내장된 플러그인 실행 명령을 기존 등록 정보와 비교합니다.
마켓플레이스에 더 최신 버전이 올라와 있다면 실행 명령이 다를 수 있어 결과가 `0`이어도 중복 가능성이 남습니다.
설치 후에 진단을 한 번 더 실행하세요. 이때는 설치한 플러그인의 실제 실행 명령과 비교합니다.

기존 수동 등록이 있으면 Claude Code의 `/mcp`에서 이름·범위와 플러그인 서버를 구분합니다.
플러그인을 사용할 프로젝트에서는 **수동 서버만 이 프로젝트에서 비활성화**합니다.
다른 프로젝트에서도 쓰는 user 등록을 전역 삭제하지 마세요. 서버 프로세스가 여럿이라는
사실만으로 중복 등록이라고 판단하지 않습니다. 다른 에디터 세션일 수도 있습니다.

### 프로젝트 범위를 명시해 설치하기

같은 프로젝트 루트의 터미널에서 실행합니다. 이 설치는 다른 프로젝트의 연결을 대체하지 않습니다.

```bash
claude plugin marketplace add memtomem/memtomem
claude plugin install memtomem@memtomem --scope project
claude plugin list --json
claude plugin details memtomem@memtomem
```

플러그인이 이미 설치돼 있다면 마켓플레이스와 플러그인을 차례로 업데이트하세요.

```bash
claude plugin marketplace update memtomem
claude plugin update memtomem@memtomem --scope project
```

설치 목록에서 사용할 프로젝트의 `memtomem@memtomem` 항목을 확인하세요.
`version`과 `projectPath`가 맞고 **`enabled: true`**여야 합니다.
컴포넌트 목록에는 `status`를 포함한 스킬 9개와 MCP 서버 `memtomem` 1개가 있어야 합니다.

### 설치됐는데 명령이 안 보일 때

프로젝트 설정이 true여도 `.claude/settings.local.json`의 false가 우선할 수 있습니다.
설치 목록에서 비활성 상태를 확인했고 이 프로젝트에서 사용하려면 다음을 실행합니다.

```bash
claude plugin enable memtomem@memtomem --scope local
claude plugin list --json
```

이 명령은 현재 프로젝트의 로컬 활성화 설정을 바꿉니다. 목록 조회가 실패하거나 관리 정책이
보고되면 원인을 확인하고, 성공했다고 추정하지 마세요.

### 실제 연결 확인하기

Claude Code에서 `/reload-plugins`를 실행합니다. 명령이 없거나 이전 도구 목록이 남아 있으면
Claude Code를 종료하고 **같은 프로젝트에서 새 세션**을 엽니다.
`/mcp`에서 플러그인 서버가 연결됐는지, 수동 서버와 도구가 두 묶음으로 노출되지 않는지 확인합니다.
플러그인이 켜져 있어도 `/mcp`에서 memtomem 서버만 꺼져 있을 수 있습니다.

```text
/memtomem:status
```

실제 MCP 도구 호출이 보이고 앞서 본 storage, database path, 사용자 계층 쓰기
경로(`User sources`)가 일치하면 연결 확인을 마칩니다.
설치 메시지·도구 이름만 보이는 상태나 내부 오류를 성공으로 처리하지 않습니다.
오류가 있으면 플러그인의 실제 실행 명령과 의존성을 확인하세요. 기본 서버 핀은
`memtomem[onnx]==0.8.0`입니다. 활성화 확인과 데이터 조회 성공은 서로 다른 단계입니다.

Codex CLI를 쓴다면 이 절은 건너뛰고 경로 B만 진행하세요.

## 4. 경로 B: Codex CLI 플러그인 설치

터미널에서 실행합니다.

```bash
codex plugin marketplace add memtomem/memtomem
codex plugin add memtomem@memtomem
```

새 Codex 스레드를 열기 전에 같은 터미널에서 공존 진단을 실행하세요
(Claude Code와 달리 Codex 진단은 수동 등록을 설치된 플러그인의 내장 서버와
비교하므로, 플러그인 설치가 끝난 뒤에야 중복 여부를 감지할 수 있습니다):

```bash
uvx --python 3.12 --from 'memtomem==0.8.0' mm doctor --mcp-client codex
```

플러그인은 `mm`을 `PATH`에 설치하지 않으므로 위의 고정 버전 명령을 사용하세요
(CLI를 별도로 설치했다면 `mm doctor --mcp-client codex`도 같은 진단입니다).
종료 코드 `0`은 중복 위험 없음, `1`은 `~/.codex/config.toml`에 다른 이름(별칭)으로
등록된 수동 서버가 플러그인 서버와 함께 뜰 수 있음을 뜻하고, `2`는 확인이
불완전함을 뜻합니다. 중복 위험이나 불완전한 검사가 보고되면 Codex를 시작하기
전에 [Keep manual MCP and plugin skills](mcp-clients.md#keep-manual-mcp-and-plugin-skills)를
따라 미리 보고 정리하세요. 이름이 정확히 `memtomem`인 수동 `[mcp_servers.memtomem]`
항목은 두 서버가 동시에 뜨지 않고 플러그인 내장 서버를 대신 가립니다.

이제 Codex를 실행하고 새 스레드를 열어 플러그인 스킬과 MCP 서버를 불러옵니다.

```bash
codex
```

새 스레드에서 다음과 같이 요청하세요.

```text
$memtomem:memtomem-status 스킬로 현재 기억 저장소 상태를 확인해줘.
```

결과를 믿기 전에 어느 서버가 호출에 응답했는지 함께 확인하세요.

- 도구 호출과 `/mcp`(또는 터미널의 `codex mcp list`)에서 Codex는 서버 이름별로
  도구를 구분합니다(`mcp__<server>__mem_status`). `memtomem`만 활성화돼 있고
  별칭으로 등록된 수동 서버가 응답하지 않았는지 확인하세요.
- 수동 `[mcp_servers.memtomem]` 항목은 같은 `memtomem` 이름으로 플러그인 서버를
  가리므로, `codex mcp list`(또는 `codex mcp get memtomem` / `/mcp`)에서 활성
  `memtomem` 서버의 실행 명령이 플러그인의 고정 명령(`uvx --python 3.12 --from memtomem[onnx]==0.8.0 memtomem-server`)인지
  확인하세요.

플러그인 서버가 응답했고 앞에서 본 것과 같은 storage, database path, 사용자 계층 쓰기 경로(`User sources`)가 표시되면 준비가 끝났습니다.

Claude Code를 쓴다면 이 절은 건너뛰세요.

## 5. 첫 기억을 저장하고 바로 검색

첫 실습은 프로젝트 전용 결정이 아니라 모든 프로젝트에서 쓸 개인 선호를
저장합니다. 따라서 프로젝트 기억 저장소를 따로 만들지 않아도 됩니다.

저장할 문장:

```text
모든 프로젝트에서 설명은 한국어로 받고, 코드 식별자는 원문 표기를 유지한다.
```

### Claude Code에서 저장·검색

```text
/memtomem:remember 모든 프로젝트에서 설명은 한국어로 받고, 코드 식별자는 원문 표기를 유지한다.
/memtomem:search 코드 식별자는 원문
```

### Codex CLI에서 저장·검색

```text
$memtomem:memtomem-remember 스킬로 다음 개인 선호를 저장해줘: 모든 프로젝트에서 설명은 한국어로 받고, 코드 식별자는 원문 표기를 유지한다.
$memtomem:memtomem-search 스킬로 "코드 식별자는 원문"을 찾고 출처도 보여줘.
```

검색 결과에 방금 저장한 문장과 source path가 함께 나오면 성공입니다.
기본 BM25 검색은 의미 번역보다 실제 단어 일치에 강하므로, 첫 검증에서는
저장 문장에 그대로 들어 있는 `코드 식별자는 원문`을 사용합니다.

`remember`는 사용자가 명시적으로 요청한 내용만 저장합니다.
대화 전체가 자동으로 저장되지는 않습니다.

## 6. 새 세션에서 다시 찾기

사용 중인 도구에서 새 세션이나 스레드를 열고 다시 검색하세요.

Claude Code:

```text
/memtomem:search 코드 식별자는 원문
```

Codex CLI:

```text
$memtomem:memtomem-search 스킬로 "코드 식별자는 원문"을 찾고 출처도 보여줘.
```

새 대화에서도 같은 문장과 source path가 나오면 첫 설정이 끝났습니다.

## 7. 첫 성공 뒤 실제 업무에 연결하기

### 기존 문서를 한 번 인덱싱

홈 디렉터리나 저장소 전체를 색인하기 전에 문서나 ADR이 있는 작은 폴더부터 선택하세요. 비밀값이 없는지 먼저 확인하세요.

Claude Code:

```text
/memtomem:setup /path/to/project/docs
```

Codex CLI:

```text
$memtomem:memtomem-setup 스킬로 /path/to/project/docs를 인덱싱하고 검색까지 확인해줘.
```

`setup`과 `index`는 **일회성 인덱싱**입니다. 디렉터리를 백그라운드 감시
대상으로 등록하거나 파일 변경을 계속 자동 반영하지 않습니다.

### 프로젝트 전용 기억 저장소 만들기

“이 프로젝트에서는 PR 전에 특정 테스트를 실행한다”처럼 한 프로젝트에만 필요한 내용을 저장하려면 Git 저장소 루트에서 다음 명령을 실행하세요.

```bash
uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' mm mem init --scope project_local
```

이 명령은 Git에서 추적하지 않는 프로젝트 전용 기억 저장소를 만들고 등록합니다.
새 저장 범위를 보려면 Claude Code에서 플러그인을 다시 불러오거나 Codex에서 새 스레드를 여세요.
Git 저장소가 아닌 폴더에서는 먼저 올바른 프로젝트
루트로 이동하세요.

이제 다음과 같은 프로젝트 결정을 저장할 수 있습니다.

```text
결정: PR 전에는 uv run pytest를 실행한다.
이유: 병합 전에 전체 회귀를 확인하기 위해서다.
출처: CONTRIBUTING.md의 검증 절차.
```

### Claude Code와 Codex에서 같은 기억 보기

같은 컴퓨터와 같은 사용자 계정에서 기본 사용자 기억을 사용하면 두 도구는
같은 memtomem 저장소를 볼 수 있습니다.

1. Claude Code의 `/memtomem:status`에서 database path를 확인합니다.
2. Codex의 `$memtomem:memtomem-status`에서도 database path를 확인합니다.
3. 두 경로가 같으면 한 도구에서 저장한 개인 선호를 다른 도구에서 검색합니다.

프로젝트 전용 기억은 database path뿐 아니라 같은 프로젝트 루트와 저장
범위를 사용해야 합니다. 이 동작은 클라우드 동기화가 아닙니다. 다른
컴퓨터에서는 [Multi-device sync](multi-device-sync.md)를 별도로 구성해야 합니다.

## 첫 주에 바로 써먹는 세 가지

| 상황 | 저장할 내용 | 기억 작성 요령 |
|---|---|---|
| 반복되는 개인 선호 | 설명 언어, 코드 표기, 답변 형식 | 여러 프로젝트에서 다시 쓸 것만 저장 |
| 확정된 프로젝트 결정 | 선택한 방식, 이유, 근거 문서 | 프로젝트 기억 초기화 후 출처까지 기록 |
| 반복 체크리스트 | 테스트, 리뷰, 배포 순서 | 실행 가능한 명령과 완료 기준을 함께 기록 |

- 처음에는 한 도구에서 저장·검색 왕복을 완성한 뒤 두 번째 도구를 연결합니다.
- 전체 대화보다 다시 쓸 결론, 이유, 출처만 짧게 저장합니다.
- 검색할 때는 “출처와 함께”라고 요청해 AI의 추측과 저장된 기억을 구분합니다.

## 무엇이 자동으로 되지 않는가

기본 플러그인은 다음 작업을 자동으로 하지 않습니다.

- 기존 프로젝트 전체 인덱싱
- 프로젝트 파일의 백그라운드 감시
- Claude Code나 Codex의 내장 memory 전체 가져오기
- 대화 전체 저장
- 별도 수동 MCP 서버 중복 등록

자동 반영이나 내장 memory 가져오기가 필요하면 첫 기억 왕복을 마친 뒤
[Claude Code 심화 가이드](integrations/claude-code.md) 또는
[Codex 심화 가이드](integrations/codex.md)를 따르세요.

## 일할 때 자주 쓰는 요청

| 상황 | Claude Code | Codex CLI | 실제 동작 |
|---|---|---|---|
| 검색 상태 진단 | `/memtomem:status` | `$memtomem:memtomem-status` | `mem_status` |
| 과거 결정 검색 | `/memtomem:search 인증 모듈 교체 결정` | `$memtomem:memtomem-search`로 인증 결정을 찾아줘. | `mem_search` |
| 최근 기억 확인 | `/memtomem:recall 지난 7일` | `$memtomem:memtomem-recall`로 지난 7일 기억을 보여줘. | `mem_recall` |
| 확정된 내용 저장 | `/memtomem:remember 재시도는 3회로 제한한다.` | `$memtomem:memtomem-remember`로 재시도 제한을 저장해줘. | `mem_add` |

## 안전하게 기억하기

**저장하기 좋은 내용**

- 기술 선택과 그 이유
- 재현된 장애 원인과 검증된 해결 절차
- 배포·테스트·리뷰처럼 반복되는 체크리스트
- 다음 작업자가 확인해야 하는 출처 있는 사실

**저장하지 말아야 할 내용**

- API key, token, 비밀번호, 개인정보
- AI가 추측했지만 검증하지 않은 결론
- 곧 버릴 브레인스토밍과 임시 로그
- 대화 전체를 그대로 복사한 내용

## 문제 해결

| 증상 | 먼저 할 일 |
|---|---|
| `uvx`를 찾지 못함 | uv 공식 설치 안내를 따른 뒤 새 터미널에서 `uvx --version`을 확인합니다. |
| 플러그인을 찾지 못함 | 마켓플레이스 목록을 확인하고 설치 명령을 다시 실행합니다. |
| 워크플로나 스킬이 보이지 않음 | Claude에서는 플러그인을 다시 불러오거나 새 세션을 여세요. Codex에서는 새 스레드를 시작하세요. |
| 저장소가 초기화되지 않았다고 나옴 | `config.d/` fragment나 `MEMTOMEM_*` 환경 변수가 저장소를 지정한다면 초기화하지 마세요. `mm status`는 `config.json`이 없으면 멈춥니다. [공통 준비](#2-공통-준비-사용자-기억-저장소를-한-번-초기화)의 `mm config show` 미리 보기를 실행하고 플러그인 status 확인으로 database path와 사용자 계층 쓰기 경로(`User sources`)를 확인합니다. 새 저장소라면 공통 준비의 `mm init ... --mcp skip`과 `mm status`를 다시 실행합니다. |
| 프로젝트 기억을 저장할 수 없음 | 실제 Git 루트에서 `mm mem init --scope project_local`을 실행하고 도구를 다시 엽니다. |
| 검색 결과가 없음 | `status`에서 청크 수를 확인하고 저장한 문장에 있는 단어로 다시 검색하세요. |
| Claude와 Codex의 결과가 다름 | database path를 비교하고, 프로젝트 기억이면 프로젝트 루트와 저장 범위도 확인합니다. |

상세한 진단은 [Operations & troubleshooting](reference/operations.md), 수동 MCP
등록은 [MCP Client Setup](mcp-clients.md)을 따르세요.

## 완료 체크

- [ ] `uvx`와 Claude Code 또는 Codex CLI 하나가 실행된다.
- [ ] Minimal 프리셋과 `--mcp skip`으로 사용자 기억 저장소를 초기화했거나, 기존 저장소의 database path와 사용자 계층 쓰기 경로를 확인했다.
- [ ] 플러그인 status에서 storage, database path, 사용자 계층 쓰기 경로(`User sources`)를 확인했다.
- [ ] 개인 선호 하나를 직접 저장했다.
- [ ] 같은 단어로 검색해 문장과 source path를 찾았다.
- [ ] 새 세션에서 같은 기억을 다시 찾았다.
- [ ] 프로젝트 전체와 대화 전체가 자동 저장되지 않음을 이해한다.
- [ ] 비밀값과 미검증 추측을 저장하지 않는다.

## 다음 단계

- 결정 이유와 ADR 출처 검색 실습: [재시도 정책 샘플](../../examples/onboarding/retry-policy/README.md)
- Python으로 기억 설계하기: [모델 없는 한국어 LangGraph 노트북 05–06](../../examples/notebooks/README.md#start-without-a-model-0506)
- CLI까지 포함한 설치: [Getting Started](getting-started.md)
- 도구별 수동 설정: [MCP Client Setup](mcp-clients.md)
- Claude Code 심화: [Claude Code integration](integrations/claude-code.md)
- Codex 심화: [Codex integration](integrations/codex.md)
- Kimi Code 연동: [Kimi Code integration](integrations/kimi-code.md)
- 세 도구 순차 공동 개발: [공통 Handoff 가이드](integrations/cross-runtime-handoff.md)
- 기존 노트 인덱싱·저장 범위: [Core memory tools](reference/core-memory-tools.md)
- 임베딩·한국어 의미 검색: [Embeddings](embeddings.md)
