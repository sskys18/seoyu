# 볼트 컴파일 (monitor `vault-compile`, 매일 23:30 KST)

OCI writer runtime(`/workspace/opt/knowledge`)과 writer 볼트(`/workspace/Personal-Vault`)만 사용함. 각 단계는 bash 시간 제한 1800초로 한 번씩 순차 실행함. 실행 중인 단계가 있으면 새로 시작하지 않고 종료 결과 확인 필요. writer lease 충돌 시 중단함. 각 단계 시작과 종료 시각, 종료 코드만 기록하고 원문 전체 출력 금지.

시간 초과나 응답 유실 시 자동 재실행 금지. 같은 실행 ID의 journal, pending/blocked/synced receipt, Git 상태를 대조함. 이미 sync 성공이면 push 확인만 수행함. 적용 여부 불명, pending, 충돌 또는 실패 시 증거를 보존하고 해당 단계와 경과 시간을 보고한 뒤 중단함. 이전 준비본이나 답변 재사용 금지.

시작 전에 `/home/ubuntu/.gajaeway/workspace/knowledge/vault-pipeline/capture-sync.sh`를 실행함. 이전 pending receipt 처리 후 원격과 일치하는 깨끗한 writer 볼트인지 확인함. 실패, 미해결 receipt 또는 충돌 시 볼트에 쓰지 않고 owner DM에 이유를 보고함.

1. `/workspace/opt/knowledge/bin/knowledge prepare --out <P> >/dev/null` 실행함. stdout은 파일과 같은 대용량 JSON이므로 stderr와 종료 코드는 그대로 확인함. `<P>`는 `/workspace/.gjc/knowledge/compile/<YYMMDD>.<id>.prepared.json`으로 이번 이벤트 전용 새 경로 사용함. 성공 후 Python으로 경로 목록과 대상별 필요한 context만 나눠 읽고 전체 대상에 대한 답변을 한 파일로 작성함. 추가 inventory, prepare, 대상별 compile-apply 호출 금지.
2. `<P>`를 읽고 답 JSON `<A>`를 쓴다. `<P>`의 target ID, 경로, managed region, 답 스키마만 쓴다. 바뀐 점과 그 의미를 한국어로 종합하고, 기존 작성 문장은 보존하며 `<P>`의 source_refs만 인용한다. target을 만들거나 볼트 파일을 직접 고치지 않는다.
3. `/workspace/opt/knowledge/bin/knowledge compile-apply --prepared <P> --answers <A> --receipt /workspace/.gjc/knowledge/receipts/pending/<id>.json`로만 적용한다. blocked/error면 멈추고 직접 수정이나 예전 형식으로 대체하지 않는다.
4. applied receipt만 `/workspace/opt/knowledge/bin/knowledge sync --receipt /workspace/.gjc/knowledge/receipts/pending/<id>.json --message "Research: compile <YYMMDD>"`로 sync한다. sibling sync receipt가 `sync.state: succeeded`인지 확인하고 `sync.reference`를 push된 commit SHA로 기록한다. Daily 노트는 쓰지 않고 `<P>`가 허용한 target과 region만 바꾼다.

보고: 이 채팅(owner DM)에만 쓴다. sync가 blocked이거나 충돌이면 이유를 한국어로 쓴다. 새 Atlas/Notes 주제가 있으면 한 줄로 쓰고, 볼트 노트는 배포 주소 뒤에 볼트 경로에서 `.md`를 빼고 공백은 `-`로 바꿔 링크한다. 바뀐 것이 없으면 정확히 `[SILENT]`. 단계, 소요 시간, receipt·hash·commit 검증 내역은 쓰지 않는다.
