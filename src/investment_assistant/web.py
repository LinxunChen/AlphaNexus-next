"""Loopback persisted reads plus an explicit, same-origin display-refresh queue."""

import gzip
import json
import sqlite3
from datetime import UTC, datetime
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

from .display_refresh import enqueue_refresh, refresh_status
from .overview import read_overview, read_report_overview
from .presentation import render_audit_details, render_data_sources, render_product
from .product import read_asset_page, read_product, read_records
from .quality_commands import command_status, enqueue_command
from .quality_store import read_quality
from .runtime import read_runtime
from .storage import connection

STATIC = Path(__file__).parent / "static"
ASSETS = {
    f"/static/product.{suffix}": (STATIC / f"product.{suffix}", mime)
    for suffix, mime in [("css", "text/css"), ("js", "text/javascript")]
}
ASSETS['/static/refined.css'] = (STATIC / 'refined.css', 'text/css')


for suffix, mime in [('css','text/css'),('js','text/javascript')]:
    name = f'factor-library.{suffix}'
    ASSETS['/static/'+name] = (STATIC/name, mime)


def _accepts_gzip(header):
    for item in header.lower().split(','):
        coding, *options = item.strip().split(';')
        if coding != 'gzip':
            continue
        try:
            quality = next((float(p.split('=', 1)[1]) for p in options if p.strip().startswith('q=')), 1.0)
        except ValueError:
            return False
        return 0 < quality <= 1
    return False


