# 장기 연재 소설 기억 키트

에이전트가 정해진 시각마다 다음 화 초안을 쓰는 연재(예: Hermes Agent 의 cron)에서, 연재가 길어져도
설정·인물 상태·떡밥·지난 장면을 잃지 않게 하는 예제입니다. 사람이 확정한 원고만 기억의 근거로 삼고,
번호 매기기·파일 이동·검증·문맥 조립은 스크립트가 맡습니다. 예제의 인물·장소·사건은 모두 합성 자료입니다.

| 파일 | 내용 |
|---|---|
| [novel.py](novel.py) | 표준 라이브러리만 쓰는 단일 파일 도구. Python 3.11 이상, macOS·Linux |
| [sample/](sample/) | 합성 소설 "물안개 등대" 8화와 화별 기록 |
| [evaluation.json](evaluation.json) | 샘플 회수 과제 10개 |
| [manifest.json](manifest.json) | 샘플 파일 해시 |
| [VALIDATION.md](VALIDATION.md) | 검증 기록과 실제 LLM 실행 결과 |

아래 명령은 이 폴더에서 실행합니다. `novel.py` 는 한 파일이라 원하는 곳에 복사해 써도 됩니다.

## 동작 원리

- **작품 폴더의 파일이 기준입니다.** 확정 원고는 `canon/`(읽기 전용)에, LLM 이 확정 원고를 읽고 쓴
  화별 기록은 `memory/records/` 에 JSON 하나씩 둡니다. 인물 카드·떡밥 장부·화별 요약 문서는 기록에서
  다시 만드는 캐시입니다. 기록과 원고가 어긋나면 원고가 이깁니다.
- **초안 단계에서는 기억을 바꾸지 않습니다.** 사람이 확정한 화만 기록되므로, 반려하거나 고친 초안이
  기억에 섞이지 않습니다.
- **memtomem 은 작품마다 전용 저장소(`.index/`)로 씁니다.** 확정 원고와 렌더된 기록을 색인해 최근 화
  밖의 세부(약속·물건·호칭 등)를 찾아 줍니다. 사용 중인 다른 memtomem 저장소에는 아무것도 넣지 않습니다.
  memtomem 이 없거나 실패하면 파일만으로 관련 기록의 순위를 매깁니다.
- **실행 한 번에 할 일 하나.** cron 사전 스크립트 `novel.py next` 가 `ERROR` → `EXTRACT`(확정된 화의
  기록 작성) → `DRAFT`(다음 화 초안) 순으로 하나를 골라 지시문과 문맥 팩을 출력합니다. 할 일이 없으면
  마지막 줄에 `{"wakeAgent": false}` 를 내보내 Hermes 가 LLM 을 부르지 않게 합니다.

## 모델 없이 먼저 보기

샘플을 다른 폴더로 복사해서 씁니다(샘플 원본은 고치지 않습니다).

```bash
cp -R sample ~/novel-sample
python3 novel.py --novel ~/novel-sample status
python3 novel.py --novel ~/novel-sample next
```

`status` 는 아무것도 쓰지 않습니다. 샘플 원고는 저장소 안에서 읽기 전용이 아니고 캐시도 들어 있지
않아서, 복사 직후의 `status` 는 이 둘에 대한 주의를 보이고 첫 `next` 가 바로잡습니다. `next` 는 9화 초안용
작업 폴더를 만들고, 에이전트에게 줄 지시문과 문맥 팩(설정집, 다음 화 방향, 지난 줄거리, 최근 화 요약,
직전 화 꼬리, 열린 떡밥, 인물 카드, 관련 과거 기록)을 출력합니다. 에이전트 없이 돌렸으므로 그 뒤
`status` 에는 게시되지 않은 작업 폴더가 보이며, 24시간이 지나면 다음 `next` 나 `repair` 가 휴지통으로
옮깁니다.
memtomem 이 설치돼 `mm` 명령이 있다면 전용 색인을 만들어 회수 경로를 바꿔 볼 수 있습니다.

```bash
python3 novel.py --novel ~/novel-sample setup-index --profile minimal
python3 novel.py --novel ~/novel-sample search "은색 열쇠"
```

`minimal` 은 BM25 키워드 검색으로 아무것도 내려받지 않습니다. `korean` 은 multilingual-e5-small 임베딩과
kiwipiepy 토크나이저를 쓰며 `memtomem[onnx,korean]` 이 필요하고, 첫 색인 때 모델을 내려받습니다.

## 작품 폴더

