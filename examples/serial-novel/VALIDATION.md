# 로컬 검증 기록

검증일: 2026-10-04. 기준 커밋: `655c776f`와 이 예제 변경분. 환경: macOS(Apple Silicon, 메모리 64GB),
저장소 `.venv`의 Python 3.13.2. `novel.py`는 Python 3.11.12로 문법 컴파일을 확인했습니다. CI나 배포된
패키지 환경의 결과가 아닙니다.

## 자동 테스트

```bash
uv run pytest packages/memtomem/tests/test_serial_novel_kit.py
```

110개 통과(시스템 부하에 따라 약 100~180초, 대부분 실제 `mm` 하위 프로세스 시간). memtomem이 필요한 시험은 소켓 연결을 차단한 상태에서 실제 `mm` 하위 프로세스를 `minimal` 프로필(BM25,
내려받기 없음)로 실행하고, 작품 전용 저장소만 씁니다. Windows에서는 키트가 `fcntl`을 쓰므로 건너뜁니다.

| 확인 | 결과 |
|---|---|
| 검색 과제 10개([evaluation.json](evaluation.json)) | 기대 출처의 같은 청크에 모든 조각이 있음 |
| 검색한 화의 인용 | 기록 항목에서 질의마다 가장 많이 겹친 것을 먼저 인용(요약·끝은 문장 단위, 여러 줄 사실도 한 항목), 아는 인물과 사실·믿음·주장 표시 유지. 검색 결과에 할당한 글자 수를 화마다 똑같이 나누고 우선순위대로 채우고, 항목은 자르지 않고 통째로 넣거나 건너뜀 |
| 최근 5화가 같은 단어로 상위를 차지할 때 | 결과 순서를 고정한 시험과 실제 저장소 시험 모두 오래된 화를 찾음 |
| 폐기한 초안·고친 확정본 | 폐기 초안의 토큰은 0행, 고친 화의 옛 본문 0행 |
| 기록 검증 | 인물 id·떡밥 열고 닫기·길이·형식 위반을 각각 거부, 시도 수는 지시를 낼 때만 셈 |
| 중단 복구 | 확정 전후·게시 전후·재색인 도중 중단을 넣어도 다음 명령이 일관된 상태로 되돌림 |
| 격리 | 상속된 `MEMTOMEM_*`를 넘기지 않음, 키트가 쓰는 폴더(`canon`·`drafts`·`memory`·`.index`·`.kit`) 안의 심볼릭 링크를 쓰기 전에 거부 |
| 여러 작품 | 색인·잠금 분리, 한 작품 보류가 다른 작품을 막지 않음, 상태 보고는 작품별로 묶음 |
| 팩 상한 | 최종 출력 길이로 판정, 기록 500개 압력 시험에서 상한 안 |

변이 검사에서는 핵심 동작 38곳을 하나씩 바꿔 각 변경을 테스트가 모두 잡아내는지 확인했습니다. 한 차례 검사에서 38건을 모두 찾아냈습니다. README의 명령
인자, cron 플래그, 링크, `manifest.json` 생성 코드, 공개 파일에 넣은 오류 9건도 문서 검사에서 모두 찾아냈습니다.

## Hermes 연결 (모델 없음)

Hermes Agent 0.21.3(tag `v2026.9.14`, 커밋 `345cd2b0`)과 0.21.5(tag `v2026.9.24`, 커밋 `f97608f1`)를 각각
임시 가상환경에 설치하고, HOME·HERMES_HOME·XDG 폴더를 모두 임시 폴더로 돌린 상태에서 요청을 기록하고
`[SILENT]` 로만 답하는 OpenAI 호환 스텁 서버로 확인했습니다. 두 버전 결과가 같았습니다.

| 확인 | 결과 |
|---|---|
| 초안을 쓸 차례에 `hermes cron run` | 요청 1건. 시스템 프롬프트에 작품 `AGENTS.md` 규칙, 사용자 메시지에 `## Script Output` 블록·`MODE: DRAFT`·팩 섹션·cron 지시문, 펜스 한 쌍. 도구에 `terminal`·`write_file` 포함 |
| 검토 대기 초안이 있을 때 | 요청 0건(wake gate) |
| `--no-agent` 상태 확인 작업 | 출력이 그대로 저장됨 |
| 예약 시각이 된 작업과 `hermes cron tick`(0.21.5) | 스케줄러가 작업을 실행해 요청 1건 발생 |

`hermes cron run`은 다음 tick을 기다리지 않고 바로 실행했습니다.

두 버전의 원본에서 확인한 것:

