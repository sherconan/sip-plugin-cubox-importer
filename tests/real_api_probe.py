#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用真实 Cubox 账号核对接口形态（只读，约十次调用）。

只打印字段名、条数、时间戳和布尔判断，不打印任何标题、正文、划线内容或凭据。

用法：
    CUBOX_API_LINK_FILE=/path/to/api_link.txt python3 tests/real_api_probe.py
    CUBOX_API_LINK='https://cubox.pro/c/api/save/<token>' python3 tests/real_api_probe.py
"""

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

TZ8 = timezone(timedelta(hours=8))
HOSTS = ("cubox.pro", "cubox.cc")
CALLS = []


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


def call(base, token, method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status, headers, raw = resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        status, headers, raw = e.code, dict(e.headers), e.read()
    CALLS.append((method, path.split("?")[0], status))
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError:
        payload = {"_non_json": True}
    return status, headers, payload


def data_of(payload):
    if not isinstance(payload, dict):
        return None, "返回不是 JSON 对象"
    if payload.get("_non_json"):
        return None, "返回不是 JSON"
    return payload.get("data"), "code=%r message=%r" % (payload.get("code"), str(payload.get("message"))[:80])


def fp(value):
    """标识的短指纹，方便对应但不泄露原文。"""
    return hashlib.sha1(str(value).encode("utf-8")).hexdigest()[:8]


def shape(obj):
    if isinstance(obj, dict):
        return {k: shape(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return ["%d 项" % len(obj)] + ([shape(obj[0])] if obj else [])
    if isinstance(obj, str):
        return "str(%d)" % len(obj)
    if isinstance(obj, bool):
        return "bool"
    if isinstance(obj, (int, float)):
        return "num"
    if obj is None:
        return "null"
    return type(obj).__name__


def first_last(items, key):
    vals = [it.get(key) for it in items if isinstance(it, dict) and isinstance(it.get(key), str)]
    return (vals[0], vals[-1]) if vals else (None, None)


def as_list(data):
    return data if isinstance(data, list) else []


def looks_like_html(text):
    return bool(re.match(r"^\s*<", text or "")) and bool(
        re.search(r"<(p|div|h[1-6]|ul|ol|table|blockquote|section|article)\b", text or "", re.I))


def main():
    raw = read_link()
    if not raw:
        print("没有找到 API 链接：请设置 CUBOX_API_LINK_FILE 或 CUBOX_API_LINK")
        return 2
    base, token = parse_link(raw)
    print("服务器：%s；token 长度：%d\n" % (base, len(token)))

    # 1) 收藏夹
    status, _, payload = call(base, token, "GET", "/c/api/cli/folder/list")
    folders, note = data_of(payload)
    folders = as_list(folders)
    print("[收藏夹] HTTP %s %s；%d 个；字段：%s" % (status, note, len(folders), json.dumps(shape(folders[0]) if folders else {}, ensure_ascii=False)))

    # 2) 标签
    status, _, payload = call(base, token, "GET", "/c/api/cli/tag/list")
    tags, note = data_of(payload)
    tags = as_list(tags)
    tag_name = {t.get("id"): t.get("name") for t in tags if isinstance(t, dict)}
    print("[标签] HTTP %s %s；%d 个；字段：%s" % (status, note, len(tags), json.dumps(shape(tags[0]) if tags else {}, ensure_ascii=False)))

    # 3) 卡片列表第一页
    status, _, payload = call(base, token, "POST", "/c/api/cli/card/filter", {"limit": 3})
    page1, note = data_of(payload)
    page1 = as_list(page1)
    t1_first, t1_last = first_last(page1, "create_time")
    print("[卡片第 1 页] HTTP %s %s；%d 条；首条 create_time=%s，末条=%s" % (status, note, len(page1), t1_first, t1_last))
    if page1:
        print("        字段：%s" % json.dumps(shape(page1[0]), ensure_ascii=False))
        print("        标签是字符串数组：%s；folder 是对象：%s" % (
            all(isinstance(c.get("tags"), list) and all(isinstance(t, str) for t in c["tags"]) for c in page1),
            all(isinstance(c.get("folder"), (dict, type(None))) for c in page1)))

    # 4) 卡片列表第二页（游标）
    page2 = []
    if page1:
        status, _, payload = call(base, token, "POST", "/c/api/cli/card/filter",
                                  {"limit": 3, "last_card_id": page1[-1].get("id")})
        page2, note = data_of(payload)
        page2 = as_list(page2)
        t2_first, t2_last = first_last(page2, "create_time")
        print("[卡片第 2 页] HTTP %s %s；%d 条；首条 create_time=%s，末条=%s" % (status, note, len(page2), t2_first, t2_last))
        ids1 = {fp(c.get("id")) for c in page1}
        print("        与第 1 页不重复：%s" % all(fp(c.get("id")) not in ids1 for c in page2))
        if page2 and t1_last and t2_first:
            if t2_first < t1_last:
                print("        排序：新的在前（倒序）")
            elif t2_first > t1_last:
                print("        排序：旧的在前（正序）")
            else:
                print("        排序：两页时间相同，无法判断")

    # 5) 卡片详情
    if page1:
        cid = page1[0].get("id")
        status, _, payload = call(base, token, "GET", "/c/api/cli/card/detail?id=" + str(cid))
        detail, note = data_of(payload)
        if isinstance(detail, dict):
            content = detail.get("content") if isinstance(detail.get("content"), str) else ""
            anns = as_list(detail.get("annotations"))
            print("[卡片详情] HTTP %s %s；字段：%s" % (status, note, json.dumps(shape(detail), ensure_ascii=False)))
            print("        正文长度 %d；像 HTML：%s；含 Markdown 标记（# / ]( / **）：%s" % (
                len(content), looks_like_html(content),
                bool(re.search(r"(^|\n)#{1,6} |\]\(|\*\*", content))))
            print("        详情内标注 %d 条；标注的 card_id 与卡片一致：%s" % (
                len(anns), all(str(a.get("card_id")) == str(cid) for a in anns if isinstance(a, dict))))
            if anns:
                print("        标注字段：%s" % json.dumps(shape(anns[0]), ensure_ascii=False))
            print("        insight 存在：%s%s" % (
                isinstance(detail.get("insight"), dict),
                ("；字段：" + json.dumps(shape(detail["insight"]), ensure_ascii=False)) if isinstance(detail.get("insight"), dict) else ""))
        else:
            print("[卡片详情] HTTP %s %s；data 不是对象" % (status, note))

    # 6) 标注列表两页
    status, _, payload = call(base, token, "POST", "/c/api/cli/annotation/filter", {"limit": 3})
    ann1, note = data_of(payload)
    ann1 = as_list(ann1)
    a1_first, a1_last = first_last(ann1, "create_time")
    print("[标注第 1 页] HTTP %s %s；%d 条；首条 create_time=%s，末条=%s" % (status, note, len(ann1), a1_first, a1_last))
    if ann1:
        print("        字段：%s" % json.dumps(shape(ann1[0]), ensure_ascii=False))
        status, _, payload = call(base, token, "POST", "/c/api/cli/annotation/filter",
                                  {"limit": 3, "last_annotation_id": ann1[-1].get("id")})
        ann2, note = data_of(payload)
        ann2 = as_list(ann2)
        a2_first, _ = first_last(ann2, "create_time")
        print("[标注第 2 页] HTTP %s %s；%d 条；首条 create_time=%s" % (status, note, len(ann2), a2_first))
        if ann2 and a1_last and a2_first:
            print("        排序：%s" % ("新的在前（倒序）" if a2_first < a1_last else "旧的在前（正序）" if a2_first > a1_last else "无法判断"))

    # 7) 标注时间窗过滤
    start = (datetime.now(TZ8) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000+0800")
    status, _, payload = call(base, token, "POST", "/c/api/cli/annotation/filter", {"limit": 50, "start_time": start})
    recent, note = data_of(payload)
    recent = as_list(recent)
    by_create = sum(1 for a in recent if isinstance(a, dict) and isinstance(a.get("create_time"), str) and a["create_time"] >= start)
    by_update = sum(1 for a in recent if isinstance(a, dict) and isinstance(a.get("update_time"), str) and a["update_time"] >= start)
    print("[标注时间窗] start_time=%s；HTTP %s %s；返回 %d 条；其中 create_time 在窗内 %d 条、update_time 在窗内 %d 条" % (
        start, status, note, len(recent), by_create, by_update))
    if recent and by_create < len(recent):
        print("        结论：过滤依据不是 create_time（更像是 update_time 或服务端其它字段）")
    elif recent:
        print("        结论：过滤结果与 create_time 一致")

    # 8) 收藏夹筛选
    real_folders = [f for f in folders if isinstance(f, dict) and f.get("id") and not f.get("uncategorized")]
    if real_folders:
        fid = real_folders[0]["id"]
        status, _, payload = call(base, token, "POST", "/c/api/cli/card/filter", {"limit": 3, "folder_filters": [fid]})
        cards, note = data_of(payload)
        cards = as_list(cards)
        ok = all(isinstance(c, dict) and isinstance(c.get("folder"), dict) and c["folder"].get("id") == fid for c in cards)
        print("[收藏夹筛选] 收藏夹 %s；HTTP %s %s；%d 条；全部属于该收藏夹：%s" % (fp(fid), status, note, len(cards), ok))

    # 9) 标签筛选
    if tags and isinstance(tags[0], dict) and tags[0].get("id"):
        tid = tags[0]["id"]
        name = tag_name.get(tid)
        status, _, payload = call(base, token, "POST", "/c/api/cli/card/filter", {"limit": 3, "tag_filters": [tid]})
        cards, note = data_of(payload)
        cards = as_list(cards)
        ok = all(isinstance(c, dict) and name in (c.get("tags") or []) for c in cards)
        print("[标签筛选] 标签 %s；HTTP %s %s；%d 条；全部带该标签：%s" % (fp(tid), status, note, len(cards), ok))

    print("\n共调用 %d 次：" % len(CALLS))
    for method, path, status in CALLS:
        print("  %s %s -> %s" % (method, path, status))
    return 0


if __name__ == "__main__":
    sys.exit(main())
