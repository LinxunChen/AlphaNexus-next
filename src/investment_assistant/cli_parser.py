"""Shared argument contract; no collectors or research imports."""
import argparse
from pathlib import Path


def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init", "collect", "worker", "serve", "read", "research", "score", "qqq-collect", "qqq-read", "qqq-freeze", "track-init", "track", "dashboard-collect", "futu-authorize", "quality", "weekly-inspect", "notify"])
    parser.add_argument('--followup-only', action='store_true', help='weekly-inspect: only eligible same-basis follow-up')
    parser.add_argument('--quality-mode', choices=['light', 'deep'], default='light')
    parser.add_argument("--db", type=Path, default=Path("data/runtime.sqlite"))
    parser.add_argument("--offline-archive", action="store_true", help="qqq-collect: use retained Tiingo response only")
    parser.add_argument("--archive-db", type=Path, help="independent QQQ archive; default beside --db")
    parser.add_argument("--snapshot-dir", type=Path, help="QQQ frozen versions; default beside --db")
    parser.add_argument("--snapshot", type=Path, help="qqq-read: verify and read a frozen snapshot")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--once", action="store_true", help="worker: one automatic scheduling tick")
    parser.add_argument("--bundle", type=Path, default=Path("research/qqq-r006-v1"))
    parser.add_argument("--captures", type=Path, default=Path("data/research/tiingo"))
    parser.add_argument("--research-mode", choices=["reproduce", "adapt", "admit", "tracking-seed", "static-validate", "static-reproduce", "static-continue", "v16-preflight", "v16-diagnose", "v16-run", "v16-resume", "v16-audit", "v16-render", "v16-status", "v16-snapshot"], default="adapt")
    parser.add_argument("--research-directory", type=Path, help="explicit V16 experiment directory under data/local-artifacts")
    parser.add_argument("--static-snapshot", type=Path, help="immutable canonical snapshot for V16 execution/comparison")
    parser.add_argument("--source-db", type=Path, help="explicit canonical SQLite source, opened query-only")
    parser.add_argument("--authorize-full-search", action="store_true", help="only after separate human authorization")
    parser.add_argument("--static-bundle", type=Path, default=Path(__file__).resolve().parents[2] / "research/static-allocation")
    parser.add_argument("--experiment", type=Path, help="static-continue: bounded frozen-allocation cost contract")
    parser.add_argument(
        "--preregistration", type=Path, default=Path(".scratch/first-release/evidence/task02/preregistration.json")
    )
    parser.add_argument("--out", type=Path)
    parser.add_argument("--boundary", help="explicit historical seed boundary")
    parser.add_argument("--research-view-out", type=Path, help="tracking-seed: publish the QQQ view and its SHA-256")
    parser.add_argument("--seed", type=Path, help="verified independent research seed JSON")
    parser.add_argument("--tracking-version", default="v1")
    parser.add_argument("--secrets-file", type=Path, help="authorized JSON file containing api_keys.lixinger_api_token; never copied")
    return parser
