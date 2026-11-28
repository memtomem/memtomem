# 장애 해결 기록

**에이전트 실행이 실패했을 때 무엇이 실패했고 무엇으로 고쳤는지를 다음 실행 전에 다시 찾습니다.**
대상은 에이전트를 운영하는 개발자입니다. 실패한 실행의 증거는
[tracegraph](https://github.com/memtomem/tracegraph)가 내보낸 memo로 남기고,
실패한 도구 이름과 수정 내용은 사람이 쓴 해결 기록에 남깁니다.

## 첫 체험

[공통 설치](../README.md)를 마친 뒤 저장소 루트에서 실행합니다. 이 체험에는 tracegraph가 필요 없습니다.

```bash
.venv-workflows/bin/python examples/workflows/demo.py --workflow incidents
```

해결 기록 폴더 `incidents/resolutions/` 범위에서 검색합니다. 실패한 도구 이름 `jobs::claim_lease`와
패턴 id `tool-retry-failure`로 같은 기록을 찾고, 기록의 `수정` 항목을 확인합니다.
기록이 가리키는 memo `incident_b751d757c7fd`는 `incidents/memos/`에 같은 이름의 파일로 있습니다.

memo에는 도구 이름과 오류 메시지가 없습니다. tracegraph는 단계 이름을 `step_3_tool` 같은 별칭으로,
run id를 해시로 바꿔 내보냅니다. 도구 이름은 해결 기록에만 있으므로 도구 이름으로 찾는 대상은
해결 기록입니다. memo가 검색에 나오지 않는다는 뜻은 아닙니다. 도구 이름이 memo에 있는 패턴 id
(`timeout` 등)와 같은 단어를 쓰면 그 memo도 나올 수 있습니다.

샘플 memo는 합성 실행 기록을 agent-tracegraph 0.10.0으로 내보낸 결과입니다(2026-11-28).
다른 버전은 다른 내용을 내보낼 수 있습니다. memtomem CI는 tracegraph를 설치하지 않습니다.

## 내 프로젝트에서 쓰기

1. 실패한 실행을 tracegraph artifact로 만듭니다. 방법은
   [tracegraph 안내](https://github.com/memtomem/tracegraph#usage)를 따릅니다.
2. 색인하지 않고 공유하지 않는 작업 폴더에 memo를 **새 파일로** 내보냅니다.

   ```bash
   uvx --from agent-tracegraph==0.10.0 tracegraph export-incident-memo run.json -o scratch/new-memo.md
   ```

   내보내기는 같은 경로의 기존 파일을 덮어씁니다. 기존 memo의 경로를 `-o`에 직접 쓰지 마세요.
3. 새 파일 머리말의 `name:` 값(`incident_…`)을 확인합니다. `memos/<name>.md`가 없으면 그 이름으로
   옮깁니다. 이미 있으면 기존 파일을 둡니다. 이름은 artifact digest의 앞 12자리일 뿐이라, 이름이
   같다고 같은 artifact라는 보장은 없습니다. 두 파일의 `artifact_digest` 전체가 같으면 같은 artifact를
   전에 내보낸 것입니다. digest나 내용이 다르면 어느 쪽도 바꾸지 말고 먼저 확인합니다. 실행 기록과
   artifact는 작업 폴더에 둡니다.
4. [해결 기록 양식](template.md)을 채워 `resolutions/`에 저장합니다.
5. `memos/`와 `resolutions/`가 있는 폴더를 색인합니다. 실행 기록 전체를 자동 저장하지 않습니다.
6. 다음 실행 전이나 비슷한 실패를 봤을 때 도구·단계 이름, 패턴 id, memo 이름으로 해결 기록을 찾습니다.
7. 같은 실패가 다시 나오면 새 memo 이름을 기존 기록의 발생 기록에 추가하고 다시 색인합니다.

```text
memtomem에서 [도구 이름 또는 패턴 id]의 장애 해결 기록을 검색하고 원문 경로를 보여주세요.
기록의 도구·증상이 지금 실패와 같은지, 상태와 수정 확인 여부가 무엇인지 먼저 정리하세요.
기록이 가리키는 memo 파일을 열어 패턴과 실패 단계를 대조하세요.
검색에 나왔다는 이유만으로 같은 장애라고 단정하지 말고, 미해결·미확인 수정은 그대로 표시하세요.
```

## 찾은 수정을 쓰기 전에

검색 결과는 같은 장애라는 증명이 아닙니다. 같은 패턴 id가 서로 다른 장애에 붙을 수 있습니다.
기록의 도구와 증상이 지금 실패와 같은지, 상태가 해결인지, 수정을 어떻게 확인했는지 읽은 뒤에
적용합니다. 미해결 기록의 수정은 가설입니다.

## 성공 확인

[evaluation.json](../evaluation.json)의 `incidents` 과제 10개는 모두 해결 기록 폴더를 검색해
`수정` 항목이 있는 청크를 기대합니다. 자동 검증은 기록을 찾는지만 확인합니다. 기록이 올바른 memo를
가리키는지, 수정이 실제로 맞는지는 사람이 확인합니다. memo를 직접 검색하는 경로와 실제 AI 세션의
해석은 이 검증에 없습니다.
