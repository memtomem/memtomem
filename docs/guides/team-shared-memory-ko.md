# git으로 프로젝트 기억 공유하기

[English](team-shared-memory.md)

`project_shared` 기억은 저장소 안의 Markdown 파일입니다. 그래서 팀은 코드처럼 커밋하고 푸시하고
받아서 공유합니다. 이 문서대로 저장소를 준비하면 두 사람이 서로 다른 브랜치에서 기억을 저장하거나
고치거나 지워도 충돌 없이 합쳐집니다.

## 저장소 준비하기 (한 번)

저장소 최상위 디렉터리에서 실행합니다.

```bash
mm mem init --scope project_shared --entry-files --confirm-project-shared
git add .memtomem/shared-memory.json .gitignore .gitattributes
git commit -m "Keep one file per shared memory"
```

이 명령은 내 컴퓨터에 공유 기억 디렉터리를 등록하고 다음 내용을 씁니다.

| 파일 | 추가하는 내용 |
|---|---|
| `.memtomem/shared-memory.json` | `{"layout": "entry-files", "version": 1}`. 이 기능을 지원하는 memtomem은 이 저장소에서 공유 기억마다 파일을 하나씩 만듭니다. |
| `.gitignore` | `.memtomem/memories/**/.*.lock`. 저장할 때마다 기억 파일 옆에 남는 잠금 파일을 제외합니다. |
| `.gitattributes` | `.memtomem/memories/** merge=union`. 스쿼시로 합친 뒤에 바꾼 내용이 유지되게 하고, 이전 버전이 계속 이어 쓰는 날짜 파일에도 적용합니다. |

다시 실행해도 됩니다. 파일에 있던 내용은 그대로 두고 빠진 것만 추가합니다. 저장소의 다른 규칙이 이
규칙을 덮어쓰면 어떤 확인이 실패했는지 알려 주고 설정을 켜지 않습니다. 먼저 상태를 보려면
`--dry-run`을, JSON 객체로 받으려면 `--dry-run --json`을 붙입니다.

## 복제한 저장소에서 참여하기 (컴퓨터마다 한 번)

```bash
mm mem init --scope project_shared --confirm-project-shared
```

커밋된 파일만으로는 아무것도 등록되지 않습니다. 어떤 파일을 색인할지는 각자 정합니다. 복제한
저장소에 공유 기억이 이미 있으면 검색할 수 있게 만드는 `mm index` 명령이 출력됩니다. 그 명령을
실행하세요.

## 평소 사용하기

저장 방법은 같습니다.

```bash
mm add "배포는 화요일에 합니다" --scope project_shared --confirm-project-shared
git add .memtomem/memories && git commit -m "Record the deploy day"
```

에이전트는 `mem_add(scope="project_shared", confirm_project_shared=True)`로 저장합니다. 저장할
때마다 `.memtomem/memories/2026-12-27/2026-12-27-3f9a1c0b7d42.md` 같은 새 파일이 생기고, 여러 개를
한꺼번에 저장하면 기억마다 파일이 하나씩 생깁니다. `--file`, `file=`, `file`은 쓰지 마세요. 이 저장소에서는
파일 이름을 지정한 저장을 거부합니다.

`git pull` 뒤에는 새로 받은 기억을 색인합니다. 이 디렉터리를 지켜보는 memtomem 서버가 실행 중이면
서버가 알아서 합니다. 아니면 직접 실행합니다.

```bash
mm index .memtomem/memories
```

**설정 자체를 pull로 받았다면** 서버가 지켜보고 있더라도 이 명령을 한 번 실행하세요. 바뀐 기억 파일이 없어 서버가
알아차리지 못하고, pull 전에 바뀐 기억이 계속 검색될 수 있습니다. `mm mem init --scope project_shared`도 이
명령을 알려 줍니다.

### 누가 썼는지 보기

