"""Make SiYuan reading copies and verify the two-document publication receipt."""

import hashlib
import json
import re

import policy as cfg

def publication_parent():
    path = cfg.ROOT / "data/private/quarterly-publication.json"
    if path.is_symlink():
        raise ValueError("季度发布配置路径异常")
    value = cfg.read(path).get("parent") if path.exists() else None
    original = cfg.HOME / "initial/publication/manifest.json"
    if not value and original.is_file():
        value = cfg.read(original)["parent"]
    if value is not None and (not isinstance(value, str) or not value.startswith("/") or ".." in value.split("/")):
        raise ValueError("季度发布目录格式错误")
    return value


PARENT = publication_parent()
TITLES = {"report": "静态投资配置研究｜最新报告", "appendix": "静态投资配置研究｜技术附件"}
ICONS = {"report": "1f4c8", "appendix": "1f4ca"}


def publication_ids():
    """Check the original note identities independently of the receipt being verified."""
    path = cfg.ROOT / "data/private/quarterly-publication.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("核验原始笔记需要本机配置 data/private/quarterly-publication.json")
    data = cfg.read(path)
    archive = data.get("initial_archive") if isinstance(data, dict) else None
    if not isinstance(archive, dict) or archive.keys() != TITLES.keys():
        raise ValueError("季度发布配置缺少原报告或附件 ID")
    block = data.get("initial_opt_block")
    ids = [*archive.values(), block]
    if not all(isinstance(v, str) and re.fullmatch(r"[0-9]{14}-[a-z0-9]{7}", v) for v in ids) or len(set(ids)) != 3:
        raise ValueError("季度发布配置中的笔记 ID 格式错误或重复")
    return archive, block


def initial_opt_source():
    _, block = publication_ids()
    return f"(({block} '9 月研究的人工校正明细'))"


def rename(s):
    """Translate only the frozen study's display labels, never its IDs or metrics."""
    for old, new in (
        ("与采纳方案相差", "与 opt 相差"),
        ("已采纳方案", "opt"),
        ("已采纳目标", "opt"),
        ("已采纳占", "opt 占"),
        ("均衡占", "exp 占"),
        ("本轮六维均衡方案", "exp"),
        ("六维均衡方案", "exp"),
        ("本轮均衡方案", "exp"),
        ("均衡方案", "exp"),
        ("正式基准", "base"),
        ("基准收益", "base 收益"),
        ("基准回撤", "base 回撤"),
        ("贴近基准", "贴近 base"),
        ("基准下跌月", "base 下跌月"),
        ("高于基准", "高于 base"),
        ("劣于基准", "劣于 base"),
        ("落后基准", "落后 base"),
        ("同场景基准", "同场景的 base"),
        ("base和两套主要方案", "base、opt 和 exp"),
    ):
        s = s.replace(old, new)
    s = re.sub(r"(?<=[\u4e00-\u9fff])(base|opt|exp)", r" \1", s)
    return re.sub(r"(base|opt|exp)(?=[\u4e00-\u9fff])", r"\1 ", s)


