"""Exercise the overview and the current catalog through the real HTTP and browser entry points."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.web import create_server  # noqa: E402


def check(db, *, now=None):
    server = create_server(db, port=0, as_of=now)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:" + str(server.server_port)
    chrome = (
        os.environ.get("CHROME_BIN")
        or shutil.which("chromium")
        or shutil.which("google-chrome")
        or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    )

    local_http = build_opener(ProxyHandler({}))

    def read(path):
        with local_http.open(url + path, timeout=180) as response:
            return response.read()

    def render(path):
        with tempfile.TemporaryDirectory(prefix="factor-check-") as profile:
            result = subprocess.run(
                [
                    chrome,
                    "--headless",
                    "--disable-gpu",
                    "--no-proxy-server",
                    "--disable-background-networking",
                    "--disable-extensions",
                    "--no-first-run",
                    "--user-data-dir=" + profile,
                    "--virtual-time-budget=12000",
                    "--dump-dom",
                    url + path,
                ],
                capture_output=True,
                text=True,
                timeout=200,
                check=True,
            )
        return result.stdout

    try:
        summary = json.loads(read("/api/factor-library?view=summary"))
        catalog = json.loads(read("/api/factor-library?view=catalog"))
        if not summary.get("version") or summary["version"] != catalog["version"]:
            raise ValueError("摘要与目录版本不一致")
        pairs = {(t["id"], c["id"]) for t in catalog["taxonomy"]["topics"] for c in t["children"]}
        for level, items in catalog["levels"].items():
            if len(items) != catalog["counts"][level]:
                raise ValueError("目录计数不一致：" + level)
            for item in items:
                if tuple(catalog["taxonomy"]["assignments"].get(item["id"], ())) not in pairs:
                    raise ValueError("因子分类缺失或无效：" + item["id"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            overview, directory = pool.map(render, ["/?tab=data", "/factor-library#taxonomy"])
        from bs4 import BeautifulSoup

        overview_dom = BeautifulSoup(overview, "html.parser")
        directory_dom = BeautifulSoup(directory, "html.parser")
        if (
            "暂时无法读取因子目录" in overview_dom.get_text()
            or "近期数据问题" not in overview_dom.get_text()
            or not overview_dom.select_one('a[href="/factor-library"]')
        ):
            raise ValueError("数据总览没有成功显示因子库")
        if (
            not directory_dom.select_one('#app a[href*="list"]')
            or catalog["version"] not in directory_dom.select_one(".date").get_text()
        ):
            raise ValueError("因子目录未在浏览器完成分类渲染")
        return dict(version=catalog["version"], counts=catalog["counts"], overview="rendered", taxonomy="rendered")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--at", type=datetime.fromisoformat)
    args = parser.parse_args()
    print(json.dumps(check(args.db.resolve(), now=args.at), ensure_ascii=False))