기억마다 `author:<이름>` 태그가 붙습니다. `mm recall --tag-filter "author:김지은"`으로 한 사람의
기억만 볼 수 있습니다. 이름은 [`memory.author`](configuration.md#memory)에 정한 값이고, 정하지 않았으면
그 저장소의 `git config user.name`입니다. 이메일 주소는 쓰지 않으며, 이메일이 들어 있는 이름은 건너뜁니다. 둘 다 없으면 태그 없이 저장하고
결과에 알려 줍니다. 이 태그는 쓴 사람의 컴퓨터에 설정된 이름을 적은 것이며 본인임을 증명하지는
않습니다.

### 고치기와 지우기

기억을 고치면 고친 전체 내용을 새 파일에 쓰고, 이전 파일의 내용은 `<!-- memtomem: replaced -->` 한 줄로
바꿉니다. 지울 때도 같은 한 줄로 바꿉니다. 긴 기억의 일부만 지우면 나머지는 새 파일로 옮깁니다. 이 한 줄짜리
파일은 저장소에 남습니다. 그래야 두 브랜치에서 같은 기억을 바꿔도 합쳐집니다. memtomem은 이 파일을 색인하지
않으니 그대로 두세요.

| 두 브랜치에서 한 일 | 합친 뒤 |
|---|---|
| 둘 다 기억을 추가 | 둘 다 있습니다 |
| 둘 다 같은 기억을 수정 | 수정한 두 내용이 모두 있습니다. 두 파일의 머리말에 같은 `> replaces: <토큰>`이 있고, 토큰은 이전 파일 이름의 마지막 부분입니다. 맞는 쪽을 남기고 다른 쪽을 지우세요. |
| 한쪽은 수정, 한쪽은 삭제 | 수정한 내용이 있습니다 |
| 둘 다 삭제 | 없습니다 |

`git merge`, `git rebase`, `git merge --squash`, `git cherry-pick`에서 모두 같습니다. 위 표의 모든 줄을
네 가지 방법으로 각각 시험합니다. 두 브랜치가 같은 기억을 이미 지웠다면 삭제 커밋을 `git cherry-pick`할 때 바꿀 것이
없어 Git이 멈추고 묻습니다. `git cherry-pick --skip`으로 건너뛰면 됩니다.

수정이 도중에 멈추면 고친 내용이 있는 파일과 이전 내용이 남아 있을 수 있는 파일을 알려 줍니다. 고친
내용은 저장되어 있으니 다시 수정하지 말고 필요 없는 쪽을 지우세요.

여러 개를 한꺼번에 저장하다 실패하면 전체를 되돌립니다. 도중에 프로세스가 강제로 종료되면 그때까지 저장한 기억은
남습니다. 같은 `idempotency_key`로 같은 `mem_batch_add`를 다시 보내면 나머지를 마저 저장합니다. 키가 없었다면 무엇이
저장되었는지 확인한 뒤 다시 보내세요.

## 한계

- **수정만 골라 가져오면 충돌할 수 있습니다.** 그 기억이 없던 브랜치에 수정 커밋만 `git cherry-pick`하면
  충돌로 멈춥니다. 기억을 추가한 커밋을 먼저 가져오세요.
- **수정해도 처음 쓴 사람의 태그가 남습니다.** 태그는 기억을 쓴 사람을 나타내며 마지막으로 고친 사람을
  나타내지 않습니다. 수정하면서 다른 `author:`를 직접 적으면 적은 대로 둡니다.
- **스쿼시로 합친 뒤에는 바뀐 파일에 이전 내용이 함께 남을 수 있습니다.** memtomem은 그 파일 전체를 무시합니다.
  본문에 이 줄이 따로 한 줄로 들어 있는 기억은 저장할 때 거부합니다.
- **내용은 git 기록에 남습니다.** 커밋한 모든 파일이 그렇습니다. 공유 기억은 쓰기 전에 비밀 정보 검사를
  거치며, 이 디렉터리에는 `force_unsafe`가 적용되지 않습니다.
- **편집기로 직접 고친 파일은 보통 파일과 같습니다.** 두 사람이 한 파일의 같은 줄을 바꾸면
  `union` 규칙이 두 줄을 모두 남깁니다. 기억을 따로 유지하려면 memtomem으로 고치세요.
- **준비하기 전에 만든 날짜 파일은 그대로 있습니다.** 계속 검색되고, 수정하면 그 파일이 바뀝니다.
- **이 기능이 없는 memtomem은 계속 날짜 파일에 이어 씁니다.** `union` 규칙 덕분에 충돌 표시 없이 양쪽
  줄이 남지만 두 기억의 줄이 섞일 수 있습니다. 바뀐 파일은 주석 한 줄로 보입니다. 모두 업그레이드하면
  피할 수 있습니다.
- **저장을 기다리는 동안 받은 변경이 이 설정을 켜거나 끄면** 그 저장을 거부합니다. 다시 저장하세요.
- **`shared-memory.json`이 손상되면** 고칠 때까지 공유 기억 쓰기를 거부합니다. 말없이 날짜 파일로
  돌아가지 않습니다.

내 개인 기억은 달라지지 않습니다. `user`와 `project_local` 기억은 계속 날짜 파일에 저장됩니다.

## 함께 보기

- [git worktree에서 쓰는 프로젝트 기억](configuration.md#project-memory-from-a-git-worktree) — 연결된
  worktree는 원래 체크아웃의 공유 기억에 씁니다
- [여러 기기 동기화](multi-device-sync.md) — 내 개인 기억을 여러 컴퓨터에서 쓰는 방법
- [ADR-0051](../adr/0051-entry-files-for-git-shared-memory.md) — 파일을 이렇게 나눈 이유
