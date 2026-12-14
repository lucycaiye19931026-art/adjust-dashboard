"""Standalone Flask entrypoint for a separate Render Web Service.
Usage: gunicorn tiktok_service:app --workers 1 --threads 2 --timeout 120
Example: curl -fsS http://localhost:8000/healthz
Configure TT_ACCESS_TOKEN and a separate TT_AUDIT_API_KEY as Render secrets.
"""
import hmac
import os
from flask import Flask, jsonify, request
from tt_readonly import register

app = Flask(__name__)


def require_key():
    expected = os.getenv('TT_AUDIT_API_KEY', '')
    provided = request.headers.get('X-API-Key', '')
    if not expected or not provided:
        return jsonify(ok=False, error='unauthorized'), 401
    if not hmac.compare_digest(expected.encode('utf-8'), provided.encode('utf-8')):
        return jsonify(ok=False, error='forbidden'), 403
    if request.args.get('side') not in ('android', 'ios'):
        return jsonify(ok=False, error='query one side at a time: android or ios'), 400
    return None


@app.get('/healthz')
def healthz():
    return jsonify(ok=True, service='tiktok-readonly')


register(app, require_api_key=require_key)
