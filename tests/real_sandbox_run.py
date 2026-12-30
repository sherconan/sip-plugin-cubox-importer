#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用真实 Cubox 账号在沙箱里跑插件（只读、调用次数有上限、不写你的 Sip 数据）。

请求经过本机的转发代理：只把域名换成 127.0.0.1，路径、请求体和凭据原样转给 Cubox，
这样可以数清调用次数、到上限就停。输出里不打印标题、正文、划线内容或凭据。

用法：
    CUBOX_API_LINK_FILE=/path/to/api_link.txt python3 tests/real_sandbox_run.py
环境变量：
    SIP_CLI      支持 importer 的 sip-cli（默认 /tmp/sip-rust/target/debug/sip-cli）
    MAX_CALLS    最多转发多少次请求（默认 40）
    META_ROUNDS  只同步元数据时最多跑几轮（默认 6）
    FULL_ROUNDS  再打开正文和标注后最多跑几轮（默认 2）
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIP_CLI = os.environ.get("SIP_CLI", "/tmp/sip-rust/target/debug/sip-cli")
MAX_CALLS = int(os.environ.get("MAX_CALLS", "40"))
META_ROUNDS = int(os.environ.get("META_ROUNDS", "6"))
FULL_ROUNDS = int(os.environ.get("FULL_ROUNDS", "2"))
PORT = int(os.environ.get("PROXY_PORT", "18788"))
HOSTS = ("cubox.pro", "cubox.cc")
PROXY = {"base": None, "count": 0, "log": []}


def read_link():
    link = os.environ.get("CUBOX_API_LINK", "").strip()
    path = os.environ.get("CUBOX_API_LINK_FILE", "").strip()
    if not link and path:
        with open(path, encoding="utf-8") as f:
            link = f.read().strip()
    return link


def parse_link(raw):
    m = re.match(r"^https?://([A-Za-z0-9.-]+)/c/api/save/([A-Za-z0-9_-]+)$", raw.strip())
    if m:
        host = m.group(1).lower()
        if any(host == h or host.endswith("." + h) for h in HOSTS):
            return "https://" + host, m.group(2)
    if re.match(r"^[A-Za-z0-9_-]+$", raw.strip()):
        return "https://cubox.pro", raw.strip()
    raise SystemExit("API 链接格式不对：应为 https://cubox.pro/c/api/save/<token> 或裸 token")


