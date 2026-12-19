"""One immutable, training-only Treasury/ECB edition per independent installation."""

import gzip
import hashlib
import json
import zipfile
from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path

from . import gold_treasury as rates
from . import gold_treasury_model as model
from .feature_timing import LOCAL, instant
from .gold_treasury import fx, treasury
from .market_clock import calendar
from .pipeline import digest
from .storage import connection

POLICY = "518850-preinstall-month-ends-v1"
SCHEMA = """
CREATE TABLE gold_training (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    edition TEXT NOT NULL, receipt TEXT NOT NULL, treasury BLOB NOT NULL, ecb BLOB NOT NULL
);
CREATE TRIGGER gold_training_no_replace BEFORE INSERT ON gold_training WHEN EXISTS (SELECT 1 FROM gold_training)
BEGIN SELECT RAISE(ABORT,'gold training already frozen'); END;
CREATE TRIGGER gold_training_no_update BEFORE UPDATE ON gold_training
BEGIN SELECT RAISE(ABORT,'immutable gold training'); END;
CREATE TRIGGER gold_training_no_delete BEFORE DELETE ON gold_training
BEGIN SELECT RAISE(ABORT,'immutable gold training'); END;
"""


def first_session(stamp):
    """ECB delivery closes at 15:00 Shanghai. Never move this boundary on a retry."""
    local = instant(stamp).astimezone(LOCAL)
    start = local.date() + timedelta(days=int(local.time() >= time(15)))
    cn = calendar("CN")
    if start > cn.last_session.date():
        raise ValueError("黄金境内交易日历待更新，无法确定首个收件日")
    day = cn.date_to_session(start.isoformat(), direction="next").date().isoformat()
    rates.rate_day(day)
    return day


def install(conn, entry):
    if entry.get("training_policy") != POLICY or entry["scope"] != "method_only":
        raise ValueError("黄金训练策略未通过安装核验")
    entry["first_session"] = first_session(entry["activated_at"])
    conn.executescript(SCHEMA)


def _plan(conn):
    ident, stamp, raw = conn.execute(
        "SELECT id,activated_at,payload FROM model_activation ORDER BY rowid LIMIT 1"
    ).fetchone()
    entry = json.loads(raw)
    if (
        digest(entry) != ident
        or entry["activated_at"] != stamp
        or entry["scope"] != "method_only"
        or entry.get("training_policy") != POLICY
        or entry["model_version"] != model.VERSION
        or entry["model_definition_id"] != digest(model.definition())
        or entry["first_session"] != first_session(stamp)
    ):
        raise ValueError("黄金初始模型或收件起点不匹配")
    first = entry["first_session"]
    return dict(
        activation=ident,
        installed_at=stamp,
        policy=POLICY,
        first_session=first,
        months=model.v18.origin_days(first),
        model=model.VERSION,
        scope="training_only",
        historical_pit="unverified",
        treasury_version=rates.VERSION,
        ecb_version=fx.VERSION,
        ecb_url=fx.ECB_HIST,
    )


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _edition(plan, doc, raw, received, modified, frozen):
    packet = gzip.compress(json.dumps(doc, allow_nan=False).encode(), mtime=0)
    receipt = dict(
        plan=plan,
        treasury_sha256=_sha(packet),
        treasury_received=doc["collected_at"],
        treasury_released=doc["source_available_at"],
        ecb_sha256=_sha(raw),
        ecb_received=received.isoformat(),
        ecb_modified=modified,
        frozen_at=frozen.isoformat(),
    )
    return digest(receipt), json.dumps(receipt), packet, raw


def _reconstruct(days, doc, raw, edition):
    """Use the official historical edition. No synthetic publication/decision clocks."""
    values = rates.decode(doc)
    expected = {obs.isoformat() for day in days for _, obs in fx.dates_for(day)}
    try:
        quotes = fx.zip_rows(raw, expected)
    except zipfile.BadZipFile as exc:
        raise ValueError("黄金训练所需的 ECB 汇率压缩包损坏") from exc
    result = {}
    for day in days:
        current = rates.rate_day(day)
        previous = rates.rate_day(rates.window_start(day))
        if not (rates.quote_days(previous, current) | {previous, current}) <= values.keys():
            raise ValueError(f"黄金 {day} 财政部实际利率窗口不完整")
        basket = fx.basket_value(day, quotes)
        points = (
            (values[current], current, None),
            (values[current] - values[previous], current, previous),
            (basket["value"], basket["latest"]["date"], basket["lookback"]["date"]),
        )
        result[day] = {
            field: dict(
                object=field,
                target=day,
                value=value,
                observation_date=latest,
                lookback_date=old,
                training_edition=edition,
                scope="training_only",
                historical_pit="unverified",
            )
            for field, (value, latest, old) in zip(rates.FIELDS, points, strict=True)
        }
    return result


