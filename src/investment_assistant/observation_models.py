"""Version-bound CN observation adapters; storage and account kernels are shared."""
import json

from . import (
    a500_model,
    a500_pb_cycle_model,
    a500_pb_cycle_today_model,
    brkb_calibrated_model,
    brkb_disclosure_model,
    dividend_latest_model,
    brkb_x_model,
    dividend_quality_model,
    gold_model,
    gold_treasury_model,
    gold_v18_model,
    sg041_center45_model,
    sg041_today_model,
    sg041_model,
    x0599_model,
)
from .storage import connection

MODELS = {m.VERSION: m for m in (x0599_model, sg041_model, sg041_center45_model, sg041_today_model, gold_model, gold_v18_model, gold_treasury_model, brkb_x_model, brkb_calibrated_model, a500_model, a500_pb_cycle_model, a500_pb_cycle_today_model, dividend_quality_model, brkb_disclosure_model, dividend_latest_model)}


def model_for_version(version):
    if version not in MODELS:
        raise ValueError("未知观察模型版本：" + str(version))
    return MODELS[version]


def model_for_path(path, *, symbol="563020"):
    if path.exists():
        with connection(path, readonly=True) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_activation'").fetchone():
                row = conn.execute("SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1").fetchone()
                if row:
                    model=model_for_version(json.loads(row[0])["model_version"])
                    if model.SYMBOL!=symbol:
                        raise ValueError("观察库模型主体与请求不符")
                    return model
    return dividend_quality_model if symbol=="159209" else a500_model if symbol=="159361" else brkb_x_model if symbol=="BRK-B" else gold_model if symbol=="518850" else x0599_model


def raw_scores(model, mapped):
    if hasattr(model, "raw_scores"):
        return model.raw_scores(mapped)
    return 5 + sum(w*(mapped[k]-5) for k, w in model.COEFFICIENTS.items())


def score_identity(model, identity=None):
    result = dict(identity or {})
    if model in (gold_v18_model, gold_treasury_model):
        result.update(stage='qualified-score', qualification='qualified-score', score_qualification='granted', formal_promotion=True)
    if hasattr(model, 'FINAL_SCORE_MAPPING'):
        result['final_score_mapping'] = model.FINAL_SCORE_MAPPING
    return result


def explain_model(model, snapshot, target):
    from .explanation import additive_explanation
    return additive_explanation(score_identity(model), model.calculate(snapshot, target))


def inputs_for(primary, *, secrets_file=None, cache=None, symbol="563020", fresh=False, scheduled_macro=False):
    from .x0599_runtime import model_path
    from .x0599_sources import X0599Inputs
    path = model_path(primary,symbol)
    model = model_for_path(path,symbol=symbol)
    request_state = primary.parent / 'provider-cache' / 'cn-fund-history'
    reuse = cache is None and not fresh
    price_cache = request_state if reuse else None
    if symbol == '159209':
        from .dividend_quality_sources import DividendQualityInputs
        return DividendQualityInputs(cache or primary.parent/(model.VERSION + '-inputs'), secrets_file=secrets_file,
                                     scheduled_macro=scheduled_macro and reuse, observation_path=path,
                                     price_cache=price_cache, price_request_state=request_state, first_seen_path=primary.parent/(model.VERSION + '-inputs')/'ppi-first-seen.json')
    if symbol == "159361":
        if model in (a500_pb_cycle_model, a500_pb_cycle_today_model):
            from .a500_pb_cycle_sources import A500PBInputs
            return A500PBInputs(cache or primary.parent/(model.VERSION + "-inputs"), scoring_model=model,
                                secrets_file=secrets_file,
                                price_cache=price_cache, price_request_state=request_state)
        from .a500_sources import A500Inputs
        return A500Inputs(cache or primary.parent/(model.VERSION + "-inputs"), secrets_file=secrets_file,
                          price_cache=price_cache, price_request_state=request_state, observation_path=path if cache is None else None, force_fresh=fresh)
    if symbol == "BRK-B":
        from .tiingo_sources import TiingoBerkshire
        return TiingoBerkshire(cache or primary.parent/(getattr(model, "SOURCE_CACHE_KEY", model.VERSION) + "-inputs"),
                          bundle=getattr(model, "SOURCE_BUNDLE", None), secrets_file=secrets_file, primary=primary)
    return X0599Inputs(cache or primary.parent/(getattr(model, "SOURCE_CACHE_KEY", model.VERSION) + "-inputs"), secrets_file=secrets_file,
                       price_cache=price_cache, price_request_state=request_state, required_series=set(model.DEPENDENCIES)-{"price"}, symbol=model.SYMBOL,
                       history_start=getattr(model,"HISTORY_START","2023-12-14"),cash_start="2020-01-01" if symbol=="518850" else "2023-06-01")


def inputs_for_active_model(primary, *, secrets_file=None, cache=None, symbol="563020", fresh=False, scheduled_macro=False):
    """Select a formally activated model source, retaining the historical source policy for existing routes."""
    if symbol == "518850":
        from .x0599_runtime import model_path
        model = model_for_path(model_path(primary, symbol), symbol=symbol)
        if model in (gold_v18_model, gold_treasury_model):
            from .gold_v18_sources import GoldV18Inputs
            source = model.TreasuryInputs if model is gold_treasury_model else GoldV18Inputs
            request_state = primary.parent / "provider-cache" / "cn-fund-history"
            return source(cache or primary.parent / (model.VERSION + "-inputs"), primary=primary,
                                 secrets_file=secrets_file, price_request_state=request_state,
                                 price_cache=request_state if cache is None and not fresh else None)
    return inputs_for(primary, secrets_file=secrets_file, cache=cache, symbol=symbol, fresh=fresh,
                      scheduled_macro=scheduled_macro)


def registered_symbols(primary):
    """Only activated routes are enumerated; defaults do not create new models."""
    if not primary.exists():
        return []
    with connection(primary,readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='observation_models'").fetchone():
            return []
        return [r[0] for r in conn.execute("SELECT symbol FROM observation_models ORDER BY symbol") if r[0] in {m.SYMBOL for m in MODELS.values()}]