class Proxy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.forward("GET")

    def do_POST(self):
        self.forward("POST")

    def reply(self, status, raw):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def forward(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        PROXY["count"] += 1
        PROXY["log"].append(method + " " + self.path.split("?")[0])
        if PROXY["count"] > MAX_CALLS:
            return self.reply(429, json.dumps({"code": 429, "message": "local budget"}).encode("utf-8"))
        req = urllib.request.Request(PROXY["base"] + self.path, data=body, method=method)
        auth = self.headers.get("Authorization")
        if auth:
            req.add_header("Authorization", auth)
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except Exception as e:  # noqa: BLE001
            return self.reply(502, json.dumps({"code": 502, "message": "proxy " + type(e).__name__}).encode("utf-8"))
        self.reply(status, raw)


def make_test_copy(root):
    dst = os.path.join(root, "cubox-importer")
    shutil.copytree(PLUGIN_DIR, dst, ignore=shutil.ignore_patterns("tests", "__pycache__", ".git"))
    manifest_path = os.path.join(dst, "manifest.json")
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    manifest["permissions"]["domains"] = ["127.0.0.1"]
    manifest["permissions"]["localNetwork"] = True
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    script_path = os.path.join(dst, "main.js")
    with open(script_path, encoding="utf-8") as f:
        src = f.read()
    needle = '"https://" + cfg.server + path'
    assert needle in src, "main.js 里的请求地址写法变了，测试副本需要同步修改"
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(src.replace(needle, '"http://127.0.0.1:%d" + path' % PORT))
    return dst


def run_batch(plugin_dir, data_dir, config, cursor, secret):
    cmd = [SIP_CLI, "plugin", "test", plugin_dir, "--action", "importBatch",
           "--config", json.dumps(config, ensure_ascii=False),
           "--input", json.dumps({"cursor": cursor, "limit": 100}),
           "--data-dir", data_dir, "--json"]
    before = PROXY["count"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    out = p.stdout.strip()
    obj = None
    if out:
        start = out.find("{")
        if start >= 0:
            try:
                obj = json.loads(out[start:])
            except ValueError:
                obj = None
    text = (p.stdout + p.stderr).replace(secret, "***").strip()
    data = (obj or {}).get("data") or {}
    print("  ok=%s 契约=%s 文章 %d 篇、划线 %d 条、还有=%s、请求 %d 次" % (
        (obj or {}).get("ok"), (obj or {}).get("contractOk"),
        len(data.get("articles") or []), len(data.get("highlights") or []),
        data.get("hasMore"), PROXY["count"] - before))
    if data.get("message"):
        print("  提示：%s" % data["message"].replace(secret, "***"))
    if p.returncode != 0 or not obj:
        print("  执行失败（退出码 %s）：%s" % (p.returncode, text[-400:]))
    return data, data.get("nextCursor")


def summarize_full(data):
    articles = data.get("articles") or []
    highlights = data.get("highlights") or []
    kinds = Counter("markdown" if a.get("markdown") else "html" if a.get("html") else "仅元数据" for a in articles)
    print("  正文形态：%s" % dict(kinds))
    print("  文章字段缺失：标题 %d、链接 %d、publishedAt %d" % (
        sum(1 for a in articles if not a.get("title")),
        sum(1 for a in articles if not a.get("url")),
        sum(1 for a in articles if not a.get("publishedAt"))))
    if highlights:
        print("  划线颜色：%s；带笔记 %d 条；缺 createdAt %d 条；缺文章链接 %d 条" % (
            dict(Counter(h.get("color") for h in highlights)),
            sum(1 for h in highlights if h.get("note")),
            sum(1 for h in highlights if not h.get("createdAt")),
            sum(1 for h in highlights if not h.get("sourceUrl"))))


def main():
    raw = read_link()
    if not raw:
        print("没有找到 API 链接：请设置 CUBOX_API_LINK_FILE 或 CUBOX_API_LINK")
        return 2
    if not os.path.exists(SIP_CLI):
        print("找不到 sip-cli：" + SIP_CLI)
        return 2
    base, token = parse_link(raw)
    PROXY["base"] = base
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = tempfile.mkdtemp(prefix="cubox-real-")
    plugin_dir = make_test_copy(root)
    data_dir = os.path.join(root, "data")
    os.makedirs(data_dir, exist_ok=True)
    print("服务器：%s；请求上限 %d 次\n" % (base, MAX_CALLS))

    common = {"cuboxApiLink": raw, "folderAsTag": True, "includeInsight": False,
              "pageSize": 50, "folderFilter": [], "tagFilter": []}

    print("第一阶段：只同步元数据（最多 %d 轮）" % META_ROUNDS)
    cursor = None
    for i in range(META_ROUNDS):
        data, cursor = run_batch(plugin_dir, data_dir, dict(common, fetchContent=False, fetchHighlights=False), cursor, token)
        if not data or not data.get("hasMore") or PROXY["count"] >= MAX_CALLS:
            break

    print("\n第二阶段：打开正文和标注（最多 %d 轮）" % FULL_ROUNDS)
    for i in range(FULL_ROUNDS):
        if PROXY["count"] >= MAX_CALLS:
            print("  已到请求上限，停止")
            break
        data, cursor = run_batch(plugin_dir, data_dir, dict(common, fetchContent=True, fetchHighlights=True), cursor, token)
        if not data:
            break
        summarize_full(data)
        if not data.get("hasMore"):
            break

    print("\n共转发 %d 次请求：%s" % (PROXY["count"], dict(Counter(PROXY["log"]))))
    server.shutdown()
    shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
