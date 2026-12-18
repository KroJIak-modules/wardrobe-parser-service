from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

from app.adapters.contracts import StrategyContext
from app.services.run_logger import RunLogger
from app.strategies.http_access import raise_for_access_failure, raise_if_html_access_blocked


class GrailedAlgoliaJsonLdStrategy:
    name = 'grailed_algolia_jsonld'
    _ua = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'
    _page_retry_backoff_sec = (0.25, 0.75, 1.5)
    _request_headers = {
        'User-Agent': _ua,
        # Grailed intermittently breaks compressed responses mid-stream; plain transfer is more stable here.
        'Accept-Encoding': 'identity',
        'Connection': 'close',
    }

    def run(self, context: StrategyContext) -> list[dict]:
        logger = RunLogger(context.run_id)
        if context.cancelled():
            return []
        base_url = context.source.source_url.rstrip('/')
        timeout = int((context.source.source_config.get('timeouts') or {}).get('product_sec', 20))
        search_text = str((context.source.source_config.get('grailed') or {}).get('search_text') or 'leather jacket').strip()

        logger.strategy_event('progress', self.name, stage='discover_start', base_url=base_url, search_text=search_text)
        item_urls = self._candidate_urls_or_discover(context, base_url, search_text, timeout, logger)
        logger.strategy_event('progress', self.name, stage='discover_done', discovered=len(item_urls))

        workers = int(context.source.source_config.get('grailed_algolia_jsonld_workers') or 1)
        workers = max(1, workers)
        logger.strategy_event('progress', self.name, stage='fetch_start', total=len(item_urls), workers=workers)

        out: list[dict] = []
        total = len(item_urls)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_to_ctx: dict = {}
            for idx, item_url in enumerate(item_urls, start=1):
                if context.cancelled():
                    break
                future = pool.submit(self._fetch_one, item_url, timeout, logger)
                future_to_ctx[future] = (idx, item_url)
            processed = 0
            for future in as_completed(future_to_ctx):
                if context.cancelled():
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
                idx, item_url = future_to_ctx[future]
                processed += 1
                try:
                    out.append(future.result())
                except Exception as exc:
                    context.diagnostics['fetch_skip_reason'] = str(exc)
                    logger.strategy_event('progress', self.name, stage='fetch_skip', index=idx, url=item_url, reason=str(exc))
                logger.strategy_event('progress', self.name, stage='fetch_progress', processed=f'{processed}/{total}', parsed=len(out))

        context.diagnostics.update({'candidate_urls': total, 'mapped_products': len(out), 'workers': workers})
        return out

    def _candidate_urls_or_discover(
        self,
        context: StrategyContext,
        base_url: str,
        search_text: str,
        timeout: int,
        logger: RunLogger,
    ) -> list[str]:
        candidates = [str(x).strip() for x in context.candidate_urls if str(x).strip()]
        if candidates:
            return candidates

        app_id, api_key = self._extract_algolia_creds(base_url, timeout)
        logger.strategy_event('progress', self.name, stage='algolia_creds_ok', app_id=app_id)
        hits = self._query_algolia(app_id, api_key, search_text, timeout)
        logger.strategy_event('progress', self.name, stage='algolia_hits', count=len(hits))

        out: list[str] = []
        seen: set[str] = set()
        for hit in hits:
            item_url = self._hit_to_url(hit, base_url)
            if not item_url or item_url in seen:
                continue
            seen.add(item_url)
            out.append(item_url)
        return out

    def _extract_algolia_creds(self, base_url: str, timeout: int) -> tuple[str, str]:
        html, _ = self._get_text_with_retry(base_url, timeout=timeout, allow_redirects=True)
        next_data_match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, flags=re.S)
        if not next_data_match:
            raise RuntimeError('next_data_not_found')
        payload = json.loads(next_data_match.group(1))

        text = json.dumps(payload)
        app_match = re.search(r'"appId"\s*:\s*"([A-Z0-9]+)"', text)
        key_match = re.search(r'"publicSearchKey"\s*:\s*"([a-z0-9]+)"', text)
        if not app_match or not key_match:
            raise RuntimeError('algolia_creds_not_found')
        return app_match.group(1), key_match.group(1)

    def _query_algolia(self, app_id: str, api_key: str, search_text: str, timeout: int) -> list[dict]:
        url = f'https://{app_id}-dsn.algolia.net/1/indexes/Listing_production/query'
        params = f'query={quote(search_text)}&hitsPerPage=30&page=0'
        response = requests.post(
            url,
            headers={
                'User-Agent': self._ua,
                'X-Algolia-Application-Id': app_id,
                'X-Algolia-API-Key': api_key,
                'Content-Type': 'application/json',
            },
            json={'params': params},
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        hits = payload.get('hits')
        return hits if isinstance(hits, list) else []

    @staticmethod
    def _hit_to_url(hit: dict, base_url: str) -> str:
        if not isinstance(hit, dict):
            return ''
        slug = str(hit.get('slug') or '').strip()
        if slug:
            return urljoin(base_url, f'/listings/{slug}')
        listing_id = hit.get('id')
        if listing_id is None:
            return ''
        return urljoin(base_url, f'/listings/{listing_id}')

    def _fetch_one(self, item_url: str, timeout: int, logger: RunLogger) -> dict:
        html, final_url = self._get_text_with_retry(item_url, timeout=timeout, allow_redirects=True)
        payload = self._extract_product_ld_json(html)
        next_data_images = self._extract_images_from_next_data(html)
        size_hint, color_hint = self._extract_size_color_from_next_data(html)
        gender_hints = self._extract_gender_hints_from_next_data(html)
        if not size_hint or not color_hint:
            title_size, title_color = self._extract_size_color_from_title(str(payload.get('name') or ''))
            size_hint = size_hint or title_size
            color_hint = color_hint or title_color

        title = str(payload.get('name') or '').strip()
        if not title:
            raise RuntimeError('product_title_not_found')
        offers = payload.get('offers') if isinstance(payload.get('offers'), dict) else {}
        currency = str(offers.get('priceCurrency') or '').strip().upper()
        price = offers.get('price')
        if price is None or str(price).strip() == '':
            raise RuntimeError('product_price_not_found')
        availability = str(offers.get('availability') or '').strip().lower()
        available = 'instock' in availability or 'in_stock' in availability
        image_urls = next_data_images or self._to_list_images(payload.get('image'))
        handle = final_url.rstrip('/').split('/')[-1]
        brand = payload.get('brand') if isinstance(payload.get('brand'), dict) else {}
        designer = str(brand.get('name') or '').strip()

        logger.strategy_event('progress', self.name, stage='item_parsed', handle=handle, images=len(image_urls))
        variant = {
            'id': handle,
            'title': self._build_variant_title(size=size_hint, color=color_hint),
            'option1': None,
            'option2': None,
            'option3': None,
            'sku': None,
            'available': bool(available),
            'inventory_quantity': None,
            'price': price,
            'compare_at_price': None,
            'currency_code': currency or None,
        }
        out = {
            # Keep original requested URL for strict probe candidate matching/coverage.
            'url': item_url,
            'handle': handle,
            'title': title,
            'description': payload.get('description'),
            'published_at': self._extract_listing_created_at(html),
            'designer': designer,
            'category': self._extract_product_type(html),
            'price': price,
            'currency': currency or None,
            'image_url': image_urls[0] if image_urls else '',
            'images': image_urls,
            'variants': [variant],
            'tags': [],
        }
        if gender_hints:
            out['source_gender_hints'] = gender_hints
        return out

    @staticmethod
    def _extract_listing_created_at(html: str) -> str | None:
        match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, flags=re.S)
        if not match:
            return None
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            return None
        listing = ((payload.get('props') or {}).get('pageProps') or {}).get('listing')
        if not isinstance(listing, dict):
            return None
        for key in ('created_at', 'createdAt', 'published_at', 'publishedAt'):
            value = str(listing.get(key) or '').strip()
            if value:
                return value
        return None

    def _get_text_with_retry(self, url: str, *, timeout: int, allow_redirects: bool) -> tuple[str, str]:
        last_error: Exception | None = None
        for attempt, backoff_sec in enumerate((0.0, *self._page_retry_backoff_sec), start=1):
            if backoff_sec > 0:
                time.sleep(backoff_sec)
            try:
                response = requests.get(
                    url,
                    timeout=timeout,
                    headers=self._request_headers,
                    allow_redirects=allow_redirects,
                )
                raise_for_access_failure(response)
                text = response.text
                raise_if_html_access_blocked(text)
                return text, response.url
            except requests.RequestException as exc:
                last_error = exc
                if attempt > len(self._page_retry_backoff_sec):
                    break
        if last_error is not None:
            raise last_error
        raise RuntimeError('grailed_request_failed')

    @staticmethod
    def _extract_product_ld_json(html: str) -> dict:
        soup = BeautifulSoup(html, 'html.parser')
        for node in soup.find_all('script', attrs={'type': 'application/ld+json'}):
            text = (node.string or node.get_text() or '').strip()
            if not text:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get('@type') == 'Product':
                return payload
        raise RuntimeError('product_jsonld_not_found')

    @staticmethod
    def _extract_product_type(html: str) -> str | None:
        soup = BeautifulSoup(html, 'html.parser')
        crumbs = [x.get_text(' ', strip=True) for x in soup.select('a[href*="/designers/"]')]
        return crumbs[0] if crumbs else None

    @staticmethod
    def _to_list_images(value: object) -> list[str]:
        if isinstance(value, str) and value.strip():
            return [value.strip()]
        if isinstance(value, list):
            return [str(x).strip() for x in value if str(x).strip()]
        return []

    @staticmethod
    def _extract_images_from_next_data(html: str) -> list[str]:
        match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, flags=re.S)
        if not match:
            return []
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            return []
        listing = (
            (payload.get('props') or {})
            .get('pageProps', {})
            .get('listing', {})
        )
        photos = listing.get('photos') if isinstance(listing, dict) else None
        if not isinstance(photos, list):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for photo in photos:
            if not isinstance(photo, dict):
                continue
            # Grailed stores image URL under `url`; use exact value to avoid quality regressions.
            url = str(photo.get('url') or '').strip()
            if not url or url in seen:
                continue
            seen.add(url)
            out.append(url)
        return out

    @staticmethod
    def _extract_size_color_from_next_data(html: str) -> tuple[str, str]:
        match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, flags=re.S)
        if not match:
            return "", ""
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            return "", ""
        listing = ((payload.get('props') or {}).get('pageProps') or {}).get('listing')
        if not isinstance(listing, dict):
            return "", ""
        size_candidates = [
            "size", "size_label", "sizeLabel", "tagged_size", "taggedSize", "waist_size", "waistSize",
        ]
        color_candidates = [
            "color", "colour", "color_name", "colorName", "colour_name", "colourName",
        ]
        size_text = ""
        color_text = ""
        for key in size_candidates:
            value = str(listing.get(key) or "").strip()
            if value:
                size_text = value
                break
        for key in color_candidates:
            value = str(listing.get(key) or "").strip()
            if value:
                color_text = value
                break
        return size_text, color_text

    @staticmethod
    def _extract_gender_hints_from_next_data(html: str) -> dict:
        match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, flags=re.S)
        if not match:
            return {}
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            return {}
        listing = ((payload.get('props') or {}).get('pageProps') or {}).get('listing')
        if not isinstance(listing, dict):
            return {}
        out: dict[str, str] = {}
        department = str(listing.get('department') or '').strip()
        category_path = str(listing.get('category_path') or '').strip()
        if department:
            out['department'] = department
        if category_path:
            out['category_path'] = category_path
        return out

    @staticmethod
    def _build_variant_title(*, size: str, color: str) -> str:
        size_text = str(size or "").strip()
        color_text = str(color or "").strip()
        if size_text and color_text:
            return f"{size_text} / {color_text}"
        if size_text:
            return size_text
        if color_text:
            return color_text
        return "Default"

    @staticmethod
    def _extract_size_color_from_title(title: str) -> tuple[str, str]:
        text = str(title or "").strip()
        if not text:
            return "", ""
        low = text.lower()
        size_text = ""
        color_text = ""
        size_match = re.search(r'\bsize\s*([a-z0-9\-./]+)\b', low, flags=re.I)
        if size_match:
            size_text = str(size_match.group(1) or "").strip().upper()
        color_candidates = (
            "black", "white", "gray", "grey", "brown", "beige", "red", "blue", "green",
            "pink", "purple", "orange", "yellow", "silver", "gold", "tan", "navy",
        )
        for candidate in color_candidates:
            if re.search(rf'\b{re.escape(candidate)}\b', low):
                color_text = candidate.capitalize()
                break
        return size_text, color_text
