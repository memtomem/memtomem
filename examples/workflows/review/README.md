# 에이전트의 제안을 검토한 뒤 기억하기

**에이전트가 기억할 내용을 제안하고, 사람이 승인한 제안을 다음 실행에서 검색하는 순서를 실행해 봅니다.**
대상은 cron·CI 같은 곳에서 에이전트를 운영하는 개발자입니다. 패키지별 검색 과제와 별개인
절차 예제이며, **권한 경계가 아닙니다.** 먼저 [한계](#한계)를 확인하세요.

## 첫 체험

[공통 설치](../README.md)를 마친 뒤 저장소 루트에서 실행합니다.

```bash
.venv-workflows/bin/python examples/workflows/review_queue.py
```

임시 저장소에서 실제 MCP 서버와 `mm review` CLI를 실행합니다. 모델·API 키는 쓰지 않습니다.

1. 에이전트 역할: MCP 도구 `mem_candidate_propose`로 두 건을 제안합니다. 두 건은 대기열에만 있고
   검색되지 않습니다.
2. 사람 역할: `mm review list`로 확인한 뒤 하나는 승인하고 하나는 거절합니다.
3. 다음 실행: 새로 띄운 서버에서 승인한 내용만 검색됩니다.

확인에 실패하면 0이 아닌 코드로 끝납니다. 두 역할은 모두 스크립트가 맡습니다.

## 내 프로젝트에서 쓰기

1. memtomem 서버의 환경 변수 `MEMTOMEM_EXTRA_TOOLS` 목록에 `mem_candidate_propose`를 추가합니다.
   이미 있는 값은 지우지 말고 쉼표로 이어 씁니다. 설정 위치는
   [MCP 클라이언트 안내](../../../docs/guides/mcp-clients.md)를 따릅니다.
2. 에이전트에게 기억할 내용을 `mem_candidate_propose`로만 남기도록 지시합니다. `source`에는 실행 이름을,
   `source_ref`에는 근거 위치를, `idempotency_key`에는 같은 제안을 다시 보낼 때 유지할 값을 넣습니다.
   제안은 30일 동안 결정하지 않으면 만료됩니다.
3. 사람이 근거를 확인하고 결정합니다. 서버와 CLI가 같은 저장소를 써야 서버가 받은 제안이 보입니다.
   서버에만 다른 DB 경로를 설정했다면 CLI에는 그 제안이 없고, 다른 저장소의 제안이 보일 수 있습니다.
   먼저 `mem_status`와 `mm status`의 DB 경로를 비교하세요. 두 프로세스의 HOME이 다르면 `~/…`로 줄인
   경로가 같아 보여도 다른 파일일 수 있습니다.

   ```bash
   mm review list
   mm review show CANDIDATE_ID
   mm review approve CANDIDATE_ID --reviewer alice --reason "로그로 확인"
   mm review reject CANDIDATE_ID --reviewer alice --reason "한 번만 관찰됨"
   ```

4. 다음 실행에서 검색합니다. 절차(`procedure`, `workflow`, `steps` 등)로 분류된 제안은 승인하면 검색용
   기억이 아니라 고정 컨텍스트에 기록됩니다. `mm review show`의 `destination`이 `pinned`인 경우입니다.

## 한계

- `MEMTOMEM_EXTRA_TOOLS`는 도구를 더할 뿐 빼지 않습니다. 에이전트에게는 `mem_add`와 `mem_do`가 그대로
  있습니다. 2026-12-02 실측에서 같은 세션이 `mem_do`로 자기 제안을 승인했습니다. 셸이 있으면
  `mm review approve`도 쓸 수 있습니다. `--reviewer`는 입력한 값을 기록할 뿐 신원을 확인하지 않습니다.
- 역할을 실제로 나누려면 호스트에서 `mem_do`를 포함한 쓰기 도구와 셸 접근을 제한해야 합니다.
  이 예제는 그 설정을 검증하지 않습니다.
- 모델이 무엇을 제안하는지, 사람의 판단이 맞는지는 평가하지 않습니다.
- BM25 저장소라 `mm review evidence`의 유사 기억 비교는 쓰지 않습니다.
- `.env` 설정은 읽지 않게 했지만 서버 프로세스의 네트워크를 차단하지는 않습니다.
- 임시 폴더를 지워도 사용자별 런타임 디렉터리(macOS·Linux: `/tmp/memtomem-<euid>/`)에 서버가 쓰는
  `instances.registry.lock`과 `lifecycle.lock`이 남습니다. 다른 memtomem 프로세스와 함께 쓰는 파일이라 지우지 않습니다.
- macOS에서 실행해 확인했고 CI는 Ubuntu에서 실행합니다. Windows는 확인하지 않았습니다.
