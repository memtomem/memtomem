# 장애 해결 기록: lease claim retry

> 합성 기록입니다. 실제 장애나 운영 지침이 아닙니다.

- 발생 기록(memo): `incident_b751d757c7fd`, `incident_e02cfe820728`
- 패턴: `tool-retry-failure`
- 실패한 도구: `jobs::claim_lease`
- 증상: 두 실행에서 첫 호출 뒤 같은 인자로 재시도했고, 재시도도 실패해 실행이 error로 끝났다.
- 원인: 이전 worker의 lease가 아직 유효한데 완료 checkpoint를 읽지 않고 다시 claim했다.
- 수정: 재시도 전에 checkpoint와 lease owner를 읽고, lease가 만료됐고 작업이 미완료일 때만 claim한다.
- 수정 확인: 유효한 lease가 남은 작업으로 다시 실행해 재시도가 claim을 건너뛰는 것을 확인했다.
- 상태: 해결
