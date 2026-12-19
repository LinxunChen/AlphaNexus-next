"""Rehearse a closed set of research files, then apply only with explicit approval."""

import fcntl
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "data/local-artifacts/autonomous-research"
OPS = HERE.parent / "daily-score-resilience-20261210"
HOME = HERE.parent / "research-cycle"

# A managed upgrade may use its existing, hash-locked tools. No new installation
# or help command should import private code or attempt a launchd cutover.
if __name__ == "__main__" and (
    (ROOT / "data/personal").exists() or not (HOME / "enabled.json").is_file()
    or len(sys.argv) == 1 or any(a in sys.argv for a in ("--help", "-h", "status"))
):
    sys.path.insert(0, str(ROOT / "src"))
    from investment_assistant.personal_research import main

    main()
    raise SystemExit(0)

from manage_runtime import build_release  # noqa: E402

for path, sha in (
    (OPS / "runtime-followup/release.py", "986b93bdca7738fc2bfe6abf2dd5066aa23c1eec8878dce4621010fc615923ff"),
    (OPS / "runtime_release.py", "29bb85a358d8f537d0d4997af1a52aefb9ac0d46b21f1bad12eae01d43ee345e"),
    (
        HERE.parent / "data-overview-20261210/maintenance/window.py",
        "5d1ec9df3f9597e247ae7288b5a0a7d5257b590103b78e22b04b304ac789b0b1",
    ),
):
    if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
        raise ValueError("本机部署工具指纹已变化")
spec = importlib.util.spec_from_file_location("weekly_installer", OPS / "runtime-followup/release.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
ops = installer.ops
need = ops.need
HERE = HERE / "shared-20261214"
BASE = "07adcbb69bd1ce56"
MODULES = """market_notifications weekly_watch weekly_review_push weekly_research weekly_cases factor_candidate_evidence
factor_candidate_values factor_weekly_qualifications factor_catalog_review score_validation score_validation_study
score_rolling score_investigation score_feature_review score_promotion_research score_promotion_metrics score_combination
research_watch research_experiments research_factors research_cycle research_bootstrap
research_workflow score_study_evidence score_iteration_plot
research_delivery research_ledger research_sandbox research_standby""".split()
TESTS = "shared_research_cycle autonomous_handoff factor_candidate_evidence research_cycle research_experiments research_factors research_watch research_ledger score_promotion_research".split()
NAMES = (
    ["src/investment_assistant/" + n + ".py" for n in MODULES]
    + ["tests/test_" + n + ".py" for n in TESTS]
    + [
        "config/factor-library/" + n
        for n in (
            "versions.json",
            "candidates-20261213.json",
            "catalog-20261213-candidates.json.gz",
            "origins-20261213-candidates-v2.json.gz",
            "origins-20261213-research.json.gz",
        )
    ]
    + [
        "research/assets/index.json",
        ".agents/skills/score-research/SKILL.md",
        ".agents/skills/score-research/references/research-procedure.md",
        "docs/autonomous-research.md",
        "research/contracts/research-workflow.md",
        "research/contracts/research-visual-review-v1.md",
        "scripts/run_score_research.py",
        "scripts/run_research_cycle.py",
        "scripts/check_research_acceptance.py",
        "scripts/check_research_parity.py",
        "scripts/release_research_cycle.py",
        "scripts/manage_runtime.py",
    ]
)
SOURCE = ROOT
STANDBY = False


def materialize(tree):
    if not tree.exists():
        tree.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tree.parent) as temp:
            stage = Path(temp) / "tree"
            methods = build_release(installer, stage, previous, SOURCE, files, overlay, tree)
            print("发布文件复制方式", methods, flush=True)
            ops.save(stage / "release-id.json", {"id": rid})
            stage.rename(tree)
    need(ops.read(tree / "release-id.json")["id"] == rid, "版本不符")
    got = installer.manifest(tree)
    need(
        got.keys() == (files | overlay).keys()
        and all(got[k] == v for k, v in (files | overlay).items() if not k.startswith(".venv/")),
        "清单差异超出本次核验",
    )
    ops.validate_tree(tree)


