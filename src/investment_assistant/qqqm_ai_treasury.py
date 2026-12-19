"""Check a US-session Treasury publication after verification of the source files."""
from datetime import datetime
from zoneinfo import ZoneInfo

from .treasury_real_yield import VERSION, real_yield_target


def verify_receipt(saved, proof, archived_at, cutoff, calendar):
    from .factor_catalog_values import WitnessError

    day = cutoff.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    if not calendar["first"] <= day <= calendar["last"] or day in calendar["closed"] or real_yield_target(cutoff) != day:
        raise WitnessError("insufficient", "timeliness", "本次冻结没有可确认的美国财政部当期报价日")
    if (saved["source"], saved["source_version"], saved["unit"], saved["subject"]) != (
        "us-treasury", VERSION, "percent", "DFII10"
    ):
        raise WitnessError("failed", "accuracy", "QQQM 仅接受财政部十年期实际收益率百分数原值")
    if (saved["observations"][-1]["date"] != day or saved["treasury_receipt"]["effective_date"] != day):
        raise WitnessError("insufficient", "timeliness", "尚未取得目标交易日的财政部实际利率")
    try:
        issued, received, stored = (datetime.fromisoformat(t) for t in
                                    (saved["source_available_at"], saved["collected_at"], archived_at))
        verified = (issued <= received <= stored <= cutoff and
                    issued.astimezone(ZoneInfo("America/New_York")).date().isoformat() == day)
    except (KeyError, ValueError, TypeError):
        verified = False
    if not (verified and proof.get("binding") == "dashboard/DFII10/treasury" and proof.get("publication_proof")):
        raise WitnessError("failed", "reproducibility", "利率发布、收件、入库时点或原件不符")
