"""Begin a personal study at a closed quarter. Never import someone else's ledger."""

import argparse
import fcntl
import json
import sys
from datetime import datetime

import policy as p
from personal import GROUPS, allocation, settings

sys.path.insert(0, str(p.ROOT / "src"))
from investment_assistant.artifact_jobs import job, pin  # noqa: E402
from investment_assistant.research_boundary import install  # noqa: E402

install()
if __name__ == "__mp_main__":
    import engine  # noqa: F401


def check(folder):
    seal = p.read(folder / "seal.json")
    for name in ("book.json", "inputs.json", "request.json", "publication/manifest.json"):
        if name not in seal:
            raise ValueError("封存记录不完整")
    for name, expected in seal.items():
        if p.sha(folder / name) != expected:
            raise ValueError("季度记录已经变化")
        if name.startswith("steps/"):
            for output, h in p.read(folder / name).items():
                if p.sha(folder / output) != h:
                    raise ValueError("步骤产物已变化")
    return p.read(folder / "book.json")


def render(folder):
    book = p.read(folder / "book.json")
    choice = book["history"][-1]["selected"]
    pub = folder / "publication"
    lines = [
        f"# {book['period']} 组合复核",
        "",
        f"数据截止 {book['as_of']}。",
        "",
        book["decision"]["level"],
        *book["decision"]["reasons"],
        "",
        "| 组内参数（%） | base | opt | exp |",
        "|---|---:|---:|---:|",
    ]
    for group, members in GROUPS.items():
        for name, cell in members.items():
            cols = [
                "—" if target is None else f"{100 * target[cell]:g}"
                for target in (book["base"], book["adopted"], choice)
            ]
            lines.append(f"| {group} · {name} | " + " | ".join(cols) + " |")
    lines += ["", "exp 仅用于观察。无合格方案时留空，目标比例不会自动改变。"]
    if book.get("metrics"):
        lines.extend(["", "## 本季实际跟踪", ""])
        for key, role in (("baseline", "base"), ("active", "opt")):
            if key in book["metrics"]:
                v = book["metrics"][key]
                lines.append(f"- {role} 净收益 {v['net']:.2%}，回撤 {v['dd']:.2%}")
    else:
        lines.append("本次为首次冻结，尚无前瞻记录。")
    p.write(pub / "report.md", "\n".join(lines) + "\n")
    appendix = ["# 复核依据", ""]
    for name in ("inputs.json", "study/result.json", "study/audit.json", "study/holdout.json"):
        appendix += ["## " + name, "~~~json", json.dumps(p.read(folder / name), ensure_ascii=False, indent=2), "~~~"]
    p.write(pub / "appendix.md", "\n".join(appendix) + "\n")
    p.save(pub / "manifest.json", {n: p.sha(pub / n) for n in ("report.md", "appendix.md")})


def execute(args, today):
    previous = None
    q = args.period or p.before(p.period(today))
    p.bounds(q)
    for prior in sorted(p.HOME.glob("20??Q[1-4]")):
        if prior.name > q and args.period:
            break
        if previous and prior.name != p.after(previous.name):
            raise ValueError("季度记录不连续")
        if not (prior / "seal.json").exists():
            if args.period and q != prior.name:
                raise ValueError("请先接续上次未完成的季度")
            q = prior.name
            break
        check(prior)
        previous = prior
    else:
        if previous and not args.period:
            q = previous.name if args.operation == "report" else p.after(previous.name)
    if previous and q not in {previous.name, p.after(previous.name)}:
        raise ValueError("请按连续季度复核")
    folder = p.HOME / q
    if args.operation == "report" or (folder / "seal.json").exists():
        book = check(folder)
        return dict(status="sealed", period=q, decision=book["decision"], path=str(folder / "publication"))
    cut = p.bounds(q)[1]
    state = dict(
        period=q,
        closed=today > cut,
        previous=previous.name if previous else None,
        status="interrupted" if folder.exists() else "ready" if today > cut else "waiting",
    )
    if args.operation == "status":
        return state
    import engine as e
    import forward
    import study

    cfg = settings()
    if tuple(cfg["adopted"]) != e.ADOPTED or not e.screen.valid(e.design.decode(e.ADOPTED)):
        raise ValueError("目标超出既有季度研究参数范围，请先核对 allocation")
    if previous and e.design.encode(check(previous)["adopted"]) != e.ADOPTED:
        raise ValueError("目标已变化，需另行登记切换日期。既有记录保持不变")
    state.update(adopted=e.ADOPTED, markets=e.market_end(cut))
    if args.operation == "preflight":
        return state
    if not args.authorize_full_search or today <= cut or args.workers < 1:
        raise ValueError("须已过季末，并显式授权全量搜索")
    if (args.operation == "resume") != folder.exists():
        raise ValueError("新季度使用 run，接续已启动的季度使用 resume")
    files = [
        *p.HERE.glob("*.py"),
        *e.src.HERE.glob("*.py"),
        *e.src.LIB.glob("*.py"),
        p.ROOT / "scripts/run_static_research.py",
        *p.ROOT.glob("src/investment_assistant/static_*.py"),
    ]
    plan = dict(
        period=q,
        settings=cfg,
        previous=p.sha(previous / "seal.json") if previous else None,
        files={str(path.relative_to(p.ROOT)): p.sha(path) for path in files},
    )
    request = folder / "request.json"
    if not request.exists():
        p.save(request, dict(plan=plan, started=p.now()))
    if p.read(request)["plan"] != plan:
        raise ValueError("研究计划或代码已变化，禁止混用结果")
    if not (folder / "settings.json").exists():
        p.save(folder / "settings.json", cfg)
    if p.read(folder / "settings.json") != cfg:
        raise ValueError("季度参数已变更")
    with job(p.ROOT / "data/artifact-store", "quarter-" + q, 2 * 1024**3):
        if previous:
            study.run(folder, q, previous, args.workers)
        else:
            x, base = study.obtain(folder, q, None)
            book = forward.start(base, e.design.decode(e.ADOPTED), None, p.now(), str(x.dates[-1]))
            book.update(history=[], metrics={}, period=q)
            study.complete(folder, q, book, {"latest": None}, args.workers)
    book = check(folder)
    pin(p.ROOT / "data/artifact-store", "static-quarter-" + q, folder / "seal.json")
    return dict(period=q, status="sealed", decision=book["decision"], path=str(folder / "publication"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["allocation", "status", "preflight", "run", "resume", "report"])
    parser.add_argument("--init", action="store_true")
    parser.add_argument("--period")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--authorize-full-search", action="store_true")
    args = parser.parse_args()
    if not (p.ROOT / "data/personal/installed.json").is_file():
        parser.error("请先初始化本机安装")
    if args.operation == "allocation":
        result = allocation(initialize=args.init)
    else:
        p.HOME.mkdir(exist_ok=True, parents=True)
        with (p.HOME / "quarter.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = execute(args, datetime.now(p.ZONE).date())
    print(json.dumps(result, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