- 도구를 쓰는 에이전트의 최소 컨텍스트는 `agent/model_metadata.py`의 `MINIMUM_CONTEXT_LENGTH = 64_000`
  입니다. Ollama의 실행 컨텍스트가 이보다 작으면 모델을 호출하기 전에 작업을 중단합니다
  (`agent/turn_preflight_gate.py`).
- `HERMES_CRON_TIMEOUT`(기본 600초)은 전체 시간이 아니라 활동이 없는 시간의 한도입니다
  (`cron/scheduler.py`). 모델 응답이 스트리밍되는 동안에는 30초마다 활동으로 기록됩니다
  (`agent/chat_completion_stream_monitor.py`).

## 실제 LLM 1회 순환

Hermes 0.21.5를 위와 같이 격리하고, Ollama 0.35.1을 컨텍스트 65,536 토큰으로 실행해 `qwen3.5:27b`를
연결했습니다. `HERMES_CRON_TIMEOUT`은 기본 600초가 아니라 2,400초로 두었습니다. 색인은 `korean` 프로필이며, 처음 색인할 때 모델 내려받기를 포함해 35.5초가 걸렸고 임베딩
모델 캐시는 465MB 였습니다.

| 단계 | 결과 |
|---|---|
| 9화 초안(DRAFT) | 약 17분, 모델 호출 20회, 프롬프트 약 16,600토큰. 게시 단계의 분량 검증에 두 번 걸리고(2,164자, 2,639자) 늘려서 게시: 장면 2개, 본문 3,089자. 모델은 자기 글자 수를 5,154자·6,273자로 잘못 셌고, 하한을 지킨 것은 스크립트의 검증이었음 |
| 연속성 | 외투 안주머니의 숫자 7 열쇠, 일곱 번째 계단의 열쇠 구멍, 도윤의 왼쪽 손목, 받침을 길게 끄는 필체를 맞게 이어 씀 |
| 드러난 문제 | 중국어 조각(`密室`, `走了出来`), 본문 속 회차 번호("3 화에서"), 목표 4,000~5,000자보다 짧음 |
| 9화 기록(EXTRACT) 첫 시도 | 실패. 모델이 스키마에 없는 키를 포함한 JSON을 응답에만 남기고 `record`를 실행하지 않음. 키트는 기록을 그대로 두고 시도 횟수만 1회 늘림 |
| 9화 기록 재시도 | 키트가 모든 키를 미리 채운 JSON 뼈대를 쓰게 바꾼 뒤 약 4분 만에 검증 통과. 요약에 중국어 조각이 남음 |
| 10화 팩(모델 없이 확인) | 9화 기록이 최근 화 요약·떡밥 장부·인물 카드에 반영되고, memtomem이 최근 5화에 포함되지 않은 1·2·4화를 검색 |

실험 뒤 실제 `~/.hermes`는 생기지 않았고, 사용자 memtomem DB에는 실험 경로와 샘플 토큰이 0행이었습니다.

## 아직 확인하지 않은 항목

- 텔레그램 전달.
- NVIDIA NemoClaw 샌드박스·DGX Spark: Python 3.12 이상과 aarch64 wheel 설치, 네트워크 정책, 샌드박스를
  다시 만들 때의 폴더 보존, `share mount` 백업.
- 실제 모델로 수십 화 이상 이어 쓰기, 한 모델 서버에 여러 작품의 예약 작업이 겹칠 때 걸리는 시간.
- Windows.

## 합성 고유명사

공개 전 웹 검색(2026-10-04): "하솔항"은 실제 항구 이름으로 쓰이지 않고(검색 결과는 성경 지명·게임 캐릭터),
"물안개 등대"와 같은 제목의 작품은 찾지 못했습니다. 인물 이름은 흔한 한국 이름입니다.

## 샘플을 바꿀 때

샘플 원고를 고치면 해당 기록의 `source_sha256`을 새 해시로 바꾸고, 저장소 루트에서 아래 명령으로
`manifest.json`을 다시 만든 뒤 테스트를 실행합니다.

```python
import hashlib, json
from pathlib import Path

kit = Path("examples/serial-novel")
sample = kit / "sample"
paths = [sample / name for name in (".gitignore", "bible.md", "cast.toml", "next.md", "novel.toml")]
paths += sorted((sample / "canon").glob("ep-*.md"))
paths += sorted((sample / "memory" / "records").glob("ep-*.json"))
files = {p.relative_to(sample).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
text = json.dumps({"files": files}, indent=2) + "\n"
(kit / "manifest.json").write_text(text, encoding="utf-8", newline="\n")
```
