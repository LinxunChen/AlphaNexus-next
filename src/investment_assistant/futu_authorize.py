"""Human OAuth confirmation, PKCE loopback, and app-owned Keychain persistence."""

import base64
import hashlib
import hmac
import secrets
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from .credential_store import KeychainGrant
from .futu_client import HOST, request_json, validate_token


def authorize():
    store = KeychainGrant()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    event = threading.Event()
    received: dict = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # Authorization codes must never enter access logs.

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path == "/health":
                body = b"waiting_for_user"
                self.send_response(200)
            elif (url.path != "/callback" or len(query.get("state", [])) != 1
                  or not hmac.compare_digest(query["state"][0], state)):
                body = b"invalid_state"
                self.send_response(400)
            elif event.is_set():
                body = b"callback_already_received"
                self.send_response(409)
            else:
                received["code"] = query.get("code", [None])[0]
                received["error"] = bool(query.get("error"))
                body = "已收到授权，请返回Codex。".encode()
                self.send_response(200)
                event.set()
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Callback)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    redirect = f"http://127.0.0.1:{server.server_port}/callback"
    try:
        registration = request_json("/oauth2/register", {"redirect_uris": [redirect],
            "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "client_name": "AlphaNexus daily BRK PB", "scope": "quote:read"})
        client_id = registration["client_id"]
        registration = None
        url = HOST + "/oauth2/authorize/confirm?" + urlencode({"client_id": client_id,
            "redirect_uri": redirect, "response_type": "code", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "scope": "quote:read"})
        print("AUTHORIZATION_URL " + url, flush=True)
        print(f"CALLBACK_HEALTH http://127.0.0.1:{server.server_port}/health", flush=True)
        event.wait()  # Human confirmation has no automatic expiry.
        if received.get("error") or not received.get("code"):
            raise RuntimeError("富途未完成行情授权")
        grant = request_json("/oauth2/token", {"grant_type": "authorization_code", "code": received["code"],
            "client_id": client_id, "redirect_uri": redirect, "code_verifier": verifier}, form=True)
        received.clear()
        try:
            validate_token(grant)
            if not isinstance(grant.get("refresh_token"), str) or not grant["refresh_token"]:
                raise RuntimeError("富途未提供可续期授权")
            store.save({"client_id": client_id, "refresh_token": grant["refresh_token"]})
        except Exception:
            if isinstance(grant, dict) and isinstance(grant.get("access_token"), str):
                try:
                    request_json("/oauth2/revoke", {"token": grant["access_token"], "client_id": client_id}, form=True)
                except Exception:
                    pass
            raise
        grant = None
        print("AUTHORIZATION_COMPLETE: quote read renewal grant saved in app-owned Keychain", flush=True)
    except Exception:
        # Never print provider payloads, callback URLs, exception text or secrets.
        print("AUTHORIZATION_FAILED: 请检查富途授权页及本机钥匙串状态", flush=True)
        raise SystemExit(1) from None
    finally:
        received.clear()
        server.shutdown()
        server.server_close()
