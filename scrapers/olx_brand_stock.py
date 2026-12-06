"""Brand stock: the car brand list and one "N oglasa" total per brand from OLX's public light API.

Two GET shapes only (validated on 6 Dec 2026, see docs/MARKET_PANEL.md "Brand stock overview"):

    GET https://api.olx.ba/categories/18/brands                                 -> {"data": [{id, name, slug}, ...]}
    GET https://api.olx.ba/search?category_id=18&brand=<id>&brands=<id>&per_page=1 -> {"meta": {"total": N, ...}}

`meta.total` is the live count of active ads for the brand filter. It matches what the site shows for the
same filter (VW Golf 3,825 here vs 3,817 on the site a few hours earlier). The "Automobili 47,791"
counter in the response's `aggregations` is a static, cached figure and is not used.

This module only parses and fetches. Spacing, budgets and the 24 h pause live in database/brand_stock.py and
run_brand_stock.py. A refusal (403/429/challenge) raises WebsiteBlocked, the same exception the website
collector uses, so the pause behaves identically.
"""
import json
import re

import requests

from config.settings import USER_AGENTS
from scrapers.olx_website_collector import WebsiteBlocked, WebsiteReadError

CATEGORY_ID = 18
API = 'https://api.olx.ba'
BRAND_LIST_URL = f'{API}/categories/{CATEGORY_ID}/brands'
# A brand list shorter than this is not the list (the real one has 137); fall back to the cached file.
MIN_BRANDS = 20
CHALLENGE = re.compile(r'captcha|challenge|verify you are human|checking your browser|access denied|too many requests',
                       re.IGNORECASE)


class BrandPayloadError(WebsiteReadError):
    """The response was readable but not the expected shape. Never retried, counts as one failure."""


def brand_total_url(brand_id):
    brand_id = int(brand_id)
    if brand_id <= 0:
        raise ValueError('Invalid brand id')
    return f'{API}/search?category_id={CATEGORY_ID}&brand={brand_id}&brands={brand_id}&per_page=1'


def _clean_name(value):
    return ' '.join(str(value or '').split())


def parse_brand_list(payload):
    """[{'id', 'name', 'slug'}] in the API's order. Duplicates and malformed entries are dropped."""
    data = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise BrandPayloadError('Brand list response has no data list')
    brands, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            continue
        brand_id, name = item.get('id'), _clean_name(item.get('name'))
        if isinstance(brand_id, bool) or not isinstance(brand_id, int) or brand_id <= 0 or not name or brand_id in seen:
            continue
        seen.add(brand_id)
        brands.append({'id': brand_id, 'name': name[:200], 'slug': str(item.get('slug') or '')[:200]})
    if len(brands) < MIN_BRANDS:
        raise BrandPayloadError(f'Brand list has only {len(brands)} usable brands')
    return brands


def parse_total(payload):
    """`meta.total` as a non-negative int. Strings, floats, booleans and a wrong category are rejected."""
    meta = payload.get('meta') if isinstance(payload, dict) else None
    total = meta.get('total') if isinstance(meta, dict) else None
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise BrandPayloadError('Search response has no valid meta.total')
    selected = meta.get('selected_category')
    if selected is not None and selected != CATEGORY_ID:
        raise BrandPayloadError('Search response is not for the car category')
    return total


class BrandApiClient:
    """Plain GETs with the same headers as the existing API collector. One attempt per call, no retries."""

    def __init__(self, session=None):
        self.session = session or requests.Session()

    def get_json(self, url):
        try:
            response = self.session.get(url, headers={'Accept': 'application/json', 'User-Agent': USER_AGENTS[0]},
                                        timeout=(5, 20))
        except requests.RequestException as exc:
            raise WebsiteReadError(f'Request failed: {type(exc).__name__}') from exc
        if response.status_code in (403, 429):
            raise WebsiteBlocked(f'OLX refused the request (HTTP {response.status_code})')
        if response.status_code != 200:
            raise WebsiteReadError(f'Unexpected HTTP {response.status_code}')
        try:
            return response.json()
        except (ValueError, json.JSONDecodeError):
            # A 200 that is not JSON is most likely an interstitial; treat a challenge page as a refusal.
            if CHALLENGE.search((response.text or '')[:4000]):
                raise WebsiteBlocked('OLX returned a challenge page') from None
            raise BrandPayloadError('Response is not JSON') from None

    def brand_list(self):
        return parse_brand_list(self.get_json(BRAND_LIST_URL))

    def brand_total(self, brand_id):
        return parse_total(self.get_json(brand_total_url(brand_id)))
