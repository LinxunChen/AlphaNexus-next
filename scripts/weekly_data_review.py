"""Repository entry for Codex weekly read-only review eligibility and receipts."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from investment_assistant.weekly_runtime import route  # noqa: E402

if __name__ == '__main__':
    route('weekly_data_review.py', sys.argv[1:])
    from investment_assistant.weekly_review import main
    main()