def create_server(db_path: Path, *, host: str = "127.0.0.1", port: int = 8767, as_of: datetime | None = None,
                  preview: bool = False):
    if host != "127.0.0.1" or port in (8808, 8766):
        raise ValueError("use independent loopback port; old service ports are forbidden")
    from .storage import restore_scope

    if restore_scope(db_path):
        raise ValueError("recovery databases cannot serve Web requests")
    db_path = Path(db_path).resolve(strict=True)

    from .web_read_cache import WebReadCache
    read_cache = WebReadCache()
    overview_cache = WebReadCache()
    evidence_cache = WebReadCache()
    # Stable page lanes avoid both lock coupling and a second cold cache on
    # concurrent navigation. Full archives keep their independent bounded lane.
    navigation_cache = None

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            route = urlsplit(self.path).path
            if route in {'/', '/api/product', '/api/health', '/api/data', '/api/records', '/data-details', '/asset-details', '/issue-details', '/api/quality'}:
                # Full API/archive reads must not hold the interactive lock.
                # Each lane still owns snapshot-pinned, query-only connections.
                query = parse_qs(urlsplit(self.path).query)
                overview = (route == '/' and query.get('tab') == ['data']) or (route == '/api/data' and query.get('view') == ['summary'])
                if overview:
                    request_cache = evidence_cache if query.get('report') else overview_cache
                else:
                    request_cache = read_cache if route == '/' else evidence_cache
                with request_cache.scope() as current_cache:
                    self.navigation_cache = current_cache
                    self.read_GET()
            else:
                self.read_GET()

        def read_GET(self):
            parsed = urlsplit(self.path)
            route = parsed.path
            query = parse_qs(parsed.query)
            if route in {'/api/factor-library', '/factor-library', '/factor-review'}:
                from .factor_web import response
                try:
                    status, body, mime = response(db_path, route, query, as_of or datetime.now(UTC))
                except ValueError:
                    status, body, mime = 400, b'{"error":"invalid_factor_request"}', 'application/json'
                except (OSError, sqlite3.Error, KeyError, RuntimeError):
                    status, body, mime = 503, b'{"error":"factor_evidence_unavailable"}', 'application/json'
                self.respond(status, body, mime)
                return
            if route == '/api/ai-observation':
                from .ai_observation_view import read_ai_observation, valid_session
                from .asset_catalog import ASSETS as instruments
                from .market_clock import timing
                symbol, day = query.get('asset', [''])[0], query.get('date', [None])[0]
                identity = next((item for item in instruments if item['symbol'] == symbol), None)
                if identity is None or (day is not None and not valid_session(day)):
                    self.respond(400, b'{"error":"invalid_asset_or_date"}', 'application/json')
                    return
                now = as_of or datetime.now(UTC)
                try:
                    market = timing(now, identity['market'])
                    if identity['market'] == 'US':
                        from .us_dashboard import navigation_clocks
                        market = navigation_clocks(db_path, now, market, symbols=(symbol,)).get(symbol, market)
                    target = market.get('expected_session')
                except ValueError:
                    target = None
                view = read_ai_observation(db_path, symbol, target, selected_date=day, as_of=now)
                self.respond(200, json.dumps(view, ensure_ascii=False).encode(), 'application/json')
                return
            if route == '/issue-details':
                try:
                    at = datetime.fromisoformat(query.get('at', [''])[0])
                    if at.tzinfo is None:
                        raise ValueError('timezone required')
                    snapshot = read_overview(db_path, at, report_id=query.get('run_id', [None])[0])
                    overview = snapshot['data_overview']
                    if (overview['daily_health'].get('run_id') or '') != query.get('run_id', [''])[0]:
                        self.respond(409, b'Report identity mismatch', 'text/plain')
                        return
                    group = next((g for g in overview['issue_groups'] if g['id'] == query.get('group', [''])[0]), None)
                    if group is None:
                        self.respond(404, b'Unknown issue group', 'text/plain')
                        return
                    from .issue_group_presentation import _details
                    # Return only the disclosure body; the original summary and
                    # open/closed state stay owned by the existing lazy loader.
                    body = _details(group, query.get('run_id', [''])[0] or None, False)
                    body = body.split('</summary>', 1)[1].rsplit('</details>', 1)[0]
                    self.respond(200, body.encode(), 'text/html')
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    self.respond(503, b'Evidence read failed', 'text/plain')
                return
            if route in {'/data-details', '/asset-details'}:
                try:
                    now = as_of or datetime.now(UTC)
                    if route == '/data-details':
                        with connection(db_path, readonly=True) as conn:
                            quality = read_quality(conn, now, run_id=query.get('run_id', [None])[0])
                            from .notification_store import read_status
                            quality['market_notifications'] = read_status(db_path)
                            from .score_notifications import read_notifications
                            quality['score_notifications'] = read_notifications(conn)
                            from .observation_models import registered_symbols
                            from .x0599_runtime import model_path
                            for symbol in registered_symbols(db_path):
                                companion = model_path(db_path,symbol)
                                if companion.exists():
                                    with connection(companion, readonly=True) as child:
                                        quality['score_notifications'] += read_notifications(child)
                            report = quality.get('latest')
                            if query.get('run_id') and report is None:
                                self.respond(404, b'Unknown report', 'text/plain')
                                return
                            if query.get('snapshot') and (report or {}).get('snapshot_sha256') != query['snapshot'][0]:
                                self.respond(409, b'Report identity mismatch', 'text/plain')
                                return
                            body = render_audit_details(quality, read_runtime(conn, now, include_payloads=False))
                    else:
                        body = render_data_sources(read_product(db_path, now, include_evidence=False, include_overview=False)['data_overview'])
                    self.respond(200, body.encode(), 'text/html')
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    self.respond(503, b'Evidence read failed', 'text/plain')
                return
            if route == '/api/notifications':
                from .notification_store import read_status
                value = read_status(db_path)
                self.respond(200, json.dumps(value, ensure_ascii=False).encode(), 'application/json')
                return
            if route == '/api/inspection-status':
                run_id = query.get('run_id', [''])[0]
                if not run_id or len(run_id) > 128:
                    self.respond(400, b'{"error":"invalid_run_id"}', 'application/json')
                    return
                with connection(db_path, readonly=True) as conn:
                    run = conn.execute("SELECT status FROM runs WHERE id=? AND mode IN ('quality_light','quality_deep')",
                                       (run_id,)).fetchone()
                self.respond(200, json.dumps({'status': run[0] if run else 'missing'}).encode(), 'application/json')
                return
            if route == '/api/quality-commands':
                value = command_status(db_path, as_of or datetime.now(UTC))
                self.respond(200, json.dumps(value, ensure_ascii=False).encode(), 'application/json')
                return
            if route == '/api/quality':
                query = parse_qs(parsed.query)
                with connection(db_path, readonly=True) as conn:
                    value = read_quality(conn, as_of or datetime.now(UTC), run_id=query.get('run_id', [None])[0])
                from .notification_store import read_status
                value['market_notifications'] = read_status(db_path)
                self.respond(200 if value['latest'] else 404, json.dumps(value, ensure_ascii=False).encode(), 'application/json')
                return
            if route == "/api/display-refresh":
                try:
                    keys = parse_qs(parsed.query).get("keys", [""])[0].split(",")
                    value = refresh_status(db_path, keys, as_of or datetime.now(UTC))
                    self.respond(200, json.dumps(value, ensure_ascii=False).encode(), "application/json")
                except ValueError:
                    self.respond(400, b'{"error":"invalid_display_key"}', "application/json")
                return
            if route in ASSETS:
                path, mime = ASSETS[route]
                body = path.read_bytes()
                version = sha256(body).hexdigest()
                etag = '"' + version + '"'
                cache_control = 'public, max-age=31536000, immutable' if query.get('v') == [version[:16]] else 'no-cache'
                if self.headers.get('If-None-Match') == etag:
                    self.respond(304, b'', mime, cache_control=cache_control, etag=etag)
                else:
                    self.respond(200, body, mime, cache_control=cache_control, etag=etag)
                return
            if route not in {"/", "/api/product", "/api/health", "/api/data", "/api/records"}:
                self.send_error(404)
                return
            try:
                if preview and route == "/api/records":
                    value = {"status": "unavailable", "reason": "预览版不提供原始记录和账户明细"}
                elif route == "/api/records":
                    value = read_records(db_path, query.get("asset", ["QQQM"])[0], reference=query.get('reference') == ['1'])
                else:
                    lightweight = (route == '/' and query.get('tab') == ['data'] and not query.get('report') and not query.get('details')) or (route == '/api/data' and query.get('view') == ['summary'])
                    now = as_of or datetime.now(UTC)
                    if route == '/' and query.get('tab') == ['data'] and query.get('report'):
                        archive = read_report_overview(db_path, now, query['report'][0])
                        if archive is None:
                            self.send_error(404, "Unknown inspection report")
                            return
                        product = archive
                    elif lightweight:
                        product = read_overview(db_path, now, include_timeline=False)
                    elif route == '/' and query.get('tab', ['assistant']) == ['assistant']:
                        product = read_asset_page(db_path, now, query.get('asset', ['QQQM'])[0],
                                                  friction=query.get('friction', ['0'])[0],
                                                  navigation_cache=getattr(self, 'navigation_cache', navigation_cache),
                                                  ai_day=query.get('ai_day', [None])[0],
                                                  evidence_scope=query.get('evidence', ['current'])[0])
                    else:
                        product = read_product(db_path, now, include_evidence=route != '/' or bool(query.get('report') or query.get('details')),
                                               include_ai=route == '/api/product')
                    value = {} if route == '/' else (
                        product["health"]
                        if route == "/api/health"
                        else product["data_overview"]
                        if route == "/api/data"
                        else product
                    )
                if route == "/":
                    query = parse_qs(parsed.query)
                    if query.get('incident'):
                        from .alert_policy import incident_anchor, read_notification_snapshot, visible_groups
                        overview = product.get('data_overview', {})
                        anchor = query['incident'][0]
                        if not any(incident_anchor(g) == anchor for g in visible_groups(overview.get('issue_groups', []))):
                            product = {**product, 'data_overview': {**overview,
                                'daily_health': {**overview.get('daily_health', {}),
                                    'requested_incident': read_notification_snapshot(db_path, anchor)}}}
                    body = render_product(
                        product, query.get("tab", ["assistant"])[0], query.get("asset", ["QQQM"])[0],
                        tracking_view=query.get("tracking_view", ["QQQM"])[0], window=query.get("range", ["all"])[0], friction=query.get("friction", ["0"])[0]
                    ).encode()
                    mime = "text/html"
                else:
                    body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
                    mime = "application/json"
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                self.respond(503, b'{"status":"unavailable","reason":"product_read_failed"}', "application/json")
                return
            self.respond(200, body, mime)

        def do_POST(self):
            route = urlsplit(self.path).path
            if preview or route not in {"/api/display-refresh", "/api/quality-commands"}:
                self.respond(405, b'{"error":"read_only"}', "application/json")
                return
            expected = f"127.0.0.1:{cast(ThreadingHTTPServer, self.server).server_port}"
            if self.headers.get("Host") != expected or self.headers.get("Origin") != f"http://{expected}":
                self.respond(403, b'{"error":"same_origin_required"}', "application/json")
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048 or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    raise ValueError("invalid request body")
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError("invalid request")
                if route == '/api/quality-commands':
                    value = enqueue_command(db_path, payload, as_of or datetime.now(UTC))
                else:
                    if set(payload) != {'keys'}:
                        raise ValueError('invalid request')
                    value = enqueue_refresh(db_path, payload['keys'], as_of or datetime.now(UTC))
                self.respond(202, json.dumps(value, ensure_ascii=False).encode(), "application/json")
            except (ValueError, TypeError):
                self.respond(400, b'{"error":"invalid_refresh_request"}', "application/json")
            except OSError:
                self.respond(503, b'{"error":"refresh_queue_unavailable"}', "application/json")

        def do_PUT(self):
            self.respond(405, b'{"error":"read_only"}', "application/json")

        do_PATCH = do_DELETE = do_PUT

        def respond(self, status, body, mime, *, cache_control="no-store", etag=None):
            compressible = status == 200 and mime in {'text/html', 'application/json'} and len(body) >= 2048
            encoded = compressible and _accepts_gzip(self.headers.get('Accept-Encoding', ''))
            if encoded:
                body = gzip.compress(body, compresslevel=1, mtime=0)
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            if compressible:
                self.send_header('Vary', 'Accept-Encoding')
            if encoded:
                self.send_header('Content-Encoding', 'gzip')
            if status != 304:
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            if etag is not None:
                self.send_header('ETag', etag)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            if status == 405:
                self.send_header("Allow", "GET")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # A newer tab/fee selection can cancel this read normally.
                return

        def log_message(self, _format, *args):
            pass

    class Server(ThreadingHTTPServer):
        def server_close(self):
            super().server_close()
            read_cache.close()
            overview_cache.close()
            evidence_cache.close()

    return Server((host, port), Handler)



def serve_main():
    """Web-only entry uses the same CLI contract without importing collectors."""
    from .cli_parser import build_parser
    parser = build_parser()
    args = parser.parse_args()
    if args.command != 'serve':
        parser.error('web entry requires serve')
    server = create_server(args.db, port=args.port)
    print(f'product http://127.0.0.1:{server.server_port}', flush=True)
    from .personal_services import announce
    lease = None
    try:
        lease = announce(args.db, "web", port=server.server_port)
        server.serve_forever()
    finally:
        server.server_close()
        if lease is not None:
            lease.close()
