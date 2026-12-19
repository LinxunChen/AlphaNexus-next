"""Version dispatch for QQQM; stored legacy identities remain readable."""
import json

from . import qqqm_calibrated_model, qqqm_rd_model, qqqm_synthesis_model, r006_model


def for_version(version, *, strict=False):
    if version == 'QQQM-RD-CAL-v3':
        from . import qqqm_latest_model
        return qqqm_latest_model
    if version == qqqm_calibrated_model.VERSION:
        return qqqm_calibrated_model
    if version == qqqm_rd_model.VERSION:
        return qqqm_rd_model
    if version == qqqm_synthesis_model.VERSION:
        return qqqm_synthesis_model
    legacy = version is None or (isinstance(version, str) and (version == "QQQM-R006-v1" or version.startswith("QQQM-R006-v1-")))
    if strict and not legacy:
        raise ValueError("unknown QQQM observation model")
    return r006_model


def explain(model, inputs, days, mapped, target):
    if hasattr(model, 'explain_factors'):
        return model.explain_factors(inputs, days, mapped, target)
    from .r006_explanation import explain_factors
    return explain_factors(inputs, days, mapped, target)


def map_inputs(model, inputs, days):
    return (model.map_inputs if hasattr(model,'map_inputs') else model.map_r006_inputs)(inputs, days)


def active_activation(conn, now=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='qqqm_model_activation'").fetchone():
        return None
    for row in conn.execute("SELECT payload FROM qqqm_model_activation ORDER BY rowid DESC"):
        value = json.loads(row[0])
        if now is None or value["activated_at"] <= now.isoformat():
            return value
    return None


def active_version(conn, now=None):
    value = active_activation(conn, now)
    return value["model_version"] if value else None
