"""TikTok read-only audit for the existing Flask service.

Usage: in app.py, before the __main__ block:
    from tt_readonly import register
    register(app, require_api_key=_require_api_key)
Configuration: optionally pass the existing advertiser IDs explicitly to register;
otherwise it uses the two confirmed Pesoloan IDs below. The TikTok token is read
from the existing Render TT_ACCESS_TOKEN environment variable, never logged.
Example (after registration, using the existing key from your environment):
    curl -fsS -H "X-API-Key: $DASHBOARD_API_KEY" 'http://127.0.0.1:5000/internal/media/tiktok-audit?date=2026-12-13'
The date is interpreted in each advertiser's TikTok reporting time zone.
Current budgets are informational, never used as historical budgets.
"""
import os
from datetime import date
from decimal import Decimal, InvalidOperation

import requests
from flask import jsonify, request

BASE = 'https://business-api.tiktok.com/open_api/v1.3'
ANDROID_ID = '7358007483270692880'
IOS_ID = '7358007484973563921'


class AuditError(Exception):
    """Safe provider error; contains no credentials or raw payload."""


def _id(value):
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return value
    raise AuditError('missing_or_invalid_id')


def _money(value):
    if value is None or value == '':
        return None
    try:
        n = Decimal(str(value))
    except InvalidOperation:
        raise AuditError('invalid_amount') from None
    if not n.is_finite() or n < 0:
        raise AuditError('invalid_amount')
    return format(n, 'f')


def _get(http, token, endpoint, params):
    try:
        r = http.get(f'{BASE}/{endpoint}/', params=params,
                     headers={'Access-Token': token}, timeout=(4, 12),
                     allow_redirects=False)
        if r.status_code != 200:
            raise AuditError(f'{endpoint}:http_{r.status_code}')
        payload = r.json()
    except (requests.RequestException, ValueError):
        raise AuditError(f'{endpoint}:transport_or_json_error') from None
    if not isinstance(payload, dict):
        raise AuditError(f'{endpoint}:invalid_response')
    code = payload.get('code')
    if code != 0:
        suffix = str(code) if type(code) is int else 'unknown'
        raise AuditError(f'{endpoint}:provider_{suffix}')
    data = payload.get('data')
    if not isinstance(data, dict):
        raise AuditError(f'{endpoint}:missing_data')
    return data


def _pages(http, token, endpoint, params):
    for page in range(1, 21):
        data = _get(http, token, endpoint, {**params, 'page': page, 'page_size': 100})
        rows = data.get('list')
        info = data.get('page_info') or {}
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise AuditError(f'{endpoint}:missing_rows')
        total = info.get('total_page') if isinstance(info, dict) else None
        if type(total) is not int or total < 0 or (total < page and (page != 1 or rows)):
            raise AuditError(f'{endpoint}:unverified_pagination')
        yield from rows
        if page >= total:
            return
    raise AuditError(f'{endpoint}:pagination_limit')


def audit_account(http, token, advertiser_id, report_date):
    account = {'advertiser_id': _id(advertiser_id)}
    meta = _get(http, token, 'advertiser/info', {
        'advertiser_ids': f'["{account["advertiser_id"]}"]',
        'fields': '["advertiser_id","currency","timezone"]'})
    info = next((v for v in meta.get('list', [])
                 if isinstance(v, dict) and str(v.get('advertiser_id')) == advertiser_id), None)
    if not info:
        raise AuditError('advertiser/info:advertiser_not_returned')
    campaigns = {}
    for row in _pages(http, token, 'campaign/get', account):
        cid = _id(row.get('campaign_id'))
        if cid in campaigns:
            raise AuditError('duplicate_campaign_id')
        campaigns[cid] = {'campaign_id': cid, 'campaign_name': row.get('campaign_name'),
                          'current_budget': _money(row.get('budget')),
                          'current_budget_mode': row.get('budget_mode'),
                          'report_day_budget': None, 'budget_history_verified': False,
                          'spend': None, 'ad_groups': []}
    for row in _pages(http, token, 'report/integrated/get', {
        **account, 'service_type': 'AUCTION', 'report_type': 'BASIC',
        'data_level': 'AUCTION_CAMPAIGN', 'dimensions': '["campaign_id"]',
        'metrics': '["spend"]', 'start_date': report_date, 'end_date': report_date,
        'query_lifetime': 'false'}):
        cid = _id((row.get('dimensions') or {}).get('campaign_id'))
        if cid not in campaigns:
            campaigns[cid] = {'campaign_id': cid, 'campaign_name': None,
                              'current_budget': None, 'current_budget_mode': None,
                              'report_day_budget': None, 'budget_history_verified': False,
                              'spend': None, 'ad_groups': []}
        if campaigns[cid]['spend'] is not None:
            raise AuditError('duplicate_spend_row')
        campaigns[cid]['spend'] = _money((row.get('metrics') or {}).get('spend'))
    seen = set()
    for row in _pages(http, token, 'adgroup/get', account):
        cid, aid = _id(row.get('campaign_id')), _id(row.get('adgroup_id'))
        if aid in seen:
            raise AuditError('duplicate_ad_group_id')
        seen.add(aid)
        if cid in campaigns:
            campaigns[cid]['ad_groups'].append({
                'ad_group_id': aid, 'ad_group_name': row.get('adgroup_name'),
                'current_budget': _money(row.get('budget')),
                'current_budget_mode': row.get('budget_mode')})
    return {'account_id': advertiser_id, 'currency': info.get('currency'),
            'reporting_timezone': info.get('timezone'), 'report_date': report_date,
            'campaigns': list(campaigns.values()), 'ok': True}


def register(app, *, require_api_key, android_id=ANDROID_ID, ios_id=IOS_ID):
    """Register one GET route with the existing authentication guard."""
    @app.get('/internal/media/tiktok-audit')
    def internal_tiktok_audit():
        auth = require_api_key()
        if auth is not None:
            return auth
        raw = request.args.get('date', '')
        try:
            if raw != date.fromisoformat(raw).isoformat():
                raise ValueError
        except ValueError:
            return jsonify(ok=False, error='date must be YYYY-MM-DD'), 400
        side = request.args.get('side')
        if side not in (None, 'android', 'ios'):
            return jsonify(ok=False, error='side must be android or ios'), 400
        token = os.getenv('TT_ACCESS_TOKEN')
        if not token:
            return jsonify(ok=False, error='tiktok_not_configured'), 503
        result = {}
        with requests.Session() as http:
            for name, aid in (('android', android_id), ('ios', ios_id)):
                if side and side != name:
                    continue
                try:
                    result[name] = audit_account(http, token, aid, raw)
                except AuditError as exc:
                    result[name] = {'account_id': aid, 'ok': False, 'error': str(exc)}
        ok = all(v['ok'] for v in result.values())
        return jsonify(ok=ok, accounts=result), (200 if ok else 502)
