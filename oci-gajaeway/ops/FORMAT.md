# 텔레그램 메시지 형식 (모든 운영 monitor 공통)

owner DM의 모든 운영 메시지에 같은 구조를 쓴다(owner 2026-12-11: 포럼 폐지). gateway 답장과 monitor 출력은 adapter가 Markdown을 Telegram HTML로 바꾸므로 HTML을 직접 쓰지 않는다. DM 질문 답장도 같다.

```
**[태그] 한 줄 요지 · 상태**

핵심 수치 · 핵심 시각 · 판정

**그룹 이름**
  · 짧은 항목
  · 짧은 항목

> 긴 근거 또는 상세 기록

**할 일**
1. owner의 할 일이나 승인 요청
```

서식
- 첫 줄 전체와 그룹 이름을 굵게 쓴다. 상태가 없는 보고는 상태를 생략한다. 첫 줄의 기존 태그와 상태, 라우팅 조건은 바꾸지 않는다.
- 핵심 수치·시각·판정은 선택적으로 한 줄에 ` · `로 구분한다. 그룹은 빈 줄로 나누고, 항목은 `  · `로 시작해 약 70자 이내로 쓴다. 같은 내용을 반복하지 않는다.
- 긴 근거는 짧은 핵심 항목 아래에 `> ` 인용으로 둔다. gateway adapter의 인용은 일반 `<blockquote>`이며 접히지 않는다. raw HTML은 이스케이프되므로 접기 문법을 만들어 쓰지 않는다. 직접 Telegram HTML로 보내는 경로에서만 `<blockquote expandable>`를 쓸 수 있다.
- `[이름](URL)`로 링크하고 맨 URL은 쓰지 않는다. 명령·파일·ID·오류 문구는 인라인 코드로 쓴다.
- `**할 일**`은 실제 owner 할 일 또는 승인 요청이 있을 때만 맨 마지막에 번호 목록으로 둔다.
- `#` 제목, 표, 코드블록, 기울임, 취소선, gateway Markdown의 HTML 태그는 쓰지 않는다.

규칙
- 한국어(owner 2026-11-01), 짧게. 문장은 모두 명사형으로 끝낸다(확인함·없음·필요·예정·완료처럼 '-함/-음/-됨' 또는 명사). '-다'·'-습니다'·'-어요'·'-요'·'-세요'로 끝내지 않는다. 이모지·장식 기호·긴 대시를 쓰지 않는다. 방향은 글자(상승·하락, +/−)로 쓴다(owner 2026-12-03). 시각은 KST `MM/DD HH:MM`. UTC로 쓰지 않는다. 태그와 기존 상태는 그대로 둔다(아래 표).
- 첫 줄만 읽어도 무슨 일인지 알 수 있게 쓴다. 태그는 아래 표에서 하나.
- 실행한 명령, 읽은 파일, "변경·커밋·재시작 없음" 같은 작업 경위는 쓰지 않는다. 결과만 쓴다.
- 정상·변화 없음·이미 처리됨이면 정확히 [SILENT]. 보고할 것이 있을 때만 보낸다.
- 같은 내용을 두 번 쓰지 않는다.

모든 보고는 owner DM으로 간다(owner 2026-12-11, gajae-way). 아래 표의 태그로 종류를 구분한다.

| 태그 | 쓰는 곳 |
|---|---|
| [Health] | ops-health: 새 문제(NEW), 해결(CLEARED) |
| [Morning brief] | calendar-morning |
| [Digest] | calendar-digest 실행 결과 (다이제스트 본문은 send.js가 DM에 보냄) |
| [Research error] | sources-research: 오류로 막힌 item만 |
| [Exposure] | ops-security: 퍼진 보안 소식의 우리 기기 노출 판정 (ops/ops-security.md) |
| [Exposure·crypto] | ops-security: 크립토 사건의 우리 서비스·지갑·SDK 노출 판정 (ops/ops-security.md 4b) |
| [Ops] | ops-inbox |
| [Mail] | ops-mail-gmail 카드(개인은 [Mail·personal]), inbox-triage.py mail-card |
| [Slack] | ops-slack |
| [Session] | efforts-sessions-event |
| [Reminder] | 일회성 리마인더 |
| [Reflect] | calendar-weekly |
| [Stars] | sources-stars |
| [Study] | study-brief |
| [TG] | ops-tg-unread: 07:01 안 읽은 텔레그램 요약 (ops/ops-tg-unread.md) |
| [Inbox] | inbox-triage.py: 나에게 온 텔레그램·Slack 메시지 카드·리마인드 (Investigate·Ignore·Read 버튼) |
| [Inbox·company] | inbox-triage.py: 묻는 것이 있는 회사 방·채널 메시지, 무음 카드 |
| [Inbox·조사] | sources-triage monitor: 카드의 Investigate 결과 (ops/sources-triage.md) |

상태가 있는 보고는 첫 줄 요지 끝(닫는 `**` 앞)에 ` · resolved` / ` · needs approval` / ` · needs code fix` / ` · critical` / ` · info`를 붙인다.
` · critical`(owner 2026-12-03)은 owner가 손대야 멈춘 것이 다시 도는 실패에 쓴다: 정기 작업이 결과 없이 멈춤(다이제스트 미발송 등), 결제·잔액·인증 오류(HTTP 401/402/403, 크레딧 소진), 전송 실패. 같은 원인이 이미 보고됐으면 다시 쓰지 않는다. 글에는 원인, 멈춘 단계, 보존된 자료, 다시 돌리는 방법을 모두 쓴다.
첫 줄에 접미사 뒤의 기호나 추가 설명을 붙이지 않는다. ` · needs approval`은 owner 승인이 필요할 때만 쓴다.
memory-* monitor는 텔레그램에 글을 쓰지 않는다(owner 2026-11-22). 실패나 복구는 data/memory 기록에만 남기고 답은 정확히 [SILENT].

## 예시

변경 전:
```
**[Health] 백업 실패 · needs approval**
• 백업 작업이 실패함
• 마지막 성공은 12/05 08:00
• 백업 재시작 승인 필요
```
변경 후:
```
**[Health] 백업 실패 · needs approval**

마지막 성공 12/05 08:00 · 실패 1건

**상태**
  · 백업 작업 중단
> 실패 단계와 보존된 자료, 재실행 방법 기록

**할 일**
1. 백업 재시작 승인
```

변경 전:
```
**[Study] 학습 결과**
• 완료 3건
• 보류 1건
• 자료 정리 완료
```
변경 후:
```
**[Study] 학습 결과**

완료 3건 · 보류 1건

**결과**
  · 학습 자료 정리 완료
  · 미확인 자료 1건 보류
```