def validate(tree, full=False):
    code = """import sys, json
from pathlib import Path
sys.path.insert(0,str(Path.cwd()/'scripts'))
from check_runtime_bindings import check
from investment_assistant.weekly_review_archive import verify_retention
from investment_assistant.weekly_project import scope
from investment_assistant import research_cycle, research_watch, research_standby
db=Path(sys.argv[1])
bound=check(db,sys.argv[2:],all_source_methods=True)
if any(bound['bound_paths'].values()): raise ValueError("覆盖在用模型绑定文件")
s=scope(db,dict(root=str(Path.cwd())))
if {k:v['version'] for k,v in s['models'].items()}!=bound['models']: raise ValueError("实际模型不同")
print(json.dumps(dict(bindings=bound,development=s['development_only'],retention=verify_retention(db.parent/'codex-quality-reviews'))))"""
    evidence = json.loads(
        ops.run(tree, ["-c", code, ops.DB, *[n for n in NAMES if n.startswith("src/")]], capture_output=True).stdout
    )
    if full:
        verified = installer.bind(tree)
        need(verified["models"] == evidence["bindings"]["models"], "正式模型核验不符")
    return evidence


def test(tree):
    cases = [tree / "tests" / ("test_" + n + ".py") for n in TESTS] + [
        tree / "tests/test_research_observation_stage.py",
        *sorted((tree / "tests").glob("test_weekly*.py")),
        *sorted((tree / "tests").glob("test_factor_weekly*.py")),
    ]
    cases += [
        tree / "tests" / ("test_" + n + ".py")
        for n in (
            "market_notifications",
            "exception_notifications",
            "quality_commands",
            "quality_agent",
            "score_input_revisions",
            "automatic_score_recovery",
            "inspection_recovery_receipt",
            "score_correction_delivery",
        )
    ]
    with (
        # Spotlight can open temporary report files during the archive's lsof check.
        tempfile.TemporaryDirectory(dir=HERE, suffix=".noindex") as temp,
        (HERE / ("candidate-tests-" + tree.name + ".log")).open("w") as out,
    ):
        ops.run(
            tree,
            ["-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp", Path(temp) / "pytest", "--tb=short", *cases],
            stdout=out,
            stderr=subprocess.STDOUT,
        )


def switch(plan):
    need(ops.read(HERE / "tested.json") == plan, "候选版本或启动配置已变化，先重新演练")
    need(not ops.JOURNAL.exists(), "已有该次切换记录，核对操作状态")
    if not STANDBY:
        marker = HOME / "enabled.json"
        need(ops.digest(marker) == plan["activation"], "启用记录变化")
        ops.atomic(HERE / "previous-enabled.json", marker.read_bytes())
    tree = ops.INSTALL / rid[:16]
    materialize(tree)
    need(validate(tree, True)["bindings"] == plan["bindings"], "核验不符")
    ops.run(
        previous, [previous / "scripts/release_backup.py", "code", "--db", ops.DB, "--receipt", HERE / "recovery.json"]
    )
    backup = HERE / "previous-launch-agents"
    originals = {}
    prepared = {}
    for role in ops.ROLES:
        ops.check_process(role, previous)
        path = ops.plist(role)
        need(ops.digest(path) == plan["configs"][role], "启动配置变化")
        originals[role] = path.read_bytes()
        prepared[role] = installer.configuration(previous, tree, role, originals[role])
        ops.atomic(backup / path.name, originals[role])
    st = dict(
        id=rid,
        previous=str(previous),
        tree=str(tree),
        was_loaded={role: True for role in ops.ROLES},
        phase="quiescing",
        activation_started=False,
    )
    ops.save(ops.JOURNAL, st)
    try:
        pids = ops.stop_idle(st)
        with ops.writer_lock(pids, st=st):
            need(all(ops.plist(k).read_bytes() == raw for k, raw in originals.items()), "启动配置已变化")
            st.update(phase="activating", activation_started=True)
            ops.save(ops.JOURNAL, st)
            for k, raw in prepared.items():
                ops.atomic(ops.plist(k), raw)
        for k, raw in prepared.items():
            ops.start(k, tree, raw)
            if k == "web":
                ops.http_probe()
        for k in ops.ROLES:
            ops.check_process(k, tree)
        need(validate(tree)["bindings"] == plan["bindings"], "六模型切换核验不符")
        postcheck(tree)
        result = ops.run(tree, [tree / "scripts/weekly_data_review.py", "watch"], capture_output=True)
        ops.save(HERE / "live-watch.json", json.loads(result.stdout))
        enable(tree)
        st.update(phase="complete")
        ops.save(ops.JOURNAL, st)
    except BaseException:
        disable()
        if st["activation_started"]:
            pids = ops.stop_idle(st)
            with ops.writer_lock(pids, st=st):
                for k, raw in originals.items():
                    need(ops.plist(k).read_bytes() in (raw, prepared[k]), "启动项另有改动")
                    ops.atomic(ops.plist(k), raw)
            for k, raw in originals.items():
                ops.start(k, previous, raw)
        else:
            ops.restore_original(st, backup)
        for k in ops.ROLES:
            ops.check_process(k, previous)
        st.update(phase="rolled_back")
        ops.save(ops.JOURNAL, st)
        raise


