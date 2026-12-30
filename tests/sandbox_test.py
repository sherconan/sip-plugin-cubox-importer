#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cubox 导入器的真实沙箱测试（Rust Boa）。

做法：把插件复制一份到临时目录，只改两处——域名白名单换成 127.0.0.1、请求地址指向本地 mock 的
Cubox 接口——然后用 `sip-cli plugin test` 在真实沙箱里逐个动作执行，断言返回数据和请求次数。
生产用的 manifest 和 main.js 不会被改动。

用法：
    SIP_CLI=/path/to/sip-cli python3 tests/sandbox_test.py
"""

import json
import inspect
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIP_CLI = os.environ.get("SIP_CLI", "/tmp/sip-rust/target/debug/sip-cli")
PORT = int(os.environ.get("MOCK_PORT", "18787"))
TOKEN = "testtoken123"
TZ8 = timezone(timedelta(hours=8))
NOW = datetime.now(timezone.utc)
MAX_HTTP_CALLS = 16
READ_PATHS = {
    "/c/api/cli/folder/list",
    "/c/api/cli/tag/list",
    "/c/api/cli/card/filter",
    "/c/api/cli/card/detail",
    "/c/api/cli/annotation/filter",
}


# ---------- 时间格式 ----------

def cubox_time(dt, colon=False):
    d = dt.astimezone(TZ8)
    off = "+08:00" if colon else "+0800"
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + "%03d" % (d.microsecond // 1000) + off


TIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:?\d{2})?$"
)


def parse_time(s):
    m = TIME_RE.match(s.strip())
    if not m:
        raise ValueError("无法解析时间：" + s)
    y, mo, d, h, mi, se = (int(m.group(i)) for i in range(1, 7))
    ms = int((m.group(7) or "0").ljust(3, "0")[:3])
    off = m.group(8)
    if off in (None, "", "Z"):
        tz = timezone.utc
    else:
        sign = -1 if off[0] == "-" else 1
        digits = off[1:].replace(":", "")
        tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))
    return datetime(y, mo, d, h, mi, se, ms * 1000, tzinfo=tz)


def at(y, mo, d, h, mi, colon=False):
    return cubox_time(datetime(y, mo, d, h, mi, tzinfo=TZ8), colon)


# ---------- mock 数据 ----------

FOLDERS = [
    {"id": "f0", "nested_name": "技术", "name": "技术", "parent_id": None},
    {"id": "f1", "nested_name": "技术/前端", "name": "前端", "parent_id": "f0"},
    {"id": "f2", "nested_name": "技术/AI", "name": "AI", "parent_id": "f0"},
    {"id": "f3", "nested_name": "生活", "name": "生活", "parent_id": None},
    {"id": "fu", "nested_name": "未分类", "name": "未分类", "parent_id": None, "uncategorized": True},
]
TAGS = [
    {"id": "t1", "nested_name": "AI", "name": "AI", "parent_id": None},
    {"id": "t2", "nested_name": "读书", "name": "读书", "parent_id": None},
    {"id": "t3", "nested_name": "前端", "name": "前端", "parent_id": None},
    {"id": "t4", "nested_name": "随笔", "name": "随笔", "parent_id": None},
]
TAG_NAME = {t["id"]: t["name"] for t in TAGS}
FOLDER = {f["id"]: f for f in FOLDERS}


ANNOTATIONS = []


def make_ann(aid, card_id, text, note, color, hours_ago, image_url="", edited_after_hours=0):
    """标注列表里的条目。edited_after_hours 模拟编辑过笔记：update_time 比 create_time 晚。"""
    t = cubox_time(NOW - timedelta(hours=hours_ago))
    u = cubox_time(NOW - timedelta(hours=hours_ago - edited_after_hours)) if edited_after_hours else t
    ann = {
        "id": aid, "text": text, "note": note, "image_url": image_url,
        "color": color, "card_id": card_id, "create_time": t, "update_time": u,
    }
    ANNOTATIONS.append(ann)
    return ann


def detail_ann(a):
    """卡片详情里的标注：真实接口没有 card_id 和 update_time，多一个 cubox_url。"""
    out = {k: v for k, v in a.items() if k not in ("card_id", "update_time")}
    out["cubox_url"] = "https://cubox.pro/web/annotation/" + a["id"]
    return out


def make_card(cid, title, tags, folder_id, created, content, annotations=None,
              starred=False, insight=None, author=""):
    card = {
        "id": cid, "title": title, "description": title + " 的摘要",
        "article_title": title + "（原标题）", "domain": "example.com", "read": False,
        "starred": starred, "archived": False, "tags": tags,
        "folder": {k: v for k, v in FOLDER[folder_id].items() if k != "nested_name"} if folder_id else None,
        "url": "https://example.com/" + cid, "create_time": created, "update_time": created,
        "content": content, "author": author, "annotations": [detail_ann(a) for a in (annotations or [])],
    }
    if insight:
        card["insight"] = insight
    return card


CARDS = [
    make_card("c7", "第七篇：Markdown 正文", ["AI", "读书"], "f2", at(2026, 12, 29, 10, 0),
              "# 第七篇\n\n这是**正文**。\n\n- 列表项\n",
              [make_ann("a7a", "c7", "读书笔记的价值在于重读。", "好句", "Yellow", 2, edited_after_hours=1),
               make_ann("a7b", "c7", "Second highlight.", "", "Blue", 30)],
              starred=True, author="作者甲"),
    make_card("c6", "第六篇：HTML 正文", ["前端"], "f1", at(2026, 12, 28, 9, 30, colon=True),
              "<p>第六篇正文</p>\n<p>第二段</p>",
              [make_ann("a6a", "c6", "HTML 正文里的一句话。", "", "Pink", 3)]),
    make_card("c5", "第五篇：无正文", [], None, at(2026, 12, 27, 8, 0), "", []),
    make_card("c4", "第四篇", ["AI"], "f2", at(2026, 12, 26, 7, 0), "第四篇的正文。\n",
              [make_ann("a4a", "c4", "第四篇的划线。", "我的笔记", "Purple", 40, edited_after_hours=2),
               make_ann("a4b", "c4", "", "", "Green", 41, image_url="https://example.com/img.png")],
              insight={"id": "i4", "summary": "AI 摘要内容", "qas": [{"q": "问题？", "a": "回答。"}]}),
    make_card("c3", "第三篇", ["随笔"], "f3", at(2026, 12, 25, 6, 0), "第三篇的正文。\n", []),
    make_card("c2", "第二篇", [], "f1", at(2026, 12, 24, 5, 0), "第二篇的正文。\n",
              [make_ann("a2a", "c2", "第二篇的划线。", "", "Green", 50)]),
    make_card("c1", "第一篇", ["AI", "读书"], "f2", at(2026, 12, 23, 4, 0), "第一篇的正文。\n", []),
]

STATE = {
    "requests": [],      # "METHOD path"
    "bodies": [],        # (path, body)
    "cards": CARDS,
    "annotations": ANNOTATIONS,
    "inject_429": set(),  # 详情接口返回 429 的卡片 ID
    "card_errors": {},    # 卡片 ID -> (http_status, json_body)
}


def list_cards():
    return STATE["cards"]


def list_annotations():
    return sorted(STATE["annotations"], key=lambda a: (a["create_time"], a["id"]), reverse=True)


def after_cursor(items, last_id):
    if not last_id:
        return items
    for i, it in enumerate(items):
        if it["id"] == last_id:
            return items[i + 1:]
    return []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method):
        u = urlparse(self.path)
        body = self._read_body() if method == "POST" else None
        STATE["requests"].append(method + " " + u.path)
        if body is not None:
            STATE["bodies"].append((u.path, body))
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self._send(401, {"code": 401, "message": "unauthorized"})

        if u.path == "/c/api/cli/folder/list":
            return self._send(200, {"code": 200, "message": "ok", "data": FOLDERS})
        if u.path == "/c/api/cli/tag/list":
            return self._send(200, {"code": 200, "message": "ok", "data": TAGS})

        if u.path == "/c/api/cli/card/detail":
            cid = (parse_qs(u.query).get("id") or [""])[0]
            if cid in STATE["inject_429"]:
                return self._send(429, {"code": 429, "message": "too many requests"})
            if cid in STATE["card_errors"]:
                status, payload = STATE["card_errors"][cid]
                return self._send(status, payload)
            for c in list_cards():
                if c["id"] == cid:
                    return self._send(200, {"code": 200, "message": "ok", "data": c})
            return self._send(200, {"code": 404, "message": "card not found"})

        if u.path == "/c/api/cli/card/filter" and method == "POST":
            items = list(list_cards())
            if body.get("folder_filters"):
                items = [c for c in items if c["folder"] and c["folder"]["id"] in body["folder_filters"]]
            if body.get("tag_filters"):
                names = [TAG_NAME[i] for i in body["tag_filters"] if i in TAG_NAME]
                items = [c for c in items if any(t in names for t in c["tags"])]
            items = after_cursor(items, body.get("last_card_id"))
            page = items[: int(body.get("limit") or 50)]
            slim = [{k: v for k, v in c.items() if k not in ("content", "annotations", "insight", "author")}
                    for c in page]
            return self._send(200, {"code": 200, "message": "ok", "data": slim})

        if u.path == "/c/api/cli/annotation/filter" and method == "POST":
            items = list_annotations()
            if body.get("start_time"):
                start = parse_time(body["start_time"])
                items = [a for a in items if parse_time(a["create_time"]) >= start]
            items = after_cursor(items, body.get("last_annotation_id"))
            page = items[: int(body.get("limit") or 50)]
            return self._send(200, {"code": 200, "message": "ok", "data": page})

        return self._send(404, {"code": 404, "message": "not found"})


# ---------- 测试脚手架 ----------

CTX = {"test_dir": None, "data_dir": None}
BASE = {
    "cuboxApiLink": "https://cubox.pro/c/api/save/" + TOKEN,
    "fetchContent": True,
    "fetchHighlights": True,
    "folderAsTag": True,
    "includeInsight": False,
    "pageSize": 3,
    "folderFilter": [],
    "tagFilter": [],
}


def cfg(**overrides):
    c = dict(BASE)
    c.update(overrides)
    return c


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
    src = src.replace(needle, '"http://127.0.0.1:%d" + path' % PORT)
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(src)
    return dst


def run_action(action, config, payload=None):
    cmd = [SIP_CLI, "plugin", "test", CTX["test_dir"], "--action", action,
           "--config", json.dumps(config, ensure_ascii=False),
           "--data-dir", CTX["data_dir"], "--json"]
    if payload is not None:
        cmd += ["--input", json.dumps(payload, ensure_ascii=False)]
    before = len(STATE["requests"])
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    used = len(STATE["requests"]) - before
    out = p.stdout.strip()
    obj = None
    if out:
        start = out.find("{")
        if start >= 0:
            try:
                obj = json.loads(out[start:])
            except ValueError:
                obj = None
    return {
        "rc": p.returncode, "obj": obj, "data": (obj or {}).get("data"),
        "used": used, "raw": (p.stdout + p.stderr).strip(),
    }


def run_import(config, cursor=None):
    r = run_action("importBatch", config, {"cursor": cursor, "limit": 100})
    assert r["rc"] == 0, "importBatch 执行失败：" + r["raw"]
    assert r["obj"].get("contractOk") is True, "契约校验未通过：" + json.dumps(r["obj"], ensure_ascii=False)
    assert r["used"] <= MAX_HTTP_CALLS, "单次执行请求数 %d 超过上限" % r["used"]
    assert all(req.split(" ")[1] in READ_PATHS for req in STATE["requests"]), "出现了只读接口之外的请求"
    return r


def sync(config, cursor=None, max_runs=30):
    runs = []
    for _ in range(max_runs):
        r = run_import(config, cursor)
        runs.append(r)
        cursor = r["data"]["nextCursor"]
        if not r["data"]["hasMore"]:
            break
    else:
        raise AssertionError("同步没有在限定轮数内完成")
    return runs, cursor


def collect(runs):
    articles, highlights = {}, {}
    for r in runs:
        for a in r["data"]["articles"]:
            articles[a["id"]] = a
        for h in r["data"]["highlights"]:
            highlights[h["externalId"]] = h
    return articles, highlights


def state_of(cursor):
    return json.loads(cursor)


# ---------- 测试用例 ----------

def t_test_connection():
    r = run_action("testConnection", BASE)
    assert r["rc"] == 0 and r["obj"]["contractOk"] is True, r["raw"]
    assert r["data"]["ok"] is True
    assert "5 个收藏夹" in r["data"]["message"] and "4 个标签" in r["data"]["message"], r["data"]
    assert r["used"] == 2


def t_dynamic_options():
    r = run_action("listFolders", BASE)
    assert r["rc"] == 0, r["raw"]
    labels = [o["label"] for o in r["data"]["options"]]
    assert len(labels) == 5 and labels == sorted(labels), labels
    assert {o["value"] for o in r["data"]["options"]} == {f["id"] for f in FOLDERS}
    r = run_action("listTags", BASE)
    assert r["rc"] == 0 and len(r["data"]["options"]) == 4, r["raw"]


def t_config_errors():
    r = run_action("testConnection", cfg(cuboxApiLink=""))
    assert r["rc"] != 0 and "NOT_CONFIGURED" in r["raw"], r["raw"]
    r = run_action("testConnection", cfg(cuboxApiLink="https://evil.example.com/c/api/save/" + TOKEN))
    assert r["rc"] != 0 and "NOT_CONFIGURED" in r["raw"], r["raw"]
    r = run_action("testConnection", cfg(cuboxApiLink="https://cubox.pro/c/api/save/wrongtoken"))
    assert r["rc"] != 0 and "AUTH_EXPIRED" in r["raw"], r["raw"]
    r = run_action("testConnection", cfg(cuboxApiLink=TOKEN))  # 裸 token 也接受
    assert r["rc"] == 0 and r["data"]["ok"] is True, r["raw"]


def t_full_sync():
    runs, cursor = sync(BASE)
    articles, highlights = collect(runs)
    assert len(runs) == 4, [r["data"]["message"] for r in runs]
    assert set(articles) == {"cb-" + c["id"] for c in CARDS}, sorted(articles)
    a7, a6, a5 = articles["cb-c7"], articles["cb-c6"], articles["cb-c5"]
    assert a7["markdown"].startswith("# 第七篇") and "html" not in a7
    assert a6["html"].startswith("<p>第六篇正文</p>") and "markdown" not in a6
    assert "markdown" not in a5 and "html" not in a5
    assert a7["publishedAt"] == "2026-12-29T02:00:00.000Z", a7["publishedAt"]
    assert a6["publishedAt"] == "2026-12-28T01:30:00.000Z", a6["publishedAt"]
    assert a7["tags"] == ["AI", "读书", "技术/AI"], a7["tags"]
    assert a6["tags"] == ["前端", "技术/前端"], a6["tags"]
    assert a5["tags"] == []
    assert a7["bookmarked"] is True and a7["author"] == "作者甲"
    assert set(highlights) == {"cb-ann-a7a", "cb-ann-a7b", "cb-ann-a6a", "cb-ann-a4a", "cb-ann-a2a"}, sorted(highlights)
    h = highlights["cb-ann-a7a"]
    assert h["color"] == "yellow" and h["note"] == "好句"
    assert h["sourceUrl"] == "https://example.com/c7" and h["sourceTitle"] == "第七篇：Markdown 正文"
    assert h["createdAt"].endswith("Z") and h["positionOrder"] == 0
    assert highlights["cb-ann-a6a"]["color"] == "red"     # Pink 归到红色系
    assert highlights["cb-ann-a4a"]["color"] == "purple"
    assert "已同步到最新" in runs[-1]["data"]["message"], runs[-1]["data"]["message"]
    st = state_of(cursor)
    assert st["pending"] == [] and st["annPending"] == [] and st["annSince"]
    return cursor


def t_steady_state(cursor):
    r = run_import(BASE, cursor)
    d = r["data"]
    assert r["used"] == 3, r["used"]  # 头部扫描 + 尾部扫描 + 标注窗口
    assert d["articles"] == [] and d["highlights"] == [] and d["hasMore"] is False
    assert "已同步到最新" in d["message"]
    return r["data"]["nextCursor"]


def t_new_card(cursor):
    STATE["cards"].insert(0, make_card("c8", "第八篇：新收藏", ["随笔"], "f3",
                                       cubox_time(NOW - timedelta(minutes=5)), "第八篇的正文。\n", []))
    r = run_import(BASE, cursor)
    d = r["data"]
    ids = {a["id"] for a in d["articles"]}
    assert ids == {"cb-c8"}, ids
    assert d["articles"][0]["markdown"] == "第八篇的正文。"
    assert d["articles"][0]["tags"] == ["随笔", "生活"], d["articles"][0]["tags"]
    assert d["hasMore"] is False and "已同步到最新" in d["message"], d["message"]
    return r["data"]["nextCursor"]


def t_new_annotation(cursor):
    ann = make_ann("a9", "c3", "新增的划线。", "", "Green", 0)
    STATE["annotations"].append(ann)
    for c in STATE["cards"]:
        if c["id"] == "c3":
            c["annotations"].append(detail_ann(ann))
    r = run_import(BASE, cursor)
    d = r["data"]
    assert "cb-ann-a9" in {h["externalId"] for h in d["highlights"]}, d["highlights"]
    # 这一页标注刚好满页（a9、a7a、a6a），需要再执行一次翻完
    assert d["hasMore"] is True, d["message"]
    r2 = run_import(BASE, d["nextCursor"])
    assert r2["data"]["hasMore"] is False and r2["data"]["highlights"] == []
    return r2["data"]["nextCursor"]


def t_annotation_edited(cursor):
    for a in STATE["annotations"]:
        if a["id"] == "a7a":
            a["update_time"] = cubox_time(NOW - timedelta(minutes=1))
            a["note"] = "改过的笔记"
    for c in STATE["cards"]:
        if c["id"] == "c7":
            for a in c["annotations"]:
                if a["id"] == "a7a":
                    a["note"] = "改过的笔记"
    r = run_import(BASE, cursor)
    got = {h["externalId"]: h for h in r["data"]["highlights"]}
    assert "cb-ann-a7a" in got and got["cb-ann-a7a"]["note"] == "改过的笔记", r["data"]["message"]
    assert {a["id"] for a in r["data"]["articles"]} == {"cb-c7"}
    r2 = run_import(BASE, r["data"]["nextCursor"])
    assert r2["data"]["hasMore"] is False and r2["data"]["articles"] == []
    return r2["data"]["nextCursor"]


def t_folder_filter():
    runs, _ = sync(cfg(folderFilter=["f2"], pageSize=50))
    articles, highlights = collect(runs)
    assert set(articles) == {"cb-c7", "cb-c4", "cb-c1"}, sorted(articles)
    assert set(highlights) == {"cb-ann-a7a", "cb-ann-a7b", "cb-ann-a4a"}, sorted(highlights)


def t_tag_filter():
    runs, _ = sync(cfg(tagFilter=["t3"], pageSize=50))
    articles, highlights = collect(runs)
    assert set(articles) == {"cb-c6"}, sorted(articles)
    assert set(highlights) == {"cb-ann-a6a"}, sorted(highlights)


def t_metadata_only_then_enable():
    meta = cfg(fetchContent=False, fetchHighlights=False, pageSize=50)
    runs, cursor = sync(meta)
    articles, highlights = collect(runs)
    assert len(runs) == 2, [r["data"]["message"] for r in runs]
    assert len(articles) == len(STATE["cards"]) and highlights == {}
    assert all("markdown" not in a and "html" not in a for a in articles.values())
    assert state_of(cursor)["hlSkipped"] is True
    # 之后打开正文和标注：从同一个游标继续，先重新扫描
    r = run_import(cfg(pageSize=50), cursor)
    d = r["data"]
    assert "已重新扫描收藏以补齐正文和标注" in d["message"] and "开始补齐历史标注" in d["message"], d["message"]
    assert d["hasMore"] is True
    assert state_of(d["nextCursor"])["annFullScan"] is True
    runs2, cursor2 = sync(cfg(pageSize=50), d["nextCursor"])
    articles2, highlights2 = collect(runs2)
    assert all("markdown" in a or "html" in a or a["id"] == "cb-c5" for a in articles2.values())
    # 全量标注扫描把时间窗之外的旧标注也补上了
    assert "cb-ann-a2a" in highlights2 and "cb-ann-a9" in highlights2, sorted(highlights2)
    assert state_of(cursor2)["annFullScan"] is False and state_of(cursor2)["annSince"]


def t_insight():
    runs, _ = sync(cfg(includeInsight=True, pageSize=50))
    articles, _ = collect(runs)
    body = articles["cb-c4"]["markdown"]
    assert "## AI 摘要" in body and "AI 摘要内容" in body and "### 问题？" in body, body


def t_rate_limit():
    STATE["cards"].insert(0, make_card("c429", "限流测试", [], "f3",
                                       cubox_time(NOW - timedelta(minutes=1)), "限流测试正文。\n", []))
    STATE["inject_429"] = {"c429"}
    config = cfg(pageSize=50)
    r = run_import(config, None)
    d = r["data"]
    assert "限流" in d["message"] and d["hasMore"] is True, d["message"]
    assert state_of(d["nextCursor"])["pending"][0] == "c429"
    r2 = run_import(config, d["nextCursor"])
    assert "限流" in r2["data"]["message"] and state_of(r2["data"]["nextCursor"])["failCounts"] == {}
    STATE["inject_429"] = set()
    runs, cursor = sync(config, r2["data"]["nextCursor"])
    articles, _ = collect(runs)
    assert articles["cb-c429"]["markdown"] == "限流测试正文。"
    STATE["cards"] = [c for c in STATE["cards"] if c["id"] != "c429"]


def t_card_level_failure_is_skipped():
    STATE["cards"].insert(0, make_card("cbad", "坏卡片", [], "f3",
                                       cubox_time(NOW - timedelta(minutes=1)), "不会拿到。\n", []))
    STATE["card_errors"] = {"cbad": (200, {"code": 500, "message": "card error"})}
    config = cfg(pageSize=50)
    r1 = run_import(config, None)
    assert "拉取正文时中断" in r1["data"]["message"], r1["data"]["message"]
    assert state_of(r1["data"]["nextCursor"])["failCounts"] == {"$cbad": 1}
    r2 = run_import(config, r1["data"]["nextCursor"])
    assert state_of(r2["data"]["nextCursor"])["failCounts"] == {"$cbad": 2}
    r3 = run_import(config, r2["data"]["nextCursor"])
    st = state_of(r3["data"]["nextCursor"])
    assert st["skipped"] == ["cbad"] and st["failCounts"] == {} and st["pending"] == [], st
    assert "已跳过" in r3["data"]["message"], r3["data"]["message"]
    articles, _ = collect([r1, r2, r3])
    assert articles["cb-cbad"]["title"] == "坏卡片" and "markdown" not in articles["cb-cbad"]
    assert articles["cb-c8"].get("markdown") == "第八篇的正文。"
    STATE["cards"] = [c for c in STATE["cards"] if c["id"] != "cbad"]
    STATE["card_errors"] = {}


def t_bad_cursor_and_page_size():
    r = run_import(cfg(pageSize=500), "这不是 JSON")
    assert r["rc"] == 0 and len(r["data"]["articles"]) == min(50, len(STATE["cards"]))
    limits = [b.get("limit") for p, b in STATE["bodies"] if p == "/c/api/cli/card/filter"]
    assert limits and max(limits) == 50, limits  # 每页上限被夹到 50


TESTS = [
    ("连接测试", t_test_connection),
    ("动态选项（收藏夹 / 标签）", t_dynamic_options),
    ("配置错误提示", t_config_errors),
    ("首次全量同步", t_full_sync),
    ("空闲时再次同步", t_steady_state),
    ("新增收藏", t_new_card),
    ("新增标注", t_new_annotation),
    ("编辑过的标注重新同步", t_annotation_edited),
    ("按收藏夹筛选", t_folder_filter),
    ("按标签筛选", t_tag_filter),
    ("仅元数据后补正文", t_metadata_only_then_enable),
    ("附带 AI 摘要", t_insight),
    ("限流时中断并保留进度", t_rate_limit),
    ("坏卡片重试后跳过", t_card_level_failure_is_skipped),
    ("坏游标与每页上限", t_bad_cursor_and_page_size),
]


def main():
    if not os.path.exists(SIP_CLI):
        print("找不到 sip-cli：" + SIP_CLI)
        return 2
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = tempfile.mkdtemp(prefix="cubox-importer-test-")
    CTX["test_dir"] = make_test_copy(root)
    CTX["data_dir"] = os.path.join(root, "data")
    os.makedirs(CTX["data_dir"], exist_ok=True)
    print("插件副本：%s\nmock 接口：http://127.0.0.1:%d\n" % (CTX["test_dir"], PORT))

    failed = 0
    cursor = None
    for name, fn in TESTS:
        try:
            takes_cursor = len(inspect.signature(fn).parameters) > 0
            result = fn(cursor) if takes_cursor else fn()
            if isinstance(result, str):
                cursor = result
            print("PASS  " + name)
        except AssertionError as e:
            failed += 1
            print("FAIL  %s\n      %s" % (name, e))
        except Exception as e:  # noqa: BLE001
            failed += 1
            print("ERROR %s\n      %r" % (name, e))
    server.shutdown()
    shutil.rmtree(root, ignore_errors=True)
    print("\n%d/%d 通过" % (len(TESTS) - failed, len(TESTS)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
