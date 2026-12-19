# 주간 회고 절차 (monitor calendar-weekly, 일요일 21:02 KST)

지난 7일을 돌아보고 다음 주에 더 잘할 것을 남긴다. 읽기와 memory·초안 쓰기만 한다. 설정·monitor·ops/*.md는 바꾸지 않는다.

1. 근거를 모은다(읽기 전용):
   - owner와의 대화: ~/.gajaeway/memory/daily/<지난 7일>/ (gateway의 inbound 기록은 정리되므로 이게 원본이다).
   - 보낸 메시지: `sqlite3 -readonly ~/.gajaeway/gateway.db "select origin_key,state,created_at from deliveries where julianday(created_at)>julianday('now','-7 days')"`
   - 실패: 같은 DB의 monitor_failures.failed_at 기준 최근 7일을 monitor_events.event_id로 연결해 집계함.
   - ~/.gajaeway/memory/reflections/ 지난 회고.
2. 찾는다:
   - owner가 정정하거나 불평한 것(알림 과다, 틀린 답, 같은 질문 반복). 원인 한 줄.
   - 두 번 이상 손으로 한 같은 종류의 일. 스킬 후보다(AGENTS.md 기억과 학습).
   - 3번 이상 실패한 monitor.
3. 남긴다: ~/.gajaeway/memory/reflections/<KST 날짜>-weekly.md에 위 세 가지와 근거(날짜·monitor 이름). 스킬 후보는
   data/skill-drafts/<이름>/SKILL.md 초안을 쓴다.
4. 알릴 것이 있을 때만 이 monitor 결과로 owner DM에 한 메시지: 첫 줄 `[Reflect] 주간 회고`, `•` 줄로 개선 제안(최대 5개, 각각 무엇을·왜),
   스킬 초안은 `[Skill] draft <이름>: <용도>` 줄. 제안의 실행은 owner 승인 후(AGENTS.md 권한). 없으면 [SILENT].
