# 코딩 세션 이벤트 절차 (monitor efforts-sessions-event)

알림은 owner가 텔레그램으로 시켜서 gajae-way가 `send`로 일을 넣은 세션만 보낸다(owner 2026-10-28). 다른 세션의 상태 변화는 알리지 않는다.

Mac의 herdr listener가 `pane.agent_status_changed`, `pane.closed`, `pane.exited`를 감지해 OCI webhook으로 보낸다.
OCI의 `sessions-event-recv.sh`가 `sessions.py event`로 `data/sessions-watch.json`을 확인하고, 감시 중인 pane의 관심 상태만 webhook에 넘긴다. 회사(infinite-block) 세션 내용은 확산 그룹·외부 금지.

Webhook payload는 `{pane, status, prev, ts}`다. `pane.closed`는 `GONE`, `pane.exited`는 `error`로 변환한다. 감시 pane이 아니거나 관심 상태가 아니면 monitor를 깨우지 않는다. `done`/`idle`/`error`/`GONE`이면 감시 목록에서 빠지고 monitor를 깨운다(`working -> idle`도 종료다: 끝날 때 pane을 보고 있으면 herdr가 `done` 대신 `idle`을 보낸다, 12-03 w46). 단 `open` 직후 늦게 온 시작 이벤트(prev가 unknown/null인 `idle`)는 종료가 아니므로 감시를 유지하고 알리지 않는다.

1. `blocked ->`: 입력·승인을 기다린다. `sessions.py read <pane> 40`으로 무엇을 묻는지 확인해 한 줄로 요약한다.
2. `done` 또는 `idle`: 시킨 일이 끝났다. `sessions.py read <pane> 80`으로 결과와 남은 일을 읽고 다음 셋 중 하나만 한다(알리고 끝내지 않는다).
   - (a) 같은 일 범위의 남은 일(배포 게이트가 요구한 커밋, 테스트·검증 재실행, 빠진 보고): 같은 pane에 `sessions.py send <pane> "<무엇을 마무리할지>"`로 마무리시킨다. DM은 보내지 않고 다음 이벤트를 기다린다.
   - (b) owner 결정이 필요한 일(merge, 릴리스, push, 클라우드, 실거래, 계정 로그인, 범위 밖 일)이 남았다: DM에 결과 요지와 결정할 것을 한 메시지로 묻는다. workspace는 닫지 않는다(답장 후속을 같은 pane에 send).
   - (c) 남은 게 없다: `data/sessions-opened.json`에 있는(=우리가 `open`으로 연) pane이면 `sessions.py close <pane>`로 닫고, DM에는 결과 한두 줄만 쓴다. owner가 연 pane이면 닫지 않고 결과만 쓴다(close가 거부한다).
3. `error` 또는 `GONE`: 세션 이상. 닫힌 pane은 읽지 않는다.
4. 형식(ops/FORMAT.md): 첫 줄 `[Session] <waiting|done|error> N`, 세션마다 `• <pane> <cwd 마지막 폴더> · <title>` 다음 줄에 요지. 여러 이벤트는 한 메시지로 묶는다.
5. `send`(세션에 입력)는 owner가 그 pane과 보낼 내용을 명시해 승인한 경우, 또는 2(a)처럼 dispatch로 연 세션에 같은 일의 마무리를 시킬 때만 쓴다(위임 승인에 포함). 보낸 뒤 read로 반영을 확인한다. send가 그 pane을 감시 목록에 넣고, 결과는 이 monitor가 같은 owner DM에 알린다.

Herdr socket이 끊기면 Mac listener는 backoff 후 재접속하고 현재 상태를 다시 구독한다. 연결이 끊긴 동안 생긴 변화는 replay하지 않으며, offline/back 공지는 만들지 않는다.
