"""
API Fetcher
코코달인 API에서 데이터를 가져옵니다.
"""

import hashlib
import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

from crawler import DATA_DIR, MASTER_DIR, RAW_DIR
from crawler.core.catalog_safety import assess_catalog_safety, expired_removal_counts
from crawler.core.config import config


@dataclass(frozen=True)
class CatalogSnapshot:
    catalog_hash: str
    product_count: int
    min_from_date: Optional[str]
    category_counts: Dict[str, int]
    reported_category_counts: Dict[str, int]
    product_ids: tuple = field(default_factory=tuple)


def extract_cocodalin_update_date(notices: Any) -> Optional[str]:
    """Return the date Cocodalin announces its catalog update was completed."""
    if not isinstance(notices, list):
        return None

    patterns = (
        re.compile(
            r'(?P<year>20\d{2})\s*(?:년|[./-])\s*'
            r'(?P<month>\d{1,2})\s*(?:월|[./-])\s*'
            r'(?P<day>\d{1,2})\s*일?'
        ),
        re.compile(r'(?P<month>\d{1,2})\s*월\s*(?P<day>\d{1,2})\s*일'),
    )
    today = datetime.now(ZoneInfo('Asia/Seoul')).date()

    for notice in notices:
        if not isinstance(notice, dict) or notice.get('notice_type') != 'notice':
            continue
        content = str(notice.get('notice_contents') or '')
        if '업데이트' not in content:
            continue

        match = None
        for pattern in patterns:
            match = pattern.search(content)
            if match:
                break
        if match is None:
            continue

        try:
            month = int(match.group('month'))
            day = int(match.group('day'))
            year_value = match.groupdict().get('year')
            if year_value:
                return date(int(year_value), month, day).isoformat()

            reference_date = today
            for field_name in ('from_date', 'to_date'):
                raw_value = notice.get(field_name)
                if not raw_value:
                    continue
                try:
                    reference = datetime.fromisoformat(str(raw_value).replace('Z', '+00:00'))
                    if reference.tzinfo is not None:
                        reference = reference.astimezone(ZoneInfo('Asia/Seoul'))
                    reference_date = reference.date()
                    break
                except ValueError:
                    continue

            candidates = []
            candidate_years = (
                reference_date.year - 1,
                reference_date.year,
                reference_date.year + 1,
            )
            for candidate_year in candidate_years:
                try:
                    candidates.append(date(candidate_year, month, day))
                except ValueError:
                    continue
            if candidates:
                closest = min(
                    candidates,
                    key=lambda candidate: abs((candidate - reference_date).days),
                )
                return closest.isoformat()
        except (TypeError, ValueError):
            continue

    return None


