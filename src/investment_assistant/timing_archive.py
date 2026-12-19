"""Replay the two frozen December implementations independently of later ledger code."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from .score_release_workflow import check_ref, sha

# Only project-controlled, fingerprinted source trees can run. No executable paths from a package.
_ROOT = Path(__file__).resolve().parents[2]
_BASE = (_ROOT / "data/runtime.sqlite").resolve().parent / "local-artifacts/timing-promotion-20261215/limited/approved"
_PROFILES = {
    "414392c8795c8413eae8e9712c3e546547db7ce47634f045dc90942ceefd6afc": (
        "preflight-n9uy1fay/QQQM",
        "1668a40241233b12f7b29fb7305a270452ed5c1e9cc24ac19b27e77fd2303ef1",
    ),
    "a08f9f708da7c9346e52d964b03f4fde0ce608c1312eacacffdebdd399240317": (
        "continuity/research",
        "b32ed3c102a380dd6f0862339a85c4a4d3f4dedb7ff8905458405c0c0c49c2ef",
    ),
}
_REPLAY = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from investment_assistant.timing_round_report import build_report
print(json.dumps(build_report(Path(sys.argv[2])),ensure_ascii=False,allow_nan=False))
"""


def replay(report):
    from .timing_round_report import build_report

    path = check_ref(report["source_plan"])
    code = report["implementation"]
    profile = _PROFILES.get(code["score_promotion_report.py"])
    if profile is None:
        return build_report(path)
    directory, expected = profile
    root = _BASE / directory
    tree = {str(p.relative_to(root)): sha(p) for p in (root / "src").rglob("*") if p.is_file()}
    if hashlib.sha256(json.dumps(tree, sort_keys=True).encode()).hexdigest() != expected:
        raise ValueError("时效报告归档实现指纹不符")
    for name, fingerprint in code.items():
        if tree.get("src/investment_assistant/" + name) != fingerprint:
            raise ValueError("时效报告与归档实现不符")
        # The archival code above is byte-identical. Also pin the three reviewed,
        # formatted research modules used by the combined edition.
        current = {
            "timing_candidates.py": "6c31787dc14a2a62e0304f60311d4314ff041a79f547403279384a7a441d61c8",
            "timing_round_report.py": "58178b95d8a561176a3b9521c8271572302e42fab7774703ed69c671d97c83d6",
            "disclosure_clock.py": "62f543916bf8ac62361622c3b5eccd55596890163ab6a50dc39e7f32da14e098",
        }.get(name, fingerprint)
        # The Treasury consent branch is confined to its own study. Also
        # compare the complete evaluation below before accepting this reader.
        if name == "score_promotion_research.py":
            current = "abe60e2f5698a0330ee7c8346d295466a296a5dea785b69203c443d73f18627c"
        if name != "score_promotion_report.py" and sha(Path(__file__).with_name(name)) not in (fingerprint, current):
            raise ValueError("已核准的计算实现发生变化")
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _REPLAY, str(root / "src"), str(path)],
        capture_output=True,
        text=True,
        timeout=240,
    )
    if result.returncode:
        raise ValueError("归档时效报告复算失败 " + result.stderr.splitlines()[-1][:180])
    archived = json.loads(result.stdout)
    if archived["implementation"] != code:
        raise ValueError("归档复算实现与冻结报告不符")
    live = build_report(path)
    if {k: v for k, v in live.items() if k != "implementation"} != {
        k: v for k, v in archived.items() if k != "implementation"
    }:
        raise ValueError("当前研究与归档研究的口径或结果不一致")
    return archived