@lru_cache(maxsize=2)
def _decode(edition, metadata, packet, raw):
    # Cache by the actual bytes, never by a mutable file path or claimed hash.
    receipt = json.loads(metadata)
    if digest(receipt) != edition or _sha(packet) != receipt["treasury_sha256"] or _sha(raw) != receipt["ecb_sha256"]:
        raise ValueError("黄金训练原件指纹不符")
    doc = json.loads(gzip.decompress(packet))
    if (
        doc["collected_at"] != receipt["treasury_received"]
        or doc["source_available_at"] != receipt["treasury_released"]
        or instant(receipt["treasury_released"]) > instant(receipt["treasury_received"])
    ):
        raise ValueError("黄金训练原件发布或收件时间不符")
    rows = _reconstruct(receipt["plan"]["months"], doc, raw, edition)
    return json.dumps(rows, allow_nan=False)


def _verified(plan, row, decision):
    receipt = json.loads(row[1])
    if receipt["plan"] != plan or not (
        instant(plan["installed_at"])
        <= instant(receipt["treasury_received"])
        <= instant(receipt["ecb_received"])
        <= instant(receipt["frozen_at"])
        <= instant(decision)
    ):
        raise ValueError("黄金训练版本、安装边界或收件时间不符")
    return json.loads(_decode(*row))


def _read(conn):
    return conn.execute("SELECT edition,receipt,treasury,ecb FROM gold_training WHERE singleton=1").fetchone()


def origins(conn, target, decision):
    # A formally promoted model only consumes its native month-end originals.
    # A missing personal training table must never be mistaken for a promotion.
    row = conn.execute("SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1").fetchone()
    if not row:
        raise ValueError("黄金缺少生效记录")
    active = json.loads(row[0])
    if active.get("scope") != "method_only":
        if (
            active.get("model_version") != model.VERSION
            or active.get("model_definition_id") != digest(model.definition())
            or active.get("formal_promotion") is not True
            or not active.get("promotion_report_id")
            or any(key in active for key in ("scope", "training_policy", "first_session"))
        ):
            raise ValueError("黄金原有准入记录不符")
        return {}
    plan = _plan(conn)
    if target < plan["first_session"] or instant(decision) < instant(plan["installed_at"]):
        raise ValueError("黄金目标早于本机首次收件日")
    if not plan["months"]:
        return {}
    row = _read(conn)
    if row is None:
        raise ValueError("黄金缺少首次训练原件，请运行 scripts/setup_local.py fetch --source gold")
    return _verified(plan, row, decision)


def _now():
    return datetime.now(UTC)


def _capture(plan):
    target = _now().astimezone(treasury.NY).date().isoformat()
    doc = treasury.capture_treasury(treasury.read_official, target, None, _now)
    raw, received, modified = fx.download(dict(source="ECB history", url=fx.ECB_HIST))
    return _edition(plan, doc, raw, received, modified, _now())


def setup(path: Path, *, fetch=False):
    """Offline by default. Only fetch a missing edition, never refresh or extend it."""
    with connection(path, readonly=True) as conn:
        plan = _plan(conn)
        row = _read(conn)
    days = plan["months"]
    result = dict(first_session=plan["first_session"], months=len(days))
    if not days:
        return dict(result, status="not_required")
    if row is None:
        if not fetch:
            return dict(result, status="fetch_required")
        row = _capture(plan)
        _verified(plan, row, _now())
        with connection(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if _plan(conn) != plan or _read(conn) is not None:
                raise ValueError("黄金安装或训练版本已变化，请重新检查")
            conn.execute("INSERT INTO gold_training VALUES (1,?,?,?,?)", row)
    else:
        _verified(plan, row, _now())
    return dict(
        result,
        status="ready",
        edition=row[0],
        frozen_at=json.loads(row[1])["frozen_at"],
        historical_pit="unverified",
        scope="training_only",
    )