class Fetcher:
    """API 데이터 Fetcher"""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(config.request.get('headers', {}))

        self.base_url = config.get('api.base_url')
        self.endpoints = config.get('api.endpoints', {})
        self.delay = config.get('request.delay', 0.5)
        self.max_retries = config.get('request.max_retries', 3)
        self.timeout = config.get('request.timeout', 10)

        self._crawl_log = self._load_crawl_log()
        self._last_notice_hash = self._crawl_log.get('last_notice_hash')
        self._last_catalog_hash = self._crawl_log.get('last_catalog_hash')
        try:
            raw_last_catalog_count = self._crawl_log.get('last_catalog_count')
            self._last_catalog_count = (
                int(raw_last_catalog_count) if raw_last_catalog_count is not None else None
            )
        except (TypeError, ValueError):
            self._last_catalog_count = None
        self._last_category_counts = self._load_last_category_counts()
        self._last_min_from_date: Optional[str] = self._crawl_log.get('last_min_from_date')
        self._last_check_result: Dict[str, Any] = {}

    def _load_last_category_counts(self) -> Dict[str, int]:
        raw_counts = self._crawl_log.get('last_category_counts')
        if isinstance(raw_counts, dict):
            try:
                return {str(key): int(value) for key, value in raw_counts.items()}
            except (TypeError, ValueError):
                pass

        # Older crawl logs do not contain per-category counts. Derive the
        # baseline from the last published products so the first guarded run is
        # protected as well.
        products_file = DATA_DIR / 'current' / 'products.json'
        try:
            with open(products_file, 'r', encoding='utf-8') as f:
                products = json.load(f)
            counts = Counter(
                str(product['category_id'])
                for product in products
                if product.get('category_id') is not None
            )
            return dict(counts)
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return {}

    def _load_crawl_log(self) -> Dict:
        """크롤링 로그 로드"""
        log_name = config.get('storage.crawl_log_file', 'crawl_log.json')
        primary_log_file = MASTER_DIR / log_name
        legacy_log_file = RAW_DIR / log_name

        for log_file in (primary_log_file, legacy_log_file):
            if not log_file.exists():
                continue
            try:
                with open(log_file, 'r', encoding='utf-8') as f:
                    log_data = json.load(f)
                # Legacy 위치(raw)에서 읽었으면 master로 승격해 경로를 통일한다.
                if log_file == legacy_log_file and not primary_log_file.exists():
                    with open(primary_log_file, 'w', encoding='utf-8') as f:
                        json.dump(log_data, f, ensure_ascii=False, indent=2)
                return log_data
            except Exception:
                continue
        return {}

    def _save_crawl_log(
        self,
        notice_hash: Optional[str],
        products_count: int,
        catalog_hash: Optional[str] = None,
        catalog_count: Optional[int] = None,
        check_reason: Optional[str] = None,
        min_from_date: Optional[str] = None,
    ):
        """크롤링 로그 저장"""
        log_file = MASTER_DIR / config.get('storage.crawl_log_file', 'crawl_log.json')
        existing: Dict[str, Any] = {}
        if log_file.exists():
            try:
                with open(log_file, 'r', encoding='utf-8') as f:
                    existing = json.load(f)
            except Exception:
                existing = {}

        now = datetime.now().isoformat()
        log = dict(existing)
        if notice_hash is not None:
            log['last_notice_hash'] = notice_hash
        if catalog_hash is not None:
            log['last_catalog_hash'] = catalog_hash
        if catalog_count is not None:
            log['last_catalog_count'] = catalog_count
        if check_reason:
            log['check_reason'] = check_reason
        if min_from_date is not None:
            log['last_min_from_date'] = min_from_date

        log['last_check_at'] = now
        log['last_crawl_at'] = now
        log['products_count'] = products_count

        with open(log_file, 'w', encoding='utf-8') as f:
            json.dump(log, f, ensure_ascii=False, indent=2)

    @property
    def last_check_result(self) -> Dict[str, Any]:
        """최근 check_update 결과"""
        return self._last_check_result

    def _short_hash(self, value: Optional[str]) -> str:
        if not value:
            return 'none'
        return value[:8]

    def _build_catalog_fingerprint(self) -> Optional[CatalogSnapshot]:
        """상품 스냅샷 해시 계산용 카탈로그 지문 생성.

        Returns:
            CatalogSnapshot 또는 API 조회 실패 시 None
        """
        categories = self._request('categories')
        if categories is None:
            print('[WARN] Catalog snapshot skipped: categories endpoint unavailable')
            return None

        all_products: List[Dict] = []
        category_counts: Dict[str, int] = {}
        reported_category_counts: Dict[str, int] = {}
        for cat in categories:
            category_id = cat.get('category_id')
            if category_id is None:
                continue
            products = self._request('products_by_category', category_id=category_id)
            if products is None:
                print(
                    '[WARN] Catalog snapshot skipped: '
                    f'products endpoint unavailable for category {category_id}'
                )
                return None
            category_key = str(category_id)
            category_counts[category_key] = len(products)
            try:
                reported_category_counts[category_key] = int(cat.get('product_cnt', 0))
            except (TypeError, ValueError):
                reported_category_counts[category_key] = 0
            all_products.extend(products)

        unique_products: Dict[Any, Dict] = {}
        for product in all_products:
            product_id = product.get('product_id')
            if product_id is None:
                continue
            if product_id not in unique_products:
                unique_products[product_id] = product

        normalized: List[Dict[str, Any]] = []
        for product_id in sorted(unique_products):
            product = unique_products[product_id]
            normalized.append(
                {
                    'product_id': product_id,
                    'sale_price': product.get('sale_price'),
                    'normal_price': product.get('normal_price'),
                    'discount': product.get('discount'),
                    'from_date': product.get('from_date'),
                    'to_date': product.get('to_date'),
                }
            )

        payload = json.dumps(
            normalized,
            sort_keys=True,
            ensure_ascii=False,
            separators=(',', ':'),
        )
        catalog_hash = hashlib.sha256(payload.encode()).hexdigest()

        # 가장 이른 from_date 추출 (세일 기간 교체 감지용)
        min_from_date: Optional[str] = None
        raw_dates = [p['from_date'] for p in normalized if p.get('from_date')]
        if raw_dates:
            try:
                parsed = [datetime.strptime(d, '%Y.%m.%d').date() for d in raw_dates]
                min_from_date = min(parsed).isoformat()
            except (ValueError, TypeError):
                pass

        return CatalogSnapshot(
            catalog_hash=catalog_hash,
            product_count=len(normalized),
            min_from_date=min_from_date,
            category_counts=category_counts,
            reported_category_counts=reported_category_counts,
            product_ids=tuple(unique_products),
        )

    def _expired_removal_counts(self, snapshot: CatalogSnapshot) -> Dict[str, int]:
        try:
            products = json.loads((DATA_DIR / 'current/products.json').read_text(encoding='utf-8'))
            # Never waive a drop using a stale or incomplete baseline.
            if (
                len(products) != self._last_catalog_count
                or len({str(p['product_id']) for p in products}) != len(products)
                or len(snapshot.product_ids) != snapshot.product_count
            ):
                return {}
            counts = Counter(str(p.get('category_id')) for p in products)
            if dict(counts) != self._last_category_counts:
                return {}
            return expired_removal_counts(
                products, snapshot.product_ids,
                today=datetime.now(ZoneInfo('Asia/Seoul')).date(),
            )
        except (OSError, TypeError, ValueError, AttributeError, KeyError):
            return {}

    def _request(self, endpoint_key: str, **kwargs) -> Optional[Any]:
        """API 요청"""
        endpoint = self.endpoints.get(endpoint_key, '')
        url = self.base_url + endpoint.format(**kwargs)

        for attempt in range(self.max_retries):
            try:
                response = self.session.get(url, timeout=self.timeout)
                response.raise_for_status()
                time.sleep(self.delay)
                return response.json()
            except requests.RequestException:
                print(f'[ERROR] Request failed ({attempt + 1}/{self.max_retries}): {url}')
                if attempt < self.max_retries - 1:
                    time.sleep(2**attempt)
        return None

    def check_update(self) -> tuple[bool, Optional[str]]:
        """업데이트 확인"""
        print('[INFO] Checking for updates...')
        notices = self._request('notice')

        if notices is None:
            self._last_check_result = {
                'should_crawl': False,
                'reason': 'notice_unavailable',
                'notice_changed': False,
                'catalog_changed': False,
                'notice_hash': None,
                'catalog_hash': None,
                'catalog_count': None,
                'source_update_date': None,
                'safety_blocked': False,
                'safety_reasons': [],
            }
            print('[WARN] Notice endpoint unavailable. Treating as no update.')
            print(
                'CHECK_RESULT '
                'reason=notice_unavailable '
                'should_crawl=false '
                'source_update_date=none '
                'notice_changed=false '
                'catalog_changed=false '
                'safety_blocked=false '
                'notice_hash=none '
                'catalog_hash=none '
                'catalog_count=unknown'
            )
            return False, None

        notice_str = json.dumps(notices, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
        notice_hash = hashlib.md5(notice_str.encode()).hexdigest()
        source_update_date = extract_cocodalin_update_date(notices)
        snapshot = self._build_catalog_fingerprint()
        catalog_hash = snapshot.catalog_hash if snapshot else None
        catalog_count = snapshot.product_count if snapshot else None
        min_from_date = snapshot.min_from_date if snapshot else None

        notice_changed = self._last_notice_hash != notice_hash
        if catalog_hash is None:
            catalog_changed = False
        elif self._last_catalog_hash is None:
            # 기존 로그에 카탈로그 해시가 없을 때 최초 1회 기준선을 만들기 위해 변경으로 간주
            catalog_changed = True
        else:
            catalog_changed = self._last_catalog_hash != catalog_hash

        # 세일 기간 교체 감지: 시작일로부터 7일 뒤에도 크롤하지 않았으면 강제 실행
        sale_rotation_due = False
        if self._last_min_from_date and not notice_changed and not catalog_changed:
            try:
                last_from = date.fromisoformat(self._last_min_from_date)
                expected_next = last_from + timedelta(days=7)
                today = date.today()
                last_crawl_str = self._crawl_log.get('last_crawl_at', '')
                last_crawl_date = (
                    date.fromisoformat(last_crawl_str[:10]) if last_crawl_str else None
                )
                rotation_not_crawled = last_crawl_date is None or last_crawl_date < expected_next
                if today >= expected_next and rotation_not_crawled:
                    sale_rotation_due = True
                    print(
                        f'[INFO] Sale rotation due: last_from={self._last_min_from_date}, '
                        f'expected_next={expected_next.isoformat()}, today={today.isoformat()}'
                    )
            except (ValueError, TypeError):
                pass

        update_detected = notice_changed or catalog_changed or sale_rotation_due
        catalog_count_change_ratio: Optional[float] = None
        if (
            catalog_count is not None
            and self._last_catalog_count is not None
            and self._last_catalog_count > 0
        ):
            catalog_count_change_ratio = (
                abs(catalog_count - self._last_catalog_count) / self._last_catalog_count
            )
            if catalog_count_change_ratio >= 0.2:
                print(
                    '[INFO] Catalog size changed significantly: '
                    f'previous={self._last_catalog_count}, current={catalog_count}, '
                    f'delta={catalog_count_change_ratio * 100:.1f}%'
                )

        safety_assessment = None
        expired_counts = {}
        if snapshot is not None:
            expired_counts = self._expired_removal_counts(snapshot)
            if expired_counts:
                print(f'[INFO] Naturally expired removals: {sum(expired_counts.values())}')
            safety_assessment = assess_catalog_safety(
                expired_category_counts=expired_counts,
                previous_total=self._last_catalog_count,
                current_total=snapshot.product_count,
                previous_category_counts=self._last_category_counts,
                current_category_counts=snapshot.category_counts,
                reported_category_counts=snapshot.reported_category_counts,
                max_total_drop_ratio=float(config.get('catalog_safety.max_total_drop_ratio', 0.20)),
                max_category_drop_ratio=float(
                    config.get('catalog_safety.max_category_drop_ratio', 0.50)
                ),
                min_category_baseline=int(config.get('catalog_safety.min_category_baseline', 10)),
                max_source_count_drift=int(config.get('catalog_safety.max_source_count_drift', 2)),
            )

            for category_id in sorted(safety_assessment.source_count_drifts):
                print(
                    '[WARN] Upstream summary count differs: '
                    f'category={category_id} reported={snapshot.reported_category_counts[category_id]} '
                    f'actual={snapshot.category_counts[category_id]}'
                )

        safety_blocked = bool(safety_assessment and safety_assessment.blocked)
        should_crawl = update_detected and not safety_blocked

        if safety_blocked:
            reason = 'catalog_safety_blocked'
            print('[ERROR] Catalog safety gate blocked automatic publishing:')
            for blocked_reason in safety_assessment.reasons:
                print(f'        - {blocked_reason}')
        elif should_crawl:
            if sale_rotation_due and not notice_changed and not catalog_changed:
                reason = 'sale_rotation_due'
            elif notice_changed and catalog_changed:
                reason = 'notice_and_catalog_changed'
            elif notice_changed:
                reason = 'notice_changed'
            else:
                reason = 'catalog_changed'
        elif catalog_hash is None:
            reason = 'notice_unchanged_catalog_unavailable'
        else:
            reason = 'notice_unchanged_catalog_unchanged'

        self._last_check_result = {
            'should_crawl': should_crawl,
            'reason': reason,
            'notice_changed': notice_changed,
            'catalog_changed': catalog_changed,
            'sale_rotation_due': sale_rotation_due,
            'notice_hash': notice_hash,
            'catalog_hash': catalog_hash,
            'catalog_count': catalog_count,
            'source_update_date': source_update_date,
            'min_from_date': min_from_date,
            'catalog_count_change_ratio': catalog_count_change_ratio,
            'category_counts': snapshot.category_counts if snapshot else {},
            'reported_category_counts': (snapshot.reported_category_counts if snapshot else {}),
            'expired_removal_count': sum(expired_counts.values()),
            'expired_category_counts': expired_counts,
            'safety_blocked': safety_blocked,
            'safety_reasons': list(safety_assessment.reasons) if safety_assessment else [],
            'total_drop_ratio': (safety_assessment.total_drop_ratio if safety_assessment else None),
            'category_drop_ratios': (
                safety_assessment.category_drop_ratios if safety_assessment else {}
            ),
            'source_count_drifts': (
                safety_assessment.source_count_drifts if safety_assessment else {}
            ),
        }

        print(
            f'[INFO] Notice hash: {self._short_hash(notice_hash)} '
            f'({"changed" if notice_changed else "unchanged"})'
        )
        if catalog_hash is None:
            print('[INFO] Catalog hash: unavailable (fallback to notice-only)')
        else:
            print(
                f'[INFO] Catalog hash: {self._short_hash(catalog_hash)} '
                f'({"changed" if catalog_changed else "unchanged"}) '
                f'/ products={catalog_count}'
            )
        if min_from_date:
            print(f'[INFO] Min from_date: {min_from_date}')
        print(f'[INFO] Check reason: {reason}')
        print(f'[INFO] Cocodalin update date: {source_update_date or "unavailable"}')
        print(
            'CHECK_RESULT '
            f'reason={reason} '
            f'should_crawl={"true" if should_crawl else "false"} '
            f'source_update_date={source_update_date or "unknown"} '
            f'notice_changed={"true" if notice_changed else "false"} '
            f'catalog_changed={"true" if catalog_changed else "false"} '
            f'sale_rotation_due={"true" if sale_rotation_due else "false"} '
            f'safety_blocked={"true" if safety_blocked else "false"} '
            f'notice_hash={self._short_hash(notice_hash)} '
            f'catalog_hash={self._short_hash(catalog_hash)} '
            f'catalog_count={catalog_count if catalog_count is not None else "unknown"}'
        )

        if should_crawl:
            print('[INFO] Update detected')
        elif safety_blocked:
            print('[INFO] Update detected but blocked by catalog safety')
        else:
            print('[INFO] No updates detected')
        return should_crawl, notice_hash

    def fetch_categories(self) -> List[Dict]:
        """카테고리 목록 조회"""
        print('[INFO] Fetching categories...')
        categories = self._request('categories')
        if categories:
            print(f'[INFO] Found {len(categories)} categories')
        return categories or []

    def fetch_products_by_category(self, category_id: int) -> List[Dict]:
        """카테고리별 상품 조회"""
        return self._request('products_by_category', category_id=category_id) or []

    def fetch_all_products(self, categories: List[Dict]) -> List[Dict]:
        """모든 카테고리의 상품 조회"""
        print('[INFO] Fetching all products...')
        all_products = []

        for cat in categories:
            products = self.fetch_products_by_category(cat['category_id'])
            print(f'       - {cat["category_name"]}: {len(products)} products')
            all_products.extend(products)

        # 중복 제거
        seen = set()
        unique = []
        for p in all_products:
            if p['product_id'] not in seen:
                seen.add(p['product_id'])
                unique.append(p)

        print(f'[INFO] Total unique products: {len(unique)}')
        return unique

    def fetch_popular(self) -> List[Dict]:
        """인기 상품 조회"""
        return self._request('popular') or []
