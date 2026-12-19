# GitHub 스타 브리핑 (monitor sources-stars, 매일 08:04 KST, owner DM)

owner(sskys18)가 GitHub에 스타한 저장소를 설명하고, 우리 전체 설정에 어떻게 쓸지 추천한다. 읽기와 data/stars 상태 쓰기만 한다.
설정·monitor·ops/*.md·코드는 바꾸지 않는다. 추천의 실행은 owner 승인 후(AGENTS.md 권한, ops/dispatch.md).

1. `python3 ops/stars.py pending`. 첫 실행은 현재 스타 목록을 기준선으로만 저장한다. 이후 기준선 뒤에 새로 스타한 미발송 저장소(`items`, `kind=new`)만 분석·발송 대상임. `items`가 비면 정확히 [SILENT].
2. 저장소 분석은 Gemini(agy -p, owner 2026-12-11)가 한다. 저장소마다 `bash ops/stars-agy.sh <repo>`를 한 번 실행한다(bash 시간 제한 330초).
   스크립트가 README(12KB까지)·AGENTS.md·monitor 목록·파일 목록을 프롬프트에 넣어 `agy -p --mode plan`(읽기 전용, 도구 없음)으로 묻는다.
3. 0이 아닌 종료(agy 실패, 시간 초과, 403, 빈 답)이면 그 저장소는 보내지 않고 mark하지 않으며, 결과 끝에
   `agy 실패 <repo>: <오류 한 줄>`을 쓴다. 다른 모델로 대신 분석하지 않는다. `Terms of Service` 403이면 남은 저장소도 멈춘다.
   agy 답의 파일·monitor 이름은 실제로 있는지 확인하고, 없는 이름은 지운다. 판정과 문장은 agy 답을 따른다.
4. 저장소마다 판정 하나: `adopt`(지금 붙일 곳이 있다), `try`(작게 시험할 가치), `ref`(참고만), `skip`(겹치거나 오래됨, archived).
5. 이 monitor 결과로 owner DM에 한 메시지(ops/FORMAT.md 형식), 첫 줄 `[Stars] 새 N`(발송 저장소 수). 저장소마다:
   `• <repo> (<언어>, ★<수>) · <판정>`, 다음 줄에 무엇인지 한 줄, 다음 줄에 `→ ` 우리 설정의 어디에 어떻게 쓰는지(파일·monitor·호스트 이름).
   adopt·try는 `할 일:` 번호로 구체 작업 한 줄. 링크는 저장소 URL. 새 도구를 설치할 때는 릴리스 3일 경과 규칙(공급망)을 적는다.
6. 메시지 전달 성공 후에만 `python3 ops/stars.py mark <repo>...`로 전달된 저장소를 기록한다. 전달 실패나 agy 실패 저장소는 mark하지 않아 다음 실행에서 다시 나온다.
7. owner가 할 일 번호에 ㄱㄱ로 답하면 ops/dispatch.md로 해당 저장소 gjc 세션에 맡긴다. 그 번호 하나만 승인이다.
