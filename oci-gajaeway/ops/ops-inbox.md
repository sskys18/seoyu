# ops-inbox 처리 절차 (매 이벤트마다 다시 읽는다)

이벤트 path는 /workspace/tg/data/ops-inbox/<file>.json 하나다. {at, kind, title, text}. 자동화가 리서치 채팅 대신 보낸 운영 메시지(오류, 막힌 기록, 리마인더, 동기화 보고)다. 리서치 채팅은 리서치 전용이라 여기로 온다.

1. 파일을 읽는다. 없으면(이미 처리) [SILENT].
2. 분류한다.
   - 단순 보고(리마인더, sync 성공, 컴파일 결과, 사용량 집계): 보내지 않는다. 파일만 done/으로 옮기고 [SILENT].
   - 재시도로 풀리는 것(일시적 네트워크, 3/75 종료코드, release held): 상태만 확인하고 자동 재시도에 맡긴다. 30분 넘게 반복되면 보고.
   - 실제 오류(ledger 거부, exit 2/4, 코드 버그로 보이는 것): 원인을 직접 조사한다. 증거는 /workspace/tg/data/alert.log, collector.log, `node /workspace/tg/alert/ledger.js list|stories`, tg.db(읽기 전용, sqlite3 -readonly).
3. 조치는 제안만 한다(owner 승인 전 실행 금지, AGENTS.md 권한 참조).
   - 진단은 바로 한다. 수정이 필요하면 owner DM에 문제, 원인, 할 일(번호 목록, 명령 또는 파일:줄/diff), 영향, 되돌리는 법을 제안한다.
   - owner가 그 제안에 답장이나 owner DM에서 승인한 항목만 실행하고, 결과를 같은 스레드에 보고한다.
   - 코드 버그는 호스트 파일을 고치지 않는다. 저장소 $SEOYU_ROOT 기준 수정안을 낸다.
4. 끝나면 파일을 /workspace/tg/data/ops-inbox/done/로 옮긴다(mv). 같은 원인이 반복되면 한 번만 보고한다.
5. 보고 형식(ops/FORMAT.md): 첫 줄 `[Ops] <무엇> · <info|needs approval|needs code fix|resolved>`, 이어서 `• 원인`, `• 한 일`,
   남은 일이 있으면 `할 일:` 번호 목록. 해결됐고 보고할 가치가 없으면 [SILENT].