def parity(tree, at):
    result = ops.run(tree, [ROOT / "scripts/check_research_parity.py", ops.DB, at], capture_output=True)
    return json.loads(result.stdout)


def compare(tree):
    at = release["effective_from"] if STANDBY else datetime.now(UTC).isoformat()
    first = parity(previous, at)
    second = parity(tree, at)
    need(first == second, "实际原分、历史、账户或在用输入存在差异")
    ops.save(HERE / "parity.json", dict(as_of=at, models=first))
    code = """import json,sys
from pathlib import Path
from datetime import UTC,datetime
from investment_assistant.factor_catalog_review import promotion_receipt,review_candidates
from investment_assistant import factor_catalog as cat
db,path=map(Path,sys.argv[1:])
now=datetime.now(UTC)
version=cat._release(now)
plans=cat._part(version,"candidates")
review_candidates(db,path,now,full=True)
rows,receipt=promotion_receipt(db,version["id"],now,ledger=path)
if set(rows)!=set(cat._part(version,"origins")["registrations"]): raise ValueError("登记未覆盖")
if not plans or any(rows[k].get("upstream") or rows[k]["state"]=="登记证据失效" for k in plans):
    raise ValueError("候选登记原件失效")
if all(now.date().isoformat()<p["validation_start"] for p in plans.values()):
    if not all(rows[k]["progress"]["passed"]==0 and rows[k]["progress"]["pending"] for k in plans):
        raise ValueError("提前计入样本")
print(json.dumps(dict(version=version["id"],receipt=receipt,count=len(rows),candidates={
 k:dict(state=rows[k]["state"],progress=rows[k].get("progress")) for k in plans})))"""
    check = json.loads(ops.run(tree, ["-c", code, ops.DB, HERE / "promotion.sqlite"], stdout=subprocess.PIPE).stdout)
    ops.save(HERE / "forward-review.json", check)
    args = [tree / "scripts/check_factor_release.py", "--db", ops.DB]
    if STANDBY:
        args += ["--at", release["effective_from"]]
    web = json.loads(ops.run(tree, args, capture_output=True).stdout)
    need(
        web["version"] == ops.read(tree / "config/factor-library/versions.json")["versions"][-1]["id"],
        "网页未读取候选目录",
    )
    ops.save(HERE / "browser.json", web)
    for k in ops.ROLES:
        raw = ops.plist(k).read_bytes()
        new = installer.configuration(previous, tree, k, raw)
        import plistlib

        need(plistlib.loads(installer.configuration(tree, previous, k, new)) == plistlib.loads(raw), "启动项回滚不一致")
    ops.save(
        HERE / "rollback-check.json",
        dict(
            config_roundtrip=list(ops.ROLES),
            previous=str(previous),
            ids=ops.read(previous / "release-id.json"),
            bindings=installer.bind(previous)["models"],
        ),
    )


def postcheck(tree):
    at = datetime.now(UTC).isoformat()
    need(parity(tree, at) == parity(previous, at), "切换后业务核对失败")
    raw = ops.run(
        tree,
        [
            "-c",
            "from investment_assistant.weekly_runtime import binding;import sys,json;print(json.dumps(binding(sys.argv[1])))",
            ops.DB,
        ],
        capture_output=True,
    )
    need(json.loads(raw.stdout)["release"] == rid, "正式发布回读不符")
    if STANDBY:
        need(datetime.now(UTC) < datetime.fromisoformat(release["effective_from"]), "未在预定生效前上线，须重建")
        need(
            ops.digest(ROOT / "config/factor-library/versions.json") == files["config/factor-library/versions.json"],
            "工作区目录已改变",
        )


def enable(tree):
    if STANDBY:
        for name in sorted(NAMES, key=lambda n: n.endswith("versions.json")):
            need(ops.digest(tree / name) == overlay[name], "资格原件变化")
            if not name.endswith("versions.json"):
                need(not (ROOT / name).exists(), "拒绝覆盖已有资格文件")
            ops.atomic(ROOT / name, (tree / name).read_bytes())
    else:
        marker = HOME / "enabled.json"
        original = ops.read(HERE / "previous-enabled.json")
        need(ops.read(marker) == original, "启用记录发生变化")
        ops.save(marker, dict(original, release=rid, updated=datetime.now(UTC).isoformat()))


