"""Two pre-registered witness functions kept separate from the signed daily scorer."""

import json

from . import factor_catalog as catalog
from .asset_catalog import DATASETS
from .display_source_admission import admit as admit_dashboard
from .factor_catalog_values import AwaitingObservation, WitnessError, _verify_source_values
from .source_admission import SourceAdmissionError, admit


def _publication_row(conn, key, cutoff):
    """Select once, including the vintage clock, before hashing or decoding large receipts."""
    cutoff = catalog._timestamp(cutoff)
    stamp = cutoff.isoformat(timespec="microseconds")
    if key == "price:QQQM":
        args: tuple
        table, clause, args = "publications", "", (stamp,)
    else:
        table, clause, args = "dashboard_publications", "key=? AND ", (key, stamp)
    # SQLite julianday rounds to milliseconds. Sort normalized UTC microseconds
    # on the small identifying columns, then fetch only the selected large payload.
    row = conn.execute(
        f"""SELECT id,published_at,revision,payload FROM {table} WHERE id=(
        SELECT id FROM {table} WHERE {clause}factor_instant(published_at)<=?
        ORDER BY factor_instant(published_at) DESC,id DESC LIMIT 1)""",
        args,
    ).fetchone()
    if table == 'dashboard_publications':
        from .source_vintages import latest_dashboard_row
        row = latest_dashboard_row(conn,key,row,stamp)
    if not row:
        raise AwaitingObservation("insufficient", "timeliness", "截止时点前无来源发布回执")
    return row


def _replay_publication(row, asset, key, cutoff, bindings):
    cutoff = catalog._timestamp(cutoff)
    saved = json.loads(row["payload"])
    proof = saved.get("source_admission") or {}
    if not proof.get("payload_sha256"):
        raise WitnessError("insufficient", "reproducibility", "原始发布缺少准入指纹")
    material = {k: v for k, v in saved.items() if k != "source_admission"}
    if saved.get("revision") != row["revision"]:
        raise WitnessError("failed", "reproducibility", "发布原件、准入指纹或修订号不一致")
    if key.startswith("price:"):
        base = "price/QQQM" if asset == "QQQM" else "dashboard/" + key
        subject = saved.get("symbol")
        expected = asset
    else:
        base = "dashboard/" + key
        subject = saved.get("subject")
        expected = DATASETS[key]["subject"]
    binding = proof.get("binding")
    if subject != expected or binding is None or binding not in bindings or not (binding == base or binding.startswith(base + "/")):
        raise WitnessError("failed", "accuracy", "发布主体或来源绑定与资格不符")
    current = bindings[binding]
    if current is None or current["semantic_id"] != proof.get("semantic_id"):
        raise WitnessError("failed", "accuracy", "来源版本、语义或实现已变化，须重新验证")
    try:
        # Replay the publisher's own selection of the registered dashboard variant.
        # Its binding suffix (e.g. "treasury") need not be the payload's source name.
        rebuilt = admit_dashboard(base, material) if base.startswith("dashboard/") else admit(binding, material)
    except (SourceAdmissionError, ValueError, KeyError, TypeError) as exc:
        raise WitnessError("failed", "reproducibility", "原始发布未能通过该来源的实现和原件核验") from exc
    # Other sources can change under the global contract. Compare the exact scoped
    # binding above and all of this source's independently reconstructed proofs.
    if {k: v for k, v in rebuilt.items() if k != "contract_sha256"} != {
        k: v for k, v in proof.items() if k != "contract_sha256"
    }:
        raise WitnessError("failed", "reproducibility", "重算来源凭证与原始发布指纹不符")
    for field in ("published_at", "collected_at", "source_available_at"):
        stamp = row["published_at"] if field == "published_at" else saved.get(field)
        if not stamp:
            if field == "collected_at":
                raise WitnessError("insufficient", "timeliness", "缺少收件时间")
        elif catalog._timestamp(stamp) > cutoff:
            raise WitnessError("failed", "timeliness", "来源收件或可见时间晚于冻结时点")
    raw_check = _verify_source_values(saved, cutoff)
    return saved, {
        "revision": row["revision"],
        "source": saved["source"],
        "source_version": saved["source_version"],
        "published_at": row["published_at"],
        "collected_at": saved["collected_at"],
        "evidence": {
            "publication_id": row["id"],
            "binding": binding,
            "payload_sha256": proof["payload_sha256"],
            "contract_sha256": proof.get("contract_sha256"),
            "source_available_at": saved.get("source_available_at"),
            "raw_check": raw_check,
            **({"publication_proof": rebuilt["publication_proof"]} if "publication_proof" in rebuilt else {}),
        },
    }


