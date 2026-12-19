# 자가 수리 절차: Health 문제 → Mac gjc 수리 세션 (owner 2026-12-02)

**일시 중지 (owner 2026-12-08):** 게이트웨이 bind 장애를 Mac 메인 세션이 고치는 동안 수리 세션을 열지 않는다. 아래 절차를 실행하지 말고 NEW 문제마다 `• fix session: paused`만 적는다. 이 문단이 삭제되면 다시 열기 시작한다.

owner가 2026-12-02 "에러가 나면 gjc 세션을 열어 스스로 고쳐라"라고 했다. 이 문서가 그 상시 위임이다.
ops-health가 NEW 문제를 찾으면 owner 승인을 기다리지 않고 문제마다 Mac 저장소 세션을 하나씩 연다.
코드를 고치는 쪽은 Mac 세션이다. 이 호스트에서는 계속 아무것도 재시작하거나 바꾸지 않는다(AGENTS.md 권한).

1. 대상: health.sh의 `NEW PROBLEM ...` 줄 하나에 세션 하나. `Mac offline`/`Mac back online`, CLEARED, ONGOING은 열지 않는다.
   예외: 같은 실행에서 나온 `monitor <이름> runs failing`/`stuck in failed` 줄은 게이트웨이 공통 원인(dispatch, broker, 세션 bind)이므로 모니터 수와 관계없이 `selffix-gateway-dispatch` 세션 하나로 묶고, 글에 해당 모니터를 모두 적는다(2026-12-08: bind 실패 하나로 세션 7개가 열려 같은 원인을 각자 조사함).
2. 중복 금지: `python3 ops/sessions.py list`에 같은 문제의 `selffix-` workspace가 이미 열려 있으면 새로 열지 않고 그 pane을 적는다. 모니터 실패는 `selffix-gateway-dispatch`가 열려 있으면 새 모니터가 추가되어도 다시 열지 않는다.
   같은 문제로 24시간 안에 세션을 이미 두 번 열었으면(`data/sessions-opened.json`) 다시 열지 않고 노트를 ` · needs approval`로 쓴다.
3. 열기: `python3 ops/sessions.py open "$SEOYU_ROOT" selffix-<짧은 이름> "<글>"`(폴더는 따옴표로 넘긴다, dispatch.md 2번).
   "ovis unreachable"이면 Mac이 꺼진 것이다. 열지 않고 그 문제에 `• fix session: Mac offline`을 적는다. 다음 NEW가 아니므로 Mac이 켜지면 morning brief의 ONGOING이 다시 알린다.
4. 글:
   ```
   [Self-fix] <문제 한 줄>
   <health.sh 줄 그대로와 read-only로 확인한 원인 근거 2-5줄, 시크릿·토큰 제외>
   oci/AGENTS.md와 docs/handoff.md를 읽고 원인을 찾아 저장소에서 고치고 테스트로 확인해.
   커밋하고, 배포 게이트(docs gate 포함)를 통과하면 ops/deploy.sh로 OCI에 배포하고 같은 증상이 사라졌는지 확인해.
   main push, 클라우드 리소스, 실거래, 시크릿 열람, 계정 로그인, 범위 밖 일은 하지 말고 결과와 남은 승인 사항을 보고해.
   ```
5. 결과는 efforts-sessions-event monitor(ops/efforts-sessions.md)가 owner DM에 알리고 마무리한다.
