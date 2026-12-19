"""Set up the application-owned Futu quote AppKey in this Mac's Keychain."""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from investment_assistant.futu_appkey_setup import main

    main()
