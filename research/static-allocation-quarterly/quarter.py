"""CLI coordinator for local quarterly research. External publication stays with SiYuan Life."""

import argparse
import fcntl
import json
import sys
from contextlib import contextmanager
from datetime import datetime

import delivery
import policy as p
from personal import allocation

sys.path.insert(0, str(p.ROOT / "src"))
from investment_assistant.artifact_jobs import job, pin
from investment_assistant.research_boundary import install

install()

if __name__ == "__mp_main__":
    # Each spawned child must install the quarterly calendar adapters before unpickling the work.
    import engine  # noqa: F401


def previous(q):
    return p.HOME / "initial" if q == p.FIRST else directory(p.before(q))


def directory(q, version=None):
    if q == "initial":
        return p.HOME / q
    p.bounds(q)
    if q < p.FIRST:
        raise ValueError("before initial decision")
    root = p.HOME / q
    published = root / "current.json"
    v = version or (p.read(published)["revision"] if published.exists() else 1)
    if type(v) is not int or v < 1:
        raise ValueError("invalid revision")
    return root / f"r{v}"


def validate(folder):
    seal = p.read(folder / "seal.json")
    for name, h in seal.items():
        if p.sha(folder / name) != h:
            raise ValueError("sealed evidence changed " + name)
        if name.startswith("steps/"):
            for k, digest in p.read(folder / name).items():
                if p.sha(folder / k) != digest:
                    raise ValueError("changed step " + k)
    delivery.publication(folder)


def status(folder):
    if (folder / "seal.json").exists():
        validate(folder)
        if (folder / "publication/receipt.json").exists():
            delivery.verify_receipt(folder, p.read(folder / "publication/receipt.json"))
            return "published"
        return "awaiting_publication"
    if (folder / "request.json").exists():
        return "interrupted"
    return "missing"


def pending(today):
    for q in p.due(today):
        if status(directory(q)) != "published":
            return q
    return None


def info(today):
    return dict(
        date=str(today),
        initial=status(directory("initial")),
        september_archive=delivery.initial_archive_status(directory("initial") / "publication"),
        next_due=pending(today),
        quarters={q: status(directory(q)) for q in p.due(today)},
    )


@contextmanager
def locked():
    p.HOME.mkdir(exist_ok=True, parents=True)
    with (p.HOME / "quarter.lock").open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as ex:
            raise ValueError("a quarterly job is already running") from ex
        yield


def contract(q, prior):
    files = [
        *p.HERE.glob("*.py"),
        p.settings_path(),
        *p.HERE.parent.glob("static-allocation-v1[78]/*.py"),
        p.ROOT / "scripts/run_static_research.py",
        *p.ROOT.glob("src/investment_assistant/static_*.py"),
    ]
    return dict(
        quarter=q,
        end=str(p.bounds(q)[1]),
        previous=p.sha(prior / "seal.json"),
        files={str(f.relative_to(p.ROOT)): p.sha(f) for f in sorted(files)},
    )


def execute(args, today):
    action = args.operation
    if action == "status":
        return info(today)
    q = args.period or pending(today)
    if not q:
        return info(today)
    where = directory(q, args.revision)
    state = status(where)
    if action in ("archive", "links", "gate", "receipt"):
        validate(where)
        pub = where / "publication"
        if action == "archive":
            prev = directory(q, args.revision - 1) if args.revision and args.revision > 1 else previous(q)
            return delivery.archive_plan(where, prev)
        if action == "links":
            delivery.archived_bodies(pub)
            return dict(paths=[str(pub / (k + ".archive.md")) for k in delivery.TITLES])
        if action == "gate":
            return delivery.publication_progress(pub)
    if action == "receipt":
        delivery.accept(where, p.read(where / "publication/proof.json"))
        if q != "initial":
            p.save(where.parent / "current.json", dict(revision=int(where.name[1:]), seal=p.sha(where / "seal.json")))
        pin(p.ROOT / "data/artifact-store", "static-quarter-" + q + "-" + where.name, where / "seal.json")
        return dict(period=q, status=status(where))
    if state in ("published", "awaiting_publication"):
        return dict(
            period=q, status=state, path=str(where / "publication"), decision=p.read(where / "book.json")["decision"]
        )
    if q == "initial":
        raise ValueError("initial decision is missing")
    if args.revision and args.revision > 1:
        if not args.reason or status(directory(q, args.revision - 1)) != "published":
            raise ValueError("provide revision reason and a completed predecessor")
        if (p.HOME / p.after(q)).exists():
            raise ValueError("replay as a separate study, do not replace a quarter with live descendants")
    elif action != "preflight" and pending(today) != q:
        raise ValueError("run earliest missing quarter first")
    prior = previous(q)
    from engine import market_end

    cut = p.bounds(q)[1]
    proposal = contract(q, prior) if (prior / "seal.json").exists() else None
    if action == "preflight":
        return dict(
            period=q,
            state=state,
            markets=market_end(cut),
            closed=today > cut,
            prior=status(prior),
            inputs=p.fingerprint(proposal),
            siyuan_ready=(p.HOME / "targets.json").is_file(),
        )
    if action == "report":
        if not (where / "book.json").exists():
            raise ValueError("finish computation first")
        from reports import render

        render(where)
        return dict(status="report_generated", path=str(where / "publication"))
    if today <= cut or status(prior) != "published":
        raise ValueError("wait for quarter close and previous report")
    if not proposal:
        raise ValueError("missing predecessor")
    if not args.authorize_full_search:
        raise ValueError("explicit full search authorization required")
    if state == "interrupted" and action != "resume":
        raise ValueError("resume the existing study")
    if state == "missing" and action != "run":
        raise ValueError("no interrupted study")
    request = where / "request.json"
    if state == "missing":
        p.save(request, dict(plan=proposal, started=p.now(), reason=args.reason))
    elif p.read(request)["plan"] != proposal:
        raise ValueError("research inputs or code changed; preserve the current directory")
    if not (where / "settings.json").exists():
        p.write(where / "settings.json", (p.settings_path()).read_text())
    if p.sha(where / "settings.json") != p.sha(p.settings_path()):
        raise ValueError("invalid settings")
    import study

    with job(p.ROOT / "data/artifact-store", "quarter-" + q, 2 * 1024**3):
        study.run(where, q, prior, args.workers)
    return dict(
        status=status(where),
        period=q,
        decision=p.read(where / "book.json")["decision"],
        path=str(where / "publication"),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "operation", choices=["allocation", "status", "preflight", "run", "resume", "report", "archive", "links", "gate", "receipt"]
    )
    parser.add_argument("--init", action="store_true", help="allocation 专用，创建本机目标配置，保留已有文件")
    parser.add_argument("--period")
    parser.add_argument("--revision", type=int)
    parser.add_argument("--reason")
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=6)
    parser.add_argument("--authorize-full-search", action="store_true")
    args = parser.parse_args()
    if args.operation == "allocation":
        try:
            result = allocation(initialize=args.init)
        except FileExistsError:
            parser.error("data/private/allocation.json 已存在，请直接编辑该文件")
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.init:
        parser.error("--init 仅用于 allocation")
    today = datetime.now(p.ZONE).date()
    if args.operation in ("status", "preflight"):
        result = execute(args, today)
    else:
        with locked():
            result = execute(args, today)
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
