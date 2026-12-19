# Study alarm (monitor `study-brief`, 매일 21:00 KST)

1. `python3 ops/study.py /workspace/Personal-Vault`을 실행한다. 스크립트는 볼트를 읽기만 한다.
2. 성공하면 표준 출력 내용을 이 monitor 결과로 owner DM에 그대로 게시한다. 진행률, 잠금 상태, 복습일, 주간 체크 항목을 직접 계산하거나 고쳐 쓰지 않는다.
3. 스크립트가 실패하면 표준 오류 내용을 owner DM에 그대로 게시한다. 대체 메시지를 만들거나 볼트를 수정하지 않는다.
