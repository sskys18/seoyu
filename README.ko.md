# Seoyu

[English](README.md)

Seoyu는 개인 메시지, 지식 관리, 사이트 발행을 연결하는 셀프 호스팅 자동화 도구 모음임. 계정 정보와 개인 노트는 저장소 밖에서 관리함.

## 주요 기능

- **메시지 분류:** Gmail, IMAP, Slack 메시지 참조 수집과 소유자 전용 확인 요청, 전달 결과 추적
- **지식 관리:** 승인된 노트의 접근 권한별 검색, 리서치 이력 관리, 선택한 콘텐츠로 정적 사이트 생성
- **정보 수집:** YouTube 업데이트 동기화, 관련 Telegram 메시지 묶기, 정기 요약 준비
- **작업 운영:** 일정과 실행 대상 미리보기, 사용량 집계, 복원된 SQLite 데이터베이스 검증
- **실제 운영:** OCI 호스트용 gajae-way 모니터 절차와 스크립트, Telegram 수집기와 알림 데몬, macOS 실행 에이전트와 Daily 볼트 스킬, `ops/deploy.sh` 배포

기본 설치만으로 외부 계정과 연결되지 않음. 실제 운영에는 별도 인증 정보, 권한, 일정 설정이 필요함. 소유자 고유 값(채팅 ID, 호스트, 계정)은 [config/settings.schema.json](config/settings.schema.json) 형식의 비공개 설정 파일 하나에 둠. 자세한 내용은 [배포](docs/system/deployment.md) 참고.

## 로컬 실행

Python 3.12 이상, uv, Node 24, Bun이 필요함. 암호화 복구 테스트에는 `age`와 `age-keygen`도 필요함. 저장소 루트에서 실행함.

```sh
ops/test.sh
uv run --frozen python -m workspace.control --help
uv run --frozen python -m workspace.knowledge.capture --help
uv run --frozen python site/gen_home.py --help
```

테스트에는 합성 데이터만 사용함. 제어 CLI는 실행 대상만 표시함. 실제 프로필, 인증 정보, 복구 키, 운영 증빙은 저장소 밖에 보관함.

[자동화](docs/system/automation.md) · [배포](docs/system/deployment.md) · [런타임 구성](docs/system/runtime.md) · [운영](docs/system/operations.md)

## 외부 런타임

필요한 기능에 한해 [gajae-way](https://github.com/Yeachan-Heo/gajae-way)와 [gajae-code](https://github.com/Yeachan-Heo/gajae-code)를 별도 설치함. Seoyu 저장소에서 두 프로젝트를 빌드하거나 배포하지 않음.

`python3 -m ops.upstreams --latest`로 [고정 버전](config/upstreams.json)을 공식 배포 정보와 대조하고 최신 버전을 확인함. 게이트웨이가 요구하는 엔진 버전을 확인한 뒤 두 버전을 함께 갱신함. 이 명령은 설치나 실제 운영 호환성 검증을 수행하지 않음.

## 라이선스

[AGPL-3.0-only](LICENSE) 적용. 2026-12-15에 gajae-way 수정 배포판에서 Seoyu 애플리케이션을 분리함. 이전 게이트웨이 이력의 원 저작권 고지(Copyright (C) 2026 Yeachan Heo)를 유지함.