def disable():
    if STANDBY:
        name = "config/factor-library/versions.json"
        if ops.digest(ROOT / name) == overlay[name]:
            ops.atomic(ROOT / name, (previous / name).read_bytes())
    else:
        marker = HOME / "enabled.json"
        if marker.exists() and ops.read(marker)["release"] == rid:
            ops.atomic(marker, (HERE / "previous-enabled.json").read_bytes())


def prepare_standby():
    """Only the installed verifier can construct new qualification bytes."""
    need((HOME / "enabled.json").is_file(), "未获长期授权")
    need(
        all(files.get(n) == ops.digest(ROOT / n) for n in NAMES if n.startswith(("src/", "scripts/", "config/"))),
        "研究程序或在用目录变化",
    )
    script = """import sys,json
from pathlib import Path
from datetime import datetime,UTC
from investment_assistant import research_cycle as cycle,research_ledger as l,research_standby as standby
from investment_assistant.factor_catalog_review import review_candidates,promotion_receipt
from investment_assistant.factor_catalog import releases
now=datetime.now(UTC)
dest=Path(sys.argv[1])
db=cycle.DB
with l.ledger(cycle.HOME) as c:
    current=cycle.quality(db,now)
    plan=cycle.reviewed_plan(c,cycle.HOME,now,current)
    ids=[k for k,t in l.items(c,"task").items() if k in plan["due"] and t["state"]=="publishable"
         and t["asset"] in plan["available"] and t["asset"] not in current["blocked"]]
    if not ids:
        print("null")
    else:
        ledger=dest.parents[1]/"independent.sqlite"
        review_candidates(db,ledger,now,full=True)
        rows,_=promotion_receipt(db,releases()[-1]['id'],now,ledger=ledger)
        print(json.dumps(standby.build(db,dest,ids,rows)))"""
    dest = SOURCE / "config/factor-library"
    return json.loads(ops.run(previous, ["-c", script, dest], capture_output=True).stdout)


if __name__ == "__main__":
    command = sys.argv[1]
    need(command in ("stage", "test", "apply", "standby"), "未知操作")
    STANDBY = command == "standby"
    HERE.mkdir(exist_ok=True)
    with (OPS / "runtime-operator.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = installer.source_tree()
        files = installer.manifest(previous)
        if STANDBY:
            HERE = HOME / "standby" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
            HERE.mkdir(parents=True)
            SOURCE = HERE / "overlay"
            BASE = previous.name
            release = prepare_standby()
            if not release:
                print("没有达到全部条件的备用资格")
                sys.exit(0)
            NAMES = [str(p.relative_to(SOURCE)) for p in (SOURCE / "config/factor-library").iterdir()]
            need(
                all(
                    n == "config/factor-library/versions.json"
                    or n.startswith("config/factor-library/standby-")
                    and n not in files
                    for n in NAMES
                ),
                "非追加式目录变更",
            )
        else:
            marker = HOME / "enabled.json"
            need(ops.read(marker)["release"] == ops.read(previous / "release-id.json")["id"], "启用版本不一致")
            need(not any(name.endswith("/research_forward.py") for name in files), "基线仍包含已停用的采集模块")
        need(previous.name == BASE, "正式基线不符")
        installer.configure(previous, HERE)
        overlay = {n: ops.digest(SOURCE / n) for n in NAMES}
        for n in NAMES:
            need((SOURCE / n).resolve() == SOURCE / n, "候选文件路径异常")
        rid = installer.target_id(previous, files, overlay)
        tree = HERE / "candidate" / rid[:16]
        print("候选", rid, flush=True)
        materialize(tree)
        result = validate(tree)
        plan = dict(
            id=rid,
            base=BASE,
            overlay=overlay,
            configs={k: ops.digest(ops.plist(k)) for k in ops.ROLES},
            bindings=result["bindings"],
            operator=ops.digest(Path(__file__)),
            activation=ops.digest(HOME / "enabled.json"),
        )
        ops.save(HERE / "rehearsal.json", result)
        if command in ("test", "standby"):
            print("六个模型、来源实现及归档检查通过", flush=True)
            compare(tree)
            print("产品、页面、回滚配置核对通过", flush=True)
            test(tree)
            ops.save(HERE / "tested.json", plan)
        if command in ("apply", "standby"):
            switch(plan)
        print(command, "完成", flush=True)