```text
harbor/
  novel.toml   cast.toml   bible.md   next.md   AGENTS.md
  canon/ep-0012.md                       확정 원고(읽기 전용)
  drafts/ep-0013.md  ep-0013.notes.md    검토를 기다리는 초안과 자체 점검 메모
  drafts/.work/  drafts/.trash/          작성 중인 작업 폴더, 휴지통(지우지 않고 옮김)
  memory/records/ep-0012.json            화별 기록 — LLM 이 쓰는 유일한 기억
  memory/episodes/  memory/characters/  memory/threads.md   기록에서 다시 만드는 캐시
  .index/                                작품 전용 memtomem 저장소(지우면 다시 색인)
  .kit/novel.py                          키트 사본
```

| 파일 | 누가 | 내용 |
|---|---|---|
| `bible.md` | 사람 | 문체·시점·세계관 규칙·금지 사항·큰 줄기·인물 설명 |
| `cast.toml` | 사람 | 인물 id·이름·별칭. 원고에 쓰는 이름 그대로 |
| `next.md` | 사람(선택) | 다음 화 방향 한두 줄 |
| `novel.toml` | 사람 | slug·제목·번호 폭·분량·팩 상한 등 |
| `AGENTS.md` | 키트 | 에이전트 규칙. cron 의 `--workdir` 가 시스템 프롬프트에 넣습니다 |

원고 형식: 첫 줄 `# 12화 · 제목`, 장면마다 `## 장면 N · 장소/시점`, 한 줄에 한 문단, 문단 사이 빈 줄.
front matter 와 `***` 구분선은 쓰지 않습니다.

## 설치

### 1. 작품 폴더

```bash
python3 novel.py init ~/novels/harbor --slug harbor --title "두 번째 항구"
```

`bible.md` 와 `cast.toml` 을 채웁니다. 이미 쓴 원고가 있으면 `canon/` 에 `ep-001.md` 처럼 넣습니다. 번호
자릿수는 상관없고(새 파일은 `novel.toml` 의 폭으로 씁니다) 1화부터 빠짐없이 이어져야 합니다. 원고가 많으면
첫 실행들이 1화부터 차례로 기록을 만듭니다.

### 2. memtomem (선택)

```bash
uv tool install 'memtomem[onnx,korean]'
python3 novel.py --novel ~/novels/harbor setup-index --profile korean
```

memtomem 은 Python 3.12 이상이 필요합니다. 설치하지 않아도 키트는 파일만으로 동작합니다. 임베딩 모델
캐시는 기본 `~/.cache/novel-kit/fastembed` 를 작품끼리 함께 쓰며, `novel.toml` 의 `[index]` 표에서
`model_cache` 로 바꿀 수 있습니다.

### 3. Hermes

```bash
python3 novel.py --novel ~/novels/harbor install-hermes
```

`$HERMES_HOME`(기본 `~/.hermes`)에 키트 사본 `scripts/novel-kit/novel.py`, 작품별
`scripts/novel-next-harbor.sh`, 공용 `scripts/novel-status.sh`, 대화 스킬 `skills/novel-desk/` 를 설치하고
작품을 `scripts/novel-registry.json` 에 등록합니다. 설치할 파일이
이미 있고 내용이 다르면 설치할 파일은 하나도 바꾸지 않고 멈춥니다(`--force` 로 교체). 끝에 출력되는 cron 명령으로
job 을 만듭니다.

```bash
hermes cron create "20 3,4 * * *" "Script Output 의 MODE 지시만 수행하라. MODE 가 없거나 ERROR 이면 아무 파일도 만들거나 고치지 말고 그 내용을 그대로 보고하라." --name 연재-harbor --workdir ~/novels/harbor --script novel-next-harbor.sh --deliver telegram:<내-사용자-ID>
```

```bash
hermes cron create "0 8 * * *" --no-agent --script novel-status.sh --name 연재-상태 --deliver telegram:<내-사용자-ID>
```

첫 job 은 하루 두 번 돌아 기록과 초안을 차례로 처리합니다. 둘째 job 은 확인이 필요한 일이 있을 때만 알립니다.

| 03:20 결과 | 04:20 |
|---|---|
| 밀린 기록을 모두 저장함 | 초안 작성 |
| 기록 실패(시도 3회 미만) | 기록 다시 시도 |
| 기록이 3회 실패해 보류됨 | 할 일 없음(LLM 호출 없음), 08:00 보고 |
| 초안을 게시함 | 할 일 없음(검토 대기) |
| 아직 실행 중 | Hermes 가 건너뜀 |

### 4. 아침 검토

