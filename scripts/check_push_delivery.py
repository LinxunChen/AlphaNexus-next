"""Read existing PushPlus delivery results. Never sends or edits notification state."""
import argparse
import json
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root/'src'))
    from investment_assistant.quality_notify import PushPlus
    from investment_assistant.notification_receipts import receipt_view
    from investment_assistant.notification_store import state

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=root/'data/runtime.sqlite')
    parser.add_argument('--secrets-file', type=Path)
    parser.add_argument('--limit', type=int, choices=range(1, 21), default=5)
    parser.add_argument('--message-id', help='只核对该条已尝试的消息')
    args = parser.parse_args()
    credential = args.secrets_file
    if credential is None:
        settings_path = root/'data/runtime-settings.json'
        try:
            reference = json.loads(settings_path.read_text())['lixinger_secrets_file']
            credential = Path(reference).expanduser()
            if not credential.is_absolute():
                credential = settings_path.parent/credential
        except (OSError, ValueError, TypeError, KeyError):
            credential = None
    sql = """SELECT id,day,status,attempts,receipt,json_extract(payload,'$.title') AS title FROM messages
             WHERE status IN ('accepted','ambiguous','sending') AND id NOT LIKE 'legacy:%'"""
    params = []
    if args.message_id:
        sql += ' AND id=?'
        params.append(args.message_id)
    with state(args.db, readonly=True) as conn:
        rows = conn.execute(sql+' ORDER BY rowid DESC LIMIT ?', [*params, args.limit]).fetchall()
    reader = PushPlus(credential) if credential else None
    results = []
    for row in rows:
        receipt = json.loads(row['receipt'] or '{}')
        view = receipt_view(row['status'], receipt, row['attempts'])
        if not view['serial']:
            outcome = {'reason': 'no_message_serial', 'channel_status': 'unknown'}
        elif reader:
            outcome = reader.delivery_status(view['serial'])
            if outcome['channel_status'] != 'unknown':
                view = receipt_view(row['status'], receipt, row['attempts'], channel_result=outcome['channel_status'])
        else:
            outcome = {'reason': 'credential_reference_unavailable', 'channel_status': 'unknown'}
        trace = {k: receipt[k] for k in ('acceptance', 'send_started_at', 'stage', 'reason', 'elapsed_ms',
                                         'request_state', 'connect_attempts', 'first_connect_reason', 'first_connect_ms',
                                         'connect_ms', 'write_ms', 'wait_headers_ms', 'response_timeout_seconds',
                                         'http_status', 'code', 'send_finished_at') if k in receipt}
        results.append({'message_id': row['id'], 'day': row['day'], 'title': row['title'], 'status': row['status'],
                        'attempts': row['attempts'], 'original_attempt': trace, **view, 'query': outcome})
    print(json.dumps({'read_only': True, 'messages_sent': 0, 'results': results}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
