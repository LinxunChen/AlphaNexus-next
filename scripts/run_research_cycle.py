"""Run a local research step or an isolated rehearsal."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from investment_assistant.research_cycle import main  # noqa: E402

if __name__ == "__main__":
    from investment_assistant.weekly_runtime import route
    if "--rehearsal" not in sys.argv and not any(a.startswith("--rehearsal=") for a in sys.argv):
        route(Path(__file__).name, sys.argv[1:])
    main()
