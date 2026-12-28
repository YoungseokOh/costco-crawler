# Automation Flow

## 개요
현재 파이프라인은 public crawler 레포를 데이터 소스로 사용하고, private 레포에서 실제 배포를 수행합니다.

1. public repo (`costco-crawler`)에서 `crawl.yml` 실행
2. 크롤링 후 schema와 코코달인 원본 parity 검증
3. 전체/카테고리 급감 또는 원본 내부 불일치가 없을 때만 `data` 커밋
4. public workflow가 private repo로 `repository_dispatch` 호출
5. private repo(`hack-the-costco`)의 `deploy_from_crawler.yml` 실행
6. public data 동기화 후 Firebase 배포
7. 배포 URL 해시 검증

별도 수동 검수용 워크플로우:

1. public repo (`costco-crawler`)에서 `image_transform_smoke.yml` 수동 실행
2. `data/current/products.json` 기준 distinct `image_hash` 3개 랜덤 샘플 선택
3. xAI 이미지 편집 호출 후 `before/after` artifact 업로드
4. commit 없음
5. private dispatch 없음
6. Firebase 배포 없음

## public workflow 핵심
파일: `.github/workflows/crawl.yml`

- 스케줄: `17 */4 * * *`
- 수동 입력: `force`, `allow_unsafe_drop` (`true/false`)
- 자동 차단:
  - 전체 상품 수가 이전 공개본 대비 20% 이상 감소
  - 이전 10개 이상 카테고리가 50% 이상 감소
  - `saleSummary.product_cnt`와 실제 `productList`가 2개 초과 불일치
- commit 전 `scripts/verify_source_parity.py`가 상품 ID와 카테고리 수를 원본과 대조
- dispatch 조건:
  - 데이터 변경(`changed=true`)이거나
  - 수동 실행 + `force=true`
  - main에서 변경이 없어도 Hosting의 storage_version·data_revision 또는 RTDB의 공개 data_version이 다르면 재요청

수집을 건너뛰거나 커밋이 없는 경우에도 안전 검사를 통과하면 배포 상태를 확인한다.
조회 실패 시 배포를 추측하지 않고 해당 실행을 실패 처리한다. 다음 주기에 다시 확인한다.
비공개 워크플로는 배포 직전에 최신본과 대조해 이미 반영된 요청을 종료한다.
Hosting이 최신이면 파일 검증 후 RTDB만 갱신한다.

다음 배포 장애 후 Actions의 Crawl 요약에서 `hosting_pending`과 `rtdb_pending`을 확인한다.
두 상태의 실행 중 dispatch HTTP 2xx를 받은 비율과 다음 점검에서 같은 버전이
`aligned`로 확인된 비율을 따로 집계한다. 새 버전으로 교체된 건은 복구율에서 제외한다.
반복해서 대기 상태가 나오면 비공개 배포 로그를 확인한다.

## dispatch payload
- `event_type`: `crawler_data_updated`
- `client_payload.public_repo`: 예) `YoungseokOh/costco-crawler`
- `client_payload.retry_unchanged`: 변경 없는 카탈로그의 배포 재요청 여부 (boolean)
- `client_payload.public_sha`: 크롤링 후 최신 커밋 SHA
- `client_payload.data_version`: `readlink data/current` 기반 버전명

`manifest.version`과 `data_version`의 날짜는 코코달인 공지의 `업데이트 완료` 날짜를
사용합니다. 할인 시작일 기반 `sale_period`는 상품 할인 이력과 `first_seen_version`에
계속 사용합니다.

동일 코코달인 업데이트 날짜에 상품 내용이 달라지면 `data_version`에는
`YYYY-MM-DD--<revision>` 형식의 불변 스냅샷 이름이 들어갈 수 있습니다.

## 필요한 시크릿
public repo:
- `PRIVATE_REPO_DISPATCH_TOKEN`

private repo:
- `FIREBASE_TOKEN`
