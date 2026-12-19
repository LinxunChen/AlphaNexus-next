"""Inspect staged Git objects, including the decoded bodies of compressed evidence."""
import argparse
import gzip
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_SIZE = 80 * 1024**2
LOCAL_DEFAULTS = set(json.loads((ROOT / "config/methods/defaults.json").read_bytes()))
PRIVATE_FILE = re.compile(
    r"^research/static-allocation-quarterly/settings\.json$|(?:^|/)(?:quarterly-local\.md|quarterly-archive\.json)$|"
    r"^config/factor-library/(?:originals/|local-)|^research/assets/[^/]+/(?:current\.json|experiments(?:/|\.jsonl)|lessons\.jsonl)|"
    r"^(?:data|\.scratch|\.venv|config/private|config/secrets)/|(?:^|/)(?:\.env(?:\..+)?|"
    r"secrets\.json|credentials\.json|runtime-settings\.json|quarterly-publication\.json|"
    r"[^/]+\.(?:sqlite3?|db|key|pem|pfx|p12|bundle|tar|zip|local\.json))$",
    re.I,
)
IDENTITY = re.compile(
    rb"/(?:Users|home)/[^/|\r\n]{1,128}/|[A-Za-z]:\\Users\\|siyuan://[a-z]+/"
    rb"|\b[0-9]{14}-[a-z0-9]{7}\b|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    rb"|com\.(?!example\.)[\w-]+\.alphanexus-next\."
    rb"|\b[\w.+-]{1,70}@(?!example\.(?:com|org|net)\b)[\w.-]+\.[a-z]{2,}",
    re.I,
)
SECRET = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|github_pat_[a-z0-9_]{20,}|gh[pousr]_[a-z0-9]{30,}"
    rb"|\bsk-[a-z0-9_-]{24,}|(?:AKIA|ASIA)[A-Z0-9]{16}|https?://[^/\s:@]+:[^/\s@]+@"
    rb"|(?:token|api_?key|password|secret)['\x22]?\s*[:=]\s*['\x22][a-z0-9._+/=-]{12,}['\x22]"
    rb"|\bBearer\s+[a-z0-9._+/=-]{16,}|[?&](?:token|key|password|api_key)=[\w+/=-]{10,}",
    re.I,
)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def problem(name, raw):
    if name in LOCAL_DEFAULTS or PRIVATE_FILE.search(name):
        return "本机文件"
    if name.endswith(".gz") or raw.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as file:
            raw = file.read(MAX_SIZE + 1)
    if len(raw) > MAX_SIZE or b"\0" in raw:
        return "需要单独检查的大文件或二进制内容"
    data = os.fsencode(name) + b"\n" + raw
    # Implementation digests are not API credentials.
    data = re.sub(rb'(fred_api\.py:_api_key|tiingo_prices\.py:Token)"\s*:\s*"[a-f0-9]{64}"', b"AST_SHA", data)
    if SECRET.search(data):
        return "疑似凭据"
    if IDENTITY.search(data):
        return "疑似设备路径、私人标识或邮箱"
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--staged", action="store_true", help="仅检查本次将提交的文件和作者邮箱")
    args = parser.parse_args()
    if args.staged:
        for key in ["GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"]:
            if not re.search(rb"<[^<>@\s]+@users\.noreply\.github\.com>", git("var", key)):
                raise SystemExit("请为本仓库设置自己的 GitHub noreply 邮箱")
        selected = set(git("diff", "--cached", "--name-only", "--diff-filter=ACMRT", "--no-renames", "-z").split(b"\0"))
    else:
        selected = None
    # A forced add of an ignored receipt is still private, even if it contains only numbers.
    names = git("ls-files", "-z")
    ignored = subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "--no-index", "-z", "--stdin"],
        input=names, cwd=ROOT, stdout=subprocess.PIPE,
    )
    if ignored.returncode not in (0, 1) or ignored.stdout:
        raise SystemExit("发现强制跟踪的本机文件或无法核验忽略规则，停止分享")
    count = failures = 0
    with subprocess.Popen(["git", "cat-file", "--batch"], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as cat:
        for entry in git("ls-files", "--stage", "-z").split(b"\0"):
            if not entry:
                continue
            meta, path = entry.split(b"\t", 1)
            if selected is not None and path not in selected:
                continue
            mode, oid, stage = meta.split()
            if mode not in (b"100644", b"100755") or stage != b"0":
                raise SystemExit("不发布链接、子模块或尚未合并的内容")
            name = os.fsdecode(path)
            cat.stdin.write(oid + b"\n")
            cat.stdin.flush()
            current, kind, size = cat.stdout.readline().split()
            if current != oid or kind != b"blob" or int(size) > MAX_SIZE:
                raise SystemExit("不支持的对象或文件过大")
            raw = cat.stdout.read(int(size))
            if len(raw) != int(size) or cat.stdout.read(1) != b"\n":
                raise SystemExit("未读到完整文件")
            count += 1
            reason = problem(name, raw)
            if reason:
                failures += 1
                print(reason, name if not problem(name, b"") else oid[:12].decode(), file=sys.stderr)
        cat.stdin.close()
        if cat.wait():
            raise SystemExit("Git 对象读取失败")
    print(f"已检查 {count} 个文件，需核对 {failures} 个")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