Hermes 대화에서 "harbor 13화 확정", "13화 폐기", "연재 상태", "기록 지금" 처럼 말하면 `novel-desk` 스킬이
아래 명령을 대신 실행합니다(스킬을 직접 부르려면 `/novel-desk`). 터미널에서는 이렇게 합니다.

```bash
python3 novel.py --novel harbor approve 13
python3 novel.py --novel harbor discard 13
python3 novel.py --novel harbor status
```

`--novel` 에는 폴더 경로나 등록된 slug 를 씁니다. 확정하면 초안이 `canon/` 으로 옮겨지고, 다음 실행(또는
"기록 지금")이 그 화의 기록을 만듭니다. 초안을 고칠 때는 Hermes 에게 고칠 점을 말하거나 직접 고친 뒤
확정합니다.

## 여러 작품

작품마다 폴더 하나와 cron job 하나를 둡니다. 원고·기록·색인과 키트의 잠금이 폴더 안에 있어
작품끼리 섞이지 않습니다(memtomem 이 색인하면서 잡는 조정용 잠금은 사용자별 런타임 디렉터리에
있지만 파일 경로마다 따로라 작품끼리 겹치지 않습니다). 연재 주기(매일, 월·수·금 등)는 작업별로 정합니다.
Hermes는 같은 작업의 중복 실행만 막습니다. 서로 다른 작업은 동시에 실행할 수 있으므로
모델 서버 하나를 공유한다면 실행 시간을 엇갈리게 정하세요(예: 첫 작품 03:20·04:20, 둘째 작품
05:20·06:20). 08:00 상태 보고와 `novel-desk` 스킬은 등록된 작품을 모두
다루며, 보고는 작품 제목별로 묶습니다.

## 확정본 고치기와 복구

- 확정 원고는 읽기 전용입니다. 고치려면 `chmod u+w canon/ep-0012.md` 후 수정합니다. 다음 실행이 12화
  기록을 다시 만들고, 그 뒤 화의 기록은 여전히 맞으면 다시 만들지 않고 그대로 씁니다.
- 기록이 3번 실패하면 보류되고 08:00 보고에 "사람 확인 필요"가 뜹니다. 원인을 고친 뒤
  `python3 novel.py --novel harbor reset-failures 12` 로 다시 시도하게 합니다.
- 캐시나 색인이 어긋나면 다음 실행이 고칩니다. 직접 하려면 `python3 novel.py --novel harbor repair`,
  색인을 처음부터 다시 만들려면 `repair --fresh` 입니다.
- 폐기한 초안과 메모, 게시를 마친 작업 폴더와 오래된 작업 폴더는 지우지 않고 `drafts/.trash/` 로
  옮깁니다. 기록은 다시 만들면 새 기록으로 바뀌고, 캐시와 색인은 기록과 원고에서 다시 만들 수 있어
  지우고 새로 씁니다.

## 샌드박스(NVIDIA NemoClaw 등)에서 확인할 것

- Hermes 는 도구를 쓰는 에이전트에 64,000 토큰 이상의 컨텍스트를 요구하고, Ollama 에서 그보다 작으면
  모델을 부르기 전에 실패로 끝냅니다. 모델 서버의 컨텍스트 설정(Ollama 라면 `OLLAMA_CONTEXT_LENGTH`)을
  확인합니다.
- 키트는 MCP 를 쓰지 않고 샌드박스 안의 `mm` 명령을 부릅니다. NemoClaw 는 MCP 서버로 관리형 HTTPS
  엔드포인트만 받습니다.
- memtomem 설치에는 Python 3.12 이상, PyPI·Hugging Face 로 나가는 네트워크 정책, 그 아키텍처용 wheel
  (kiwipiepy, onnxruntime)이 필요합니다. 정책은 `nemohermes <sandbox> policy list` 로 확인합니다.
- cron 이 부르는 스크립트의 PATH 에서 `mm` 을 찾지 못하면 색인을 갱신하지 못해 회수가 파일 순위로
  바뀌고, 확정 뒤의 08:00 보고에 "memtomem 명령을 찾을 수 없음"이 함께 뜹니다. 이때는 `novel.toml` 의
  `[index]` 표에 `mm_command = ["<mm 의 절대 경로>"]` 를 넣습니다.
- `/sandbox/.hermes/config.yaml` 은 NemoClaw 가 관리하므로 고치지 않습니다. 키트는 `scripts/` 와
  `skills/` 에만 씁니다.
- 샌드박스를 다시 만들 때 임의 폴더가 보존된다고 문서에 보장돼 있지 않습니다. 작품 폴더는 호스트에서
  백업합니다: `nemohermes <sandbox> share mount /sandbox/novels <호스트 폴더>`.
