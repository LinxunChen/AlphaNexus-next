"""Stop replaying a rejected grant; a different authorized grant unlocks it."""
import hashlib
import json
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .source_errors import SourceReadError

LOCK = RLock()
DEFAULT_PATH = Path(__file__).resolve().parents[2] / 'data/provider-cache/futu-auth-health.json'


def refresh(grant, operation, path):
    identity = hashlib.sha256(json.dumps(grant, sort_keys=True).encode()).hexdigest()
    saved = {}
    if path is not None:
        path = Path(path)
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            pass
    if saved.get('grant_sha256') == identity:
        raise SourceReadError({**saved['failure'], 'retryable': False, 'blocked_until_reauthorized': True})
    try:
        return operation()
    except SourceReadError as exc:
        if path is not None and exc.evidence.get('stage') == 'oauth_refresh' and exc.evidence.get('provider_code') in {'invalid_grant', 'invalid_client', 'unauthorized_client'}:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
            temporary.write_text(json.dumps({'grant_sha256': identity, 'failure': exc.evidence}))
            temporary.replace(path)
        raise
