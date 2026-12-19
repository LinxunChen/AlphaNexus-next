"""Restricted numeric research methods. One feature vector at a time, labels only at fit time."""

import ast
import hashlib
import json
import math
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

DRIVER = """import json, resource, sys, math, statistics
resource.setrlimit(resource.RLIMIT_CPU,(15,16))
resource.setrlimit(resource.RLIMIT_FSIZE,(0,0))
code, training=json.loads(sys.stdin.readline())
allowed={k:vars(__import__('builtins'))[k] for k in 'len abs min max sum sorted enumerate range zip list tuple round float int bool all any dict reversed pow'.split()}
scope=dict(__builtins__=allowed,math=math,statistics=statistics)
exec(code,scope)
model=scope['fit'](training)
for line in sys.stdin:
    print(json.dumps(scope['predict'](model,json.loads(line)),allow_nan=False),flush=True)
"""


def source(raw):
    if len(raw) > 32768:
        raise ValueError("研究方法超过 32 KiB")
    tree = ast.parse(raw)
    if not all(isinstance(x, ast.FunctionDef) for x in tree.body) or {x.name for x in tree.body} != {"fit", "predict"}:
        raise ValueError("研究方法只能定义 fit 和 predict")
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef, ast.Global, ast.Nonlocal))
            or (isinstance(node, ast.Attribute) and node.attr.startswith("_"))
            or (
                isinstance(node, ast.Name)
                and (node.id.startswith("_") or node.id in {"open", "exec", "eval", "globals", "locals"})
            )
        ):
            raise ValueError("研究方法越权")
    return hashlib.sha256(ast.dump(tree).encode()).hexdigest()


def predict(raw, training, features):
    source(raw)
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
        raise RuntimeError("缺少系统级隔离")
    exe = Path(sys.executable).resolve()
    allowed = " ".join(
        "(subpath " + json.dumps(str(p)) + ")"
        for p in (exe.parents[1], "/System", "/usr/lib", "/usr/share", "/Library/Apple")
    )
    profile = (
        "(version 1)(deny default)(allow process-exec (literal "
        + json.dumps(str(exe))
        + '))(allow sysctl-read)(allow file-read-metadata)(allow file-read* (literal "/") (literal "/dev/null") '
        + allowed
        + ")"
    )
    with (
        tempfile.TemporaryDirectory() as temp,
        subprocess.Popen(
            ["/usr/bin/sandbox-exec", "-p", profile, str(exe), "-I", "-B", "-S", "-c", DRIVER],
            cwd=temp,
            env={"HOME": temp, "TMPDIR": temp},
            close_fds=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as p,
    ):
        timer = threading.Timer(30, p.kill)
        timer.start()

        def send(data):
            p.stdin.write((json.dumps(data, allow_nan=False) + "\n").encode())
            p.stdin.flush()

        try:
            send([raw, training])
            values = []
            for row in features:
                send(row)
                line = p.stdout.readline(128)
                if not line.endswith(b"\n"):
                    raise ValueError("方法异常退出、超时或输出过长")
                value = json.loads(line)
                if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 10:
                    raise ValueError("量化评分越界")
                values.append(value)
            p.stdin.close()
            if p.wait() != 0 or p.stdout.read(1):
                raise ValueError("研究进程异常")
            return values
        finally:
            timer.cancel()
            if p.poll() is None:
                p.kill()


class Method:
    horizon = 12
    sampling = "monthly_weight"
    window = 0
    auxiliary = 0

    def __init__(self, raw, digest):
        if source(raw) != digest:
            raise ValueError("方法与登记不符")
        self.code = raw
        self.digest = digest

    def train(self, X, y, cols):
        import pandas as pd

        examples = list(zip(X.tolist(), y.tolist(), strict=True))

        def apply(frame):
            valid = frame[cols].dropna()
            values = predict(self.code, examples, valid.to_numpy().tolist())
            return pd.Series(values, index=valid.index, dtype=float).reindex(frame.index)

        return apply, dict(method=self.digest, trained=len(examples))
