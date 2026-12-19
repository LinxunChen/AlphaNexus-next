"""Check every reachable revision before publishing a single reviewed branch."""

import argparse
import os
import re
import subprocess
import sys

from check_share import MAX_SIZE, ROOT, git, problem

OID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")
IDENTITY = re.compile(rb"AlphaNexus <[A-Za-z0-9_.+-]+@users\.noreply\.github\.com> [0-9]+ [+-][0-9]{4}")
BRANCH = b"refs/heads/main"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def configured(name):
    result = subprocess.run(
        ["git", "config", "--local", "--get-all", "alphanexus." + name],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    values = result.stdout.splitlines()
    require(result.returncode == 0 and len(values) == 1 and values[0], "本仓库尚未登记发布许可")
    return values[0]


def proposed(lines, remote, address):
    require(remote == "origin" and os.fsencode(address) == configured("publishURL"), "发布目标未经登记")
    rows = [line.split() for line in lines]
    require(len(rows) == 1 and len(rows[0]) == 4, "一次只能发布一个分支")
    local, tip, target, previous = rows[0]
    require(target == local == BRANCH, "只允许从本地 main 发布到远端 main")
    require(OID.fullmatch(tip) and OID.fullmatch(previous) and len(tip) == len(previous), "无效的提交标识")
    require(tip.strip(b"0") and git("rev-parse", "--verify", BRANCH).strip() == tip, "本机分支不符")
    return tip, previous


def metadata(raw):
    headers, separator, text = raw.partition(b"\n\n")
    require(separator and text.strip(), "缺少提交说明")
    fields = [line.partition(b" ") for line in headers.splitlines()]
    for role in (b"author", b"committer"):
        values = [value for name, _, value in fields if name == role]
        require(len(values) == 1 and IDENTITY.fullmatch(values[0]), "提交身份须用公开别名和 GitHub 隐私邮箱")
    require(all(k in (b"tree", b"parent", b"author", b"committer") for k, _, _ in fields), "附加的提交元数据需单独审阅")
    require(not problem("commit-message", text), "提交说明含疑似私人信息")
    return [value for name, _, value in fields if name == b"parent"]


def check_entries(entries):
    paths = set()
    for mode, kind, oid, name in entries:
        require(kind == b"blob" and mode in (b"100644", b"100755"), "禁止链接或子模块")
        paths.add(name)
    result = subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "--no-index", "--stdin", "-z"],
        cwd=ROOT,
        input=b"".join(name + b"\0" for name in paths),
        stdout=subprocess.PIPE,
    )
    require(result.returncode in (0, 1) and not result.stdout, "历史中包含本机保留文件")
    with subprocess.Popen(
        ["git", "cat-file", "--batch"], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as cat:
        try:
            for _, _, oid, name in sorted(entries):
                cat.stdin.write(oid + b"\n")
                cat.stdin.flush()
                key, kind, size = cat.stdout.readline().split()
                require(key == oid and kind == b"blob" and int(size) <= MAX_SIZE, "对象类型或大小异常")
                raw = cat.stdout.read(int(size))
                require(len(raw) == int(size) and cat.stdout.read(1) == b"\n", "对象读取不完整")
                reason = problem(os.fsdecode(name), raw)
                require(not reason, f"历史对象 {oid[:12].decode()} 未通过检查，{reason}")
        finally:
            cat.stdin.close()
        require(cat.wait() == 0, "读取 Git 对象失败")


def audit(tip, root, previous=None):
    require(OID.fullmatch(tip) and OID.fullmatch(root), "无效的发布起点")
    require(git("rev-parse", "--is-shallow-repository").strip() == b"false", "需要完整克隆")
    require(git("rev-list", "--max-parents=0", tip).splitlines() == [root], "历史起点不符或混入其他历史")
    revisions = git("rev-list", "--parents", tip).splitlines()
    entries = set()
    for line in revisions:
        oid, *parents = line.split()
        require(metadata(git("cat-file", "commit", oid)) == parents, "提交父链与原件不符")
        for raw in git("ls-tree", "-r", "-z", oid).split(b"\0"):
            if raw:
                fields, path = raw.split(b"\t", 1)
                entries.add((*fields.split(), path))
    if previous and previous.strip(b"0"):
        require(previous in {line.split()[0] for line in revisions}, "拒绝覆盖不同的远端历史")
    check_entries(entries)
    print(f"通过检查，{len(revisions)} 个提交，{len(entries)} 个文件版本")


def main():
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hook", nargs=2, metavar=("REMOTE", "ADDRESS"))
    args = parser.parse_args()
    try:
        if args.hook:
            tip, previous = proposed(sys.stdin.buffer, *args.hook)
            audit(tip, configured("publishRoot"), previous)
        else:
            tip = git("rev-parse", "--verify", "HEAD").strip()
            (root,) = git("rev-list", "--max-parents=0", tip).splitlines()
            audit(tip, root)
    except (OSError, ValueError, EOFError, subprocess.SubprocessError) as exc:
        reason = (
            str(exc)
            if type(exc) is ValueError
            and str(exc).startswith(("本", "发布", "一次", "只允许", "历史", "提交", "需要", "附加", "拒绝", "禁止"))
            else "无法完整核验历史或对象"
        )
        raise SystemExit(f"停止发布。{reason}") from None


if __name__ == "__main__":
    main()
