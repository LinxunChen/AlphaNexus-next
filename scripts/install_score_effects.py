"""Install reviewed, frozen holding evidence without touching models or accounts."""
import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
import pandas as pd
from investment_assistant.score_effects import clean, install_archive
from investment_assistant.storage import connection


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--tracking-id', required=True)
    parser.add_argument('--model-definition-id', required=True)
    parser.add_argument('--rows', type=Path, required=True)
    parser.add_argument('--support-plan', type=Path, required=True)
    parser.add_argument('--training-plan', type=Path, help='explicit training_applicable and training_n evidence for fixed scores')
    parser.add_argument('--apply', action='store_true', help='append the immutable evidence archive; default is rollback-only check')
    args = parser.parse_args()
    rows = pd.read_csv(args.rows, float_precision='round_trip')
    standard = ROOT/'research/contracts/score-review-standard-v6.json'
    registration = json.loads(args.support_plan.read_text())
    support = registration['plan']['support'] if 'plan' in registration else registration['support']
    with connection(args.db) as conn:
        conn.execute('BEGIN IMMEDIATE')
        version = conn.execute('SELECT payload FROM tracking_versions WHERE id=?', (args.tracking_id,)).fetchone()
        if not version:
            raise ValueError('tracking version missing')
        meta = json.loads(version['payload'])
        if meta['model_definition_id'] != args.model_definition_id:
            raise ValueError('model definition mismatch')
        saved_scores = {r['date']: r['score'] for r in meta.get('daily_scores', [])}
        for r in rows.itertuples():
            if r.signal_date in saved_scores and abs(saved_scores[r.signal_date]-r.score) > 1e-12:
                raise ValueError('historical score differs from frozen tracking model')
        if args.training_plan:
            training = json.loads(args.training_plan.read_text())
            if type(training.get('training_applicable')) is not bool:
                raise ValueError('explicit training applicability required')
            n = training.get('training_n')
            if type(n) is not int or n < (1 if training['training_applicable'] else 0):
                raise ValueError('valid training amount required; fixed formula may declare not applicable')
            rows['training_n'] = n
            rows['training_applicable'] = training['training_applicable']
        elif 'training_n' not in rows:
            prediction = meta.get('score_meaning_review', {}).get('definition', {}).get('mapping', {}).get('prediction', {})
            if type(prediction.get('training_n')) is not int:
                raise ValueError('missing training evidence; provide --training-plan, never invent a trained sample')
            rows['training_n'] = prediction['training_n']
        result = install_archive(conn, args.tracking_id, clean(rows.to_dict('records')), json.loads(standard.read_text()), support,
                                 datetime.now(UTC), dict(rows_sha256=hashlib.sha256(args.rows.read_bytes()).hexdigest(),
                                 support_sha256=hashlib.sha256(args.support_plan.read_bytes()).hexdigest(),
                                 standard_sha256=hashlib.sha256(standard.read_bytes()).hexdigest(),
                                 training_sha256=hashlib.sha256(args.training_plan.read_bytes()).hexdigest() if args.training_plan else None,
                                 identity=meta['symbol']+' own frozen holding labels; historical reconstruction, not independent forward evidence'))
        if not args.apply:
            conn.rollback()
        print(json.dumps(dict(applied=args.apply, **result), ensure_ascii=False))


if __name__ == '__main__':
    main()