def chart(out, period):
    data = cfg.read(out / "equity.echarts.json")
    labels = {"base": cfg.BASE, "opt": cfg.ACTIVE, "exp": cfg.exp_name(period)}
    for index, s in enumerate(data["series"]):
        short = rename(s["name"])
        s["name"] = labels.get(short, short)
        if index >= 3:
            s["lineStyle"] = {"type": "dashed"}
    data.update(animation=False, grid=dict(top=92, left=50, right=36, bottom=42))
    data["legend"] = {"data": [s["name"] for s in data["series"]], "type": "scroll"}
    return "```echarts\n" + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n```"


def outbox(folder, period, report, appendix):
    if not PARENT:
        raise ValueError("请先在本机季度发布配置填写 parent")
    location = folder / "publication"
    fixed = cfg.HOME / "targets.json"
    targets = cfg.read(fixed) if fixed.exists() else {}
    items = {}
    for role, body, other in (("report", report, "appendix"), ("appendix", appendix, "report")):
        if other in targets:
            body = body.replace("@@RELATED@@", f"(({targets[other]} '{TITLES[other]}'))")
        if (
            re.search(r"正式基准|经验规则化基准|已采纳方案|六维均衡方案|\]\((?!https?://|siyuan://)", body)
            or not body.strip()
        ):
            raise ValueError("stale terminology, empty text or inaccessible local link")
        path = location / (role + ".md")
        target = body.strip() + "\n"
        if path.exists() and path.read_text() != target and (location / "receipt.json").exists():
            raise ValueError("published reading copy is immutable")
        cfg.write(path, target)
        items[role] = dict(title=TITLES[role], icon=ICONS[role], sha256=cfg.sha(path), related=other)
    cfg.save(
        location / "manifest.json",
        dict(
            period=period,
            parent=PARENT,
            items=items,
            workspace=cfg.archive_text()["workspace"],
            notebook=cfg.archive_text()["notebook"],
            overview_policy="none",
            attachments=[],
        ),
    )


def initial_report(folder):
    src = cfg.REFERENCE
    evidence = cfg.read(folder / "verified.json")
    if cfg.sha(src / "checksums.json") != evidence["source"]:
        raise ValueError("source fingerprint changed")
    for file, digest in evidence["fingerprints"].items():
        if file.startswith(str(src.relative_to(cfg.ROOT))) and cfg.sha(cfg.ROOT / file) != digest:
            raise ValueError("changed initial result " + file)
    raw = rename((src / "研究结论.md").read_text())
    parts = re.split(r"^## (?:\d+　)?.+?$", raw, flags=re.M)
    if len(parts) != 10:
        raise ValueError("initial report structure")
    _, weights, perf, why, questions, classes, stability, method, data, checks = map(str.strip, parts)
    perf = re.sub(r"!\[.*?\]\(equity.svg\)", lambda _: chart(src, cfg.SEED), perf)
    perf = perf.replace("使用[同源图表数据](equity.echarts.json)可复核月末点位。", "")
    a, b = classes.split("若改变目标，", 1)
    b = "若改变目标，" + b
    first, details = weights.split("把所有比例", 1)
    data = data.split("**下一轮先验证")[0].strip()
    # Preserve the original Markdown of the published revision. SiYuan reads it back with single quotes.
    source = initial_opt_source().replace("'", '"')
    first = first.replace("比例的分母 | opt | exp", "比例的分母 | base | opt | exp").replace(
        "| --- | --- | --- |", "| --- | --- | --- | --- |", 1
    )
    for label, value in (
        ("核心仓中的股票 / 短债现金 / 黄金", "43% / 47% / 10%"),
        ("股票中的美股 / A 股", "60% / 40%"),
        ("美股中的 VOO / QQQ / 伯克希尔", "40% / 35% / 25%"),
        ("A 股中的红利低波 / 红利质量 / A500", "42% / 18% / 40%"),
        ("现金中的人民币 / 美元", "80% / 20%"),
    ):
        first = first.replace(f"| {label} |", f"| {label} | {value} |")
    archive = cfg.archive_text()
    main = [
        "2026-12-13 配置研究　·　行情截至 2026-12-11　·　人民币核心仓\n\n@@RELATED@@",
        archive["decision"].format(base=cfg.BASE, active=cfg.ACTIVE, candidate=cfg.exp_name(cfg.SEED), source=source),
        archive["tracking"],
        "## 3　base、opt 和 exp 分别怎么配\n\n" + first.strip(),
        "## 4　收益与风险\n\n" + perf + "\n\n### 为什么 exp 排名第一，仍然保留 opt\n\n" + why,
        "## 5　股票、现金和黄金\n\n" + a.strip() + "\n\n" + b,
        "## 6　每项资产实际占多少\n\n把所有比例" + details,
        "## 7　三个问题，分别只改一项\n\n" + questions,
        "## 8　稳定性与可信度\n\n" + stability + "\n\n" + data,
        archive["comparison"],
        archive["continuation"],
    ]
    tech = rename((src / "参数与检验.md").read_text())
    tech = "\n".join(line for line in tech.splitlines()[1:] if not line.startswith(("![", "[")))
    appendix = (
        "2026-12-13 配置研究　·　@@RELATED@@\n\n## 研究口径与审计\n\n"
        + f"{cfg.BASE}（base）用于准入检验。{cfg.ACTIVE}（opt）沿用{source}中的目标比例。{cfg.exp_name(cfg.SEED)}（exp）是本次实验结果。换仓成本和相对改善均对照 opt，历史表现统一按本轮快照重算。\n\n"
        + method
        + "\n\n"
        + checks.split("[完整参数")[0]
        + tech
    )
    outbox(folder, cfg.SEED, "\n\n".join(main), appendix)


def content_hash(s):
    return hashlib.sha256(s.encode()).hexdigest()


def normalized(s):
    # SiYuan pads tables and can escape punctuation or change Markdown emphasis.
    s = re.sub(r'\{:\s*style="text-align:\s*(?:right|left|center);"\}', "", s)
    s = re.sub(r"^\|[\s:|\-]+\|[ \t]*$", "", s, flags=re.M)
    return re.sub(r"[\s\\*\u200b\u00a0]", "", s)


def readback(source, actual):
    if normalized(source) != normalized(actual):
        raise ValueError("readback differs from source")

    def charts(s):
        return [json.loads(v) for v in re.findall(r"```echarts\s*(.*?)\s*```", s, re.S)]

    if charts(source) != charts(actual):
        raise ValueError("chart changed")


def publication(folder):
    pub = folder / "publication"
    manifest = cfg.read(pub / "manifest.json")
    for role, item in manifest["items"].items():
        if cfg.sha(pub / (role + ".md")) != item["sha256"]:
            raise ValueError("publication content changed")
    return pub, manifest


def verify_receipt(folder, proof):
    pub, manifest = publication(folder)
    ids = cfg.read(cfg.HOME / "targets.json")
    if (
        proof["period"] != manifest["period"]
        or proof.get("workspace") != cfg.archive_text()["workspace"]
        or proof.get("notebook") != cfg.archive_text()["notebook"]
        or not proof.get("verified_at")
        or set(ids) != set(TITLES)
        or set(proof["documents"]) != set(TITLES)
        or len(set(ids.values())) != 2
    ):
        raise ValueError("wrong report pair")
    if manifest["period"] == cfg.SEED:
        originals, _ = publication_ids()
    else:
        archived = archive_gate(pub)
        if archived != proof["archive"]:
            raise ValueError("archive readback mismatch")
        verify_navigation(pub, manifest["period"], ids, archived)
    for role, item in manifest["items"].items():
        doc = proof["documents"][role]
        if (
            doc["id"] != ids[role]
            or doc["path"] != PARENT + "/" + item["title"]
            or not doc["unique"]
            or doc["icon"] != item["icon"]
        ):
            raise ValueError("incorrect destination")
        if doc["related"] != ids[item["related"]] or not doc["request_ids"]:
            raise ValueError("incomplete readback")
        source = (
            (pub / (role + ".md"))
            .read_text()
            .replace("@@RELATED@@", f"(({doc['related']} '{TITLES[item['related']]}'))")
        )
        if doc["body_sha256"] != content_hash(source):
            raise ValueError("different published source")
        actual = (pub / (role + ".readback.md")).read_text()
        if doc["readback_sha256"] != content_hash(actual):
            raise ValueError("missing evidence")
        readback(source, actual)
        a = proof["archive"][role]
        if manifest["period"] == cfg.SEED and a.get("retained") and a.get("pending") == "归档待完成":
            if a["id"] != originals[role] or a["verified"] or a["sha256"] != cfg.sha(pub / ("old-" + role + ".md")):
                raise ValueError("old document changed")
            continue
        if (
            not a["path"].startswith(PARENT + "/历史版本/")
            or not a["verified"]
            or not a["id"]
            or a["id"] in ids.values()
        ):
            raise ValueError("archive not verified")
        if manifest["period"] == cfg.SEED and a["id"] != originals[role]:
            raise ValueError("wrong historical identity")


def accept(folder, proof):
    verify_receipt(folder, proof)
    path = folder / "publication/receipt.json"
    if path.exists():
        if cfg.read(path) != proof:
            raise ValueError("receipt already sealed")
        return
    cfg.save(path, proof)


def initial_archive_status(pub):
    """Keep the original publication receipt immutable when a deferred move succeeds."""
    original = pub / "receipt.json"
    if not original.exists():
        return None
    prior = cfg.read(original)["archive"]
    completion = pub / "archive-completion.json"
    if not completion.exists():
        return "归档待完成" if any(a.get("pending") for a in prior.values()) else "已归档"
    originals, _ = publication_ids()
    proof = cfg.read(completion)
    if (
        proof["receipt_sha256"] != cfg.sha(original)
        or proof["workspace"] != cfg.archive_text()["workspace"]
        or proof["notebook"] != cfg.archive_text()["notebook"]
        or not proof.get("request_id")
        or not proof.get("verified_at")
        or set(proof["documents"]) != set(originals)
    ):
        raise ValueError("invalid archive completion receipt")
    for role, original_id in originals.items():
        source = prior[role]
        item = proof["documents"][role]
        if (
            item["id"] != original_id
            or source["id"] != original_id
            or item["path"] != PARENT + "/历史版本/" + source["path"].rsplit("/", 1)[1]
            or item["sha256"] != source["sha256"]
            or not all(item.get(k) is True for k in ("unique", "blocks_unchanged", "assets_verified", "source_absent"))
        ):
            raise ValueError("unverified archive move " + role)
    return "已归档"


def verify_navigation(pub, period, targets, archived):
    """Check the two independent SiYuan readbacks before recording a quarterly release."""
    tree = cfg.read(pub / "directory-order-receipt.json")
    nav = cfg.read(pub / "navigation-receipt.json")
    for evidence in (tree, nav):
        if (evidence.get("workspace"), evidence.get("notebook"), evidence.get("period")) != (cfg.archive_text()["workspace"], cfg.archive_text()["notebook"], period):
            raise ValueError("directory evidence belongs to another workspace or quarter")
    previous = cfg.read(pub / "archive-plan.json")["navigation"]
    root, history = previous
    if root["ids"][:2] != [targets[k] for k in TITLES] or root["ids"][-1] != history["id"]:
        raise ValueError("unexpected fixed entries")
    # Quarters are published in sequence, including backfills. The outgoing
    # report and appendix precede the previously verified historical entries.
    history["ids"] = [archived[k]["id"] for k in TITLES] + history["ids"]
    for prior, folder, page in zip(previous, tree["folders"], nav["documents"], strict=True):
        path = prior["path"]
        if any(row["id"] != prior["id"] or row["path"] != path for row in (folder, page)):
            raise ValueError("wrong directory " + path)
        if page["list_id"] != prior["list_id"] or page["content_sha256"] != content_hash(page["content"]):
            raise ValueError("unverified navigation block " + path)
        ids = prior["ids"]
        managed = set(ids)
        children = [c for c in folder["children"] if c["id"] in managed]
        if len(managed) != len(ids) or [c["id"] for c in children] != ids:
            raise ValueError("incomplete or misordered directory " + path)
        links = [dict(id=c["id"], title=c["name"], path=path + "/" + c["name"]) for c in children]
        refs = re.findall(r"\(\(([^\s()]+) '([^'\n]*)'\)\)", page["content"])
        if page["links"] != links or refs != [(c["id"], c["name"]) for c in children]:
            raise ValueError("navigation differs from document tree " + path)
        for role, link in zip(TITLES, links[:2], strict=True):
            expected = PARENT + "/" + TITLES[role] if prior is root else archived[role]["path"]
            if link["path"] != expected:
                raise ValueError("incorrect report link " + path)


def archive_reference(old):
    """Compare live notes with the last verified reading copy, keeping the original receipt sealed."""
    original = old / "receipt.json"
    proof = cfg.read(original)
    revision = old.parent / "terminology"
    if not revision.exists():
        return proof
    pub, manifest = publication(revision)
    updated = cfg.read(pub / "receipt.json")
    if (
        updated["revision"] != "terminology"
        or updated["period"] != proof["period"]
        or manifest["period"] != proof["period"]
        or updated["original_receipt_sha256"] != cfg.sha(original)
        or updated["manifest_sha256"] != cfg.sha(pub / "manifest.json")
    ):
        raise ValueError("unverified terminology revision")
    for role in TITLES:
        before = proof["documents"][role]
        after = updated["documents"][role]
        if (
            before["id"] != after["id"]
            or before["readback_sha256"] != after["before_sha256"]
            or after["body_sha256"] != manifest["items"][role]["sha256"]
            or after["readback_sha256"] != cfg.sha(pub / (role + ".readback.md"))
        ):
            raise ValueError("terminology evidence changed for " + role)
    return updated


def archive_plan(folder, prior):
    """The publishing agent reads both latest documents by ID before this step."""
    pub, meta = publication(folder)
    old, prev = publication(prior)
    before = cfg.read(pub / "before.json")
    ids = cfg.read(cfg.HOME / "targets.json")
    oldproof = archive_reference(old)
    if oldproof["period"] != prev["period"] or before["ids"] != ids:
        raise ValueError("archive input mismatch")
    stamp = prev["period"]
    if stamp != cfg.SEED:
        stamp = stamp.replace("Q", " Q")
    if meta["period"] == prev["period"]:
        stamp += " · " + prior.name
    titles = {"report": "静态投资配置研究｜" + stamp, "appendix": "静态投资配置研究技术附件｜" + stamp}
    items = {}
    for role, target in ids.items():
        f = pub / (role + ".before.md")
        if (
            cfg.sha(f) != before["hashes"][role]
            or oldproof["documents"][role]["id"] != target
            or not f.read_text().strip()
        ):
            raise ValueError("changed source")
        items[role] = dict(
            title=titles[role],
            path=PARENT + "/历史版本/" + titles[role],
            id=target,
            source=cfg.sha(f),
            manual_changes=cfg.sha(f) != oldproof["documents"][role]["readback_sha256"],
        )
    prior_pages = cfg.read(old / "navigation-receipt.json")["documents"]
    navigation = [
        dict(id=d["id"], path=d["path"], list_id=d["list_id"], ids=[link["id"] for link in d["links"]])
        for d in prior_pages
    ]
    if [d["path"] for d in navigation] != [PARENT, PARENT + "/历史版本"]:
        raise ValueError("missing previous directory identities")
    plan = dict(period=meta["period"], prior=prev["period"], documents=items, navigation=navigation)
    path = pub / "archive-plan.json"
    if path.exists() and cfg.read(path) != plan:
        raise ValueError("archive plan changed")
    cfg.save(path, plan)
    return plan


def archived_bodies(pub, *, write=True):
    ids = cfg.read(cfg.HOME / "targets.json")
    plan = cfg.read(pub / "archive-plan.json")
    archive = cfg.read(pub / "archive-ids.json")
    if set(archive) != set(ids) or len(set(archive.values())) != 2 or set(archive.values()) & set(ids.values()):
        raise ValueError("invalid archived IDs")
    contents = {}
    for role, info in plan["documents"].items():
        path = pub / (role + ".before.md")
        if cfg.sha(path) != info["source"]:
            raise ValueError("source changed after backup")
        body = path.read_text()
        other = "appendix" if role == "report" else "report"
        old = f"(({ids[other]} '{TITLES[other]}'))"
        new = f"(({archive[other]} '{plan['documents'][other]['title']}'))"
        if old not in body:
            raise ValueError("prior cross-reference needs manual review")
        contents[role] = body.replace(old, new)
        if write:
            cfg.write(pub / (role + ".archive.md"), contents[role])
    return contents


def archive_gate(pub):
    plan = cfg.read(pub / "archive-plan.json")
    ids = cfg.read(pub / "archive-ids.json")
    contents = archived_bodies(pub, write=False)
    done = {}
    for role, item in plan["documents"].items():
        actual = (pub / (role + ".archive-readback.md")).read_text()
        readback(contents[role], actual)
        done[role] = dict(
            id=ids[role], path=item["path"], verified=True, source=item["source"], sha256=content_hash(actual)
        )
    return done


def publication_progress(pub):
    """Never issue a second update when a receipt has been lost after a successful write."""
    targets = cfg.read(cfg.HOME / "targets.json")
    gate = archive_gate(pub)
    pending = []
    for role in targets:
        actual = (pub / (role + ".live.md")).read_text()
        proposed = (pub / (role + ".md")).read_text()
        if normalized(actual) == normalized(proposed):
            continue
        if content_hash(actual) != gate[role]["source"]:
            raise ValueError("unexpected edit at fixed target")
        pending.append(role)
    return dict(remaining=pending, archive=gate)