- cron 시간대, `HERMES_CRON_TIMEOUT`(기본 600초 동안 활동이 없으면 중단), 초안 한 편의 실제 생성 시간을
  먼저 확인하고, 실제 작품 전에 복사본으로 한 번 돌려 봅니다.

## 모델 고르기

- 컨텍스트 64,000 토큰 이상.
- 한국어 산문 품질. 다른 언어가 섞이지 않는지 봅니다.
- 기록 작성(EXTRACT)은 정해진 JSON 을 채우는 일이라 지시를 정확히 따르는 능력이 필요합니다.
- 초안 한 편(4,000~5,000자)을 쓰는 시간. `HERMES_CRON_TIMEOUT` 은 전체 시간이 아니라 활동이 없는
  시간의 한도입니다. 검증은 이 값을 2,400초로 늘려 돌렸으므로, 기본값 600초에서 첫 초안이 끝나는지
  먼저 확인합니다.

[VALIDATION.md](VALIDATION.md) 에 로컬 27B 모델로 실제로 돌린 결과(걸린 시간, 드러난 문제)를 적었습니다.

## 키트 없이 바로 줄일 수 있는 위험

키트를 쓰기 전이라도 cron 프롬프트만 바꾸면 가장 큰 두 문제(반려된 초안이 줄거리 요약에 섞이는 것,
확정하지 않은 초안을 이어 쓰는 것)를 막을 수 있습니다. 기존 job 은 `hermes cron list` 로 찾아
`hermes cron remove` 로 지우고, 요약은 화마다 새 파일(`summaries/ep-NNN.md`)로 둡니다.

```bash
hermes cron create "20 3 * * *" "/sandbox/novel/bible.md 를 읽고 /sandbox/novel/summaries/ 의 파일을 이름순으로 마지막 30개까지 읽어라. /sandbox/novel/episodes/ 에 이름에 -draft 가 들어간 파일이 하나라도 있으면 아무 파일도 쓰지 말고 '초안 검토 대기: <파일명>' 한 줄만 답하라. 없으면 -draft 가 없는 확정본 중 번호가 가장 큰 화의 마지막 장면을 이어받아 다음 화 초안을 한국어로 써라. 장면마다 '## 장면 N' 제목을 붙이고 설정집의 문체와 금지 사항을 지킨다. 확정본 최대 번호에 1을 더한 /sandbox/novel/episodes/ep-NNN-draft.md 하나만 저장하고 다른 파일은 만들거나 고치지 마라. 응답에는 화 번호, 가제, 3줄 줄거리만 써라." --name 연재-초안 --workdir /sandbox/novel --deliver telegram:<내-사용자-ID>
```

확정은 초안을 고친 뒤 `-draft` 를 뺀 이름으로 옮기고, Hermes 에게 "확정한 ep-NNN.md 를 읽고 3줄 줄거리를
summaries/ep-NNN.md 새 파일로 써라" 라고 지시합니다. 남는 한계(오래된 화 망각, 인물 상태·떡밥 추적 없음,
세부 회수 없음)는 이 키트가 다룹니다.

## 알려진 한계

- macOS·Linux 전용입니다(파일 잠금에 `fcntl` 사용).
- 검증기는 기록의 형식과 정합성(인물 id, 떡밥 열고 닫기, 길이)만 봅니다. 사실 오류나 다른 언어 섞임은
  아침 검토에서 사람이 봐야 합니다.
- 연재가 아주 길어지면 이전 화 한 줄 요약이 팩 예산을 넘어 오래된 것부터 빠집니다. 팩 정보에 "아크 요약
  필요"가 표시됩니다.
- 관련 과거 기록은 회수한 화마다 예산을 똑같이 나누고(기본 1,200자를 세 화가 약 400자씩), 항목을 자르지
  않습니다. 몫보다 긴 항목(예: 아주 긴 한 문장 요약)은 그 화에서 보이지 않고, 예산이 작으면 보여 주는 화
  수를 줄입니다. 늘리려면 `novel.toml` 에 `[pack.budget]` 표를 두고 `recall` 값을 키웁니다.
- 텔레그램 전달은 이 저장소에서 검증하지 않았습니다.

## 검증

```bash
uv run pytest packages/memtomem/tests/test_serial_novel_kit.py
```

저장소 루트에서 실행합니다. 확인한 범위와 아직 확인하지 않은 항목은 [VALIDATION.md](VALIDATION.md) 에
있습니다.
