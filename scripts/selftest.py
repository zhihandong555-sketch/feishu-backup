#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
离线自测：在本机起一个假的「飞书接口」和一个假的 feishu-docx，检查 feishu_backup.py 的逻辑。
不联网、不读真实的登录信息。用法：  python3 -I selftest.py
全部通过时最后一行是「自测全部通过」，退出码 0。
"""
import argparse
import contextlib
import csv
import http.server
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.dont_write_bytecode = True  # 不在 skill 文件夹里留下 __pycache__
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("feishu_backup", HERE / "feishu_backup.py")
fb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fb)

BIG = bytes(range(256)) * (4096 + 256)          # 约 1.1 MB：第一次只发一半，模拟断线
FILES = {"fileBig": BIG, "fileSmall": b"hello backup\n", "fileLongName": b"zip", "fileNoExt": b"v"}
TITLES = {"docxP": "周报", "docxQ": "周报", "docxR": "周报", "docxS": "合同", "docxU": "说明"}  # 单篇文档链接的标题（有三篇同名）
LISTING = {
    "": [
        {"name": "周报", "token": "fldA", "type": "folder"},
        {"name": "周报", "token": "docxD", "type": "docx"},                               # 和文件夹同名
        {"name": "说明", "token": "docxA", "type": "docx"},
        {"name": "说明", "token": "docxB", "type": "docx"},                               # 同名文档
        {"name": "a/b:c", "token": "docxC", "type": "docx"},                              # 不能当文件名的字符
        {"name": "思维笔记", "token": "mindA", "type": "mindnote", "url": "https://x.feishu.cn/mindnote/mindA"},
        {"name": "旧版", "token": "docOld", "type": "doc"},
        {"name": "快捷-表格", "token": "sc1", "type": "shortcut",
         "shortcut_info": {"target_type": "sheet", "target_token": "sheetA"}},
        {"name": "长" * 120, "token": "docxLong", "type": "docx"},                           # 超长标题
        {"name": "快捷-子文件夹", "token": "sc2", "type": "shortcut",
         "shortcut_info": {"target_type": "folder", "target_token": "fldB"}},
    ],
    "fldA": [
        {"name": "视频.mp4", "token": "fileBig", "type": "file", "url": "https://x.feishu.cn/drive/file/fileBig"},
        {"name": "没权限.zip", "token": "fileNoPerm", "type": "file"},
        {"name": "表格A", "token": "sheetA", "type": "sheet"},
        {"name": "多维", "token": "baseA", "type": "bitable"},
        {"name": "README", "token": "fileSmall", "type": "file"},
        {"name": "很长的文件名" * 12 + ".zip", "token": "fileLongName", "type": "file"},     # 超长，要保住扩展名
        {"name": "版本.2024 备份", "token": "fileNoExt", "type": "file"},                  # 不像扩展名
    ],
    "fldB": [{"name": "深层", "token": "docxDeep", "type": "docx"}],
}
STATE = {"tickets": {}, "posts": [], "big_hits": 0}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _json(self, obj, status=200):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _bytes(self, data, status=200, send=None, head_only=False):
        self.send_response(status)  # send 不为空时：声明完整长度，却只发前 send 个字节就断开
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head_only:
            self.wfile.write(data if send is None else data[:send])

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path.endswith("/metas/batch_query"):
            return self._json({"code": 0, "data": {"metas": [{"doc_token": "fldX", "doc_type": "folder", "title": "文件夹甲"}]}})
        if self.path.endswith("/export_tasks"):
            STATE["posts"].append(body)
            if body.get("type") == "bitable" and not body.get("sub_id"):
                return self._json({"code": 91403, "msg": "Forbidden"}, 403)  # 整表导出被拒 → 应退回按数据表导出
            n = len([k for k in STATE["tickets"] if "#" not in k]) + 1
            STATE["tickets"]["T%d" % n] = body
            return self._json({"code": 0, "data": {"ticket": "T%d" % n}})
        self._json({"code": 404, "msg": "not found"}, 404)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        q = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        if path.endswith("/drive/v1/files"):
            items = LISTING.get(q.get("folder_token", ""), [])
            if q.get("folder_token") == "fldA" and not q.get("page_token"):  # 这个文件夹故意分成两页
                return self._json({"code": 0, "data": {"files": items[:2], "has_more": True, "next_page_token": "p2"}})
            return self._json({"code": 0, "data": {"files": items[2:] if q.get("page_token") else items, "has_more": False}})
        if path.endswith("/wiki/v2/spaces/get_node"):
            return self._json({"code": 0, "data": {"node": {"obj_type": "wiki", "title": "知识库甲", "space_id": "700000", "node_token": q.get("token")}}})
        if "/wiki/v2/spaces/" in path and path.endswith("/nodes"):
            kids = [] if q.get("parent_node_token") == "nodew2" else [
                {"obj_type": "docx", "obj_token": "docxW1", "node_token": "nodew1", "title": "知识库文档"},
                {"obj_type": "wiki", "obj_token": "nodew2", "node_token": "nodew2", "title": "子目录"}]
            return self._json({"code": 0, "data": {"items": kids, "has_more": False}})
        if "/export_tasks/file/" in path:
            kind = STATE["tickets"]["T" + path.rsplit("/", 2)[1][2:]]
            head = b"%PDF-1.4\n" if kind["file_extension"] == "pdf" else b"PK\x03\x04"
            return self._bytes(head + b"x" * 500 + json.dumps(kind, sort_keys=True).encode())
        if "/export_tasks/" in path:
            t = path.rsplit("/", 1)[1]
            STATE["tickets"][t + "#polls"] = STATE["tickets"].get(t + "#polls", 0) + 1
            if STATE["tickets"][t]["token"] == "docxB":
                return self._json({"code": 0, "data": {"result": {"job_status": 110, "job_error_msg": "no permission"}}})
            if STATE["tickets"][t + "#polls"] == 1:
                return self._json({"code": 0, "data": {"result": {"job_status": 1}}})  # 第一次查：还在导出
            return self._json({"code": 0, "data": {"result": {"job_status": 0, "file_token": "EF" + t[1:]}}})
        if path.endswith("/bitable/v1/apps/baseA/tables"):
            return self._json({"code": 0, "data": {"items": [{"table_id": "tbl1", "name": "数据表1"}, {"table_id": "tbl2", "name": "表 二"}]}})
        if "/docx/v1/documents/" in path:
            return self._json({"code": 0, "data": {"document": {"title": TITLES.get(path.rsplit("/", 1)[1], "未命名")}}})
        if "/drive/v1/files/" in path and path.endswith("/download"):
            tok = path.rsplit("/", 2)[1]
            if tok not in FILES:
                return self._json({"code": 1061004, "msg": "forbidden"}, 403)
            rng = self.headers.get("Range")
            if rng:  # 只要一段
                lo, hi = rng.split("=")[1].split("-")
                lo = int(lo)
                data = FILES[tok][lo:int(hi) + 1 if hi else None]
                self.send_response(206)
                self.send_header("Content-Range", "bytes %d-%d/%d" % (lo, lo + len(data) - 1, len(FILES[tok])))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
            if tok == "fileBig" and STATE["big_hits"] == 0:  # 第一次：发一半就断
                STATE["big_hits"] += 1
                return self._bytes(FILES[tok], send=len(FILES[tok]) // 2)
            return self._bytes(FILES[tok])
        self._json({"code": 404, "msg": "not found: " + path}, 404)


STUB = r"""#!/bin/sh
# 假的 feishu-docx：只实现 selftest 用到的两个命令
case "$1" in
  export)
    while [ $# -gt 0 ]; do
      case "$1" in -o) o="$2"; shift 2;; -n) n="$2"; shift 2;; *) shift;; esac
    done
    printf '# %%s\n\n假的 Markdown 正文\n' "$n" > "$o/$n.md" ;;
  auth)
    case "$FAKE_AUTH" in
      cached) echo "✓ 使用缓存的 Token"; echo "✅ 授权成功！" ;;
      fail) echo "📋 授权链接: https://accounts.feishu.cn/open-apis/authen/v1/authorize?client_id=cli_fake&state=STUB-STATE_123"
            echo "❌ 授权失败: OAuth 授权失败: 20027"; exit 1 ;;
      *) echo "📋 授权链接: https://accounts.feishu.cn/open-apis/authen/v1/authorize?client_id=cli_fake&state=STUB-STATE_123"
         echo "✓ Token 获取成功并已缓存"; echo "✅ 授权成功！" ;;
    esac ;;
  config) [ "$2" = "set" ] || { echo unknown; exit 1; }; shift
    while [ $# -gt 0 ]; do
      case "$1" in --app-id) id="$2"; shift 2;; --app-secret) sec="$2"; shift 2;; --auth-mode) am="$2"; shift 2;; --lark) lark=1; shift;; *) shift;; esac
    done
    printf '%s|%s|%s|%s' "$id" "$sec" "$am" "$lark" > "$FAKE_CFG_OUT" ;;
  *) echo "unknown"; exit 1 ;;
esac
"""


class NoOS:  # 让 authorize 不去打开浏览器
    @staticmethod
    def system():
        return "StubOS"


class FastTime:  # 不真的等待，自测几秒跑完
    time = staticmethod(time.time)

    @staticmethod
    def sleep(seconds):
        pass


def run(fn, *a):
    """调一个命令函数，返回 (退出码, 打印过的内容)。"""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = fn(*a)
    except SystemExit as e:  # 脚本用 SystemExit("说明") 报错时，把说明也算进输出
        code = e.code
        print(e.code if isinstance(e.code, str) else "", file=buf)
    return code, buf.getvalue()


def quiet(fn, *a):
    """调用但不让它打印任何东西，返回结果。"""
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a)


def manifest(out):
    with open(out / fb.MANIFEST_NAME, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def ns(targets, out, **kw):
    """run / plan 的参数。targets 是目标列表。"""
    base = dict(target=list(targets), out=str(out), max_depth=0, no_sizes=False, jobs=3, no_md=False, no_official=False,
                pdf_only=False, no_files=False, overwrite=False, allow_existing=False)
    base.update(kw)
    return argparse.Namespace(**base)


def files_in(out):
    return sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())


def main():
    checks = []

    def ok(cond, what):
        checks.append((bool(cond), what))
        print(("  ✓ " if cond else "  ✗ ") + what)

    tmp = Path(tempfile.mkdtemp(prefix="feishu_backup_selftest_"))
    (tmp / "config.json").write_text(json.dumps({"app_id": "cli_fake", "app_secret": "fake", "auth_mode": "oauth"}))
    (tmp / "token.json").write_text(json.dumps({"access_token": "fake", "refresh_token": "fake", "expires_at": 4e9, "scope": " ".join(fb.SCOPES)}))
    fb.CONFIG_FILE, fb.TOKEN_FILE = tmp / "config.json", tmp / "token.json"
    fb.platform, fb.time = NoOS(), FastTime
    stub = tmp / "feishu-docx"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    fb.find_cli = lambda: str(stub)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real_init = fb.Client.__init__  # 所有接口请求都指向本机的假服务器，绝不连真正的飞书

    def fake_init(self):
        real_init(self)
        self.base = "http://127.0.0.1:%d/open-apis" % server.server_address[1]

    fb.Client.__init__ = fake_init
    client = fb.Client()

    print("1. 识别链接和目标")
    for text, mode in (("root", "drive"), ("我的空间", "drive"), ("my_library", "wiki_root"),
                       ("https://demo.feishu.cn/drive/folder/fldX?from=copy", "drive"), ("https://demo.feishu.cn/drive/me/", "drive"),
                       ("https://demo.feishu.cn/wiki/space/700000", "wiki_root"), ("https://demo.feishu.cn/wiki/nodex", "wiki"),
                       ("https://demo.feishu.cn/docx/abc123", "single"), ("https://demo.feishu.cn/sheets/abc?sheet=x", "single"),
                       ("https://demo.feishu.cn/base/abc", "single"), ("看这个 https://demo.larksuite.com/wiki/abc?from=a", "wiki")):
        ok(quiet(fb.parse_target, text)["mode"] == mode, "%s -> %s" % (text[:52], mode))
    ok(quiet(fb.parse_target, "https://demo.feishu.cn/drive/folder/fldX")["title"] == "文件夹甲", "文件夹链接会取到文件夹的名字")
    ok(quiet(fb.parse_target, "https://demo.feishu.cn/sheets/abc?sheet=x")["kind"] == "sheet", "sheets 链接识别为电子表格")
    try:
        quiet(fb.parse_target, "https://example.com/nothing")
        ok(False, "认不出的链接要报错")
    except SystemExit:
        ok(True, "认不出的链接要报错")
    wt = fb.walk_wiki(client, {"space_id": "700000", "title": "知识库甲"}, 0)
    ok(wt["name"] == "知识库甲" and wt["items"][0]["stem"] == "知识库文档" and [f["name"] for f in wt["folders"]] == ["子目录"],
       "知识库节点：文档和子目录都列出来")

    print("2. 列文件夹（翻页、同名、非法字符、快捷方式、不支持的类型）")
    tree = fb.walk_drive(client, "", "我的空间", 0)
    rows = fb.flatten(tree)
    rels = [str(r["rel"]) for r in rows]
    ok([n["name"] for n in tree["folders"]] == ["周报", "快捷-子文件夹"], "根目录下的文件夹：%s" % [n["name"] for n in tree["folders"]])
    ok(all(x in rels for x in ("周报 (2)", "说明", "说明 (2)", "a_b_c")), "同名的自动编号、非法字符换成下划线")
    ok(all(x in rels for x in ("周报/视频.mp4", "周报/表格A", "周报/多维", "周报/README")), "第二页的内容也列到了（翻页字段 next_page_token）")
    ok("快捷-子文件夹/深层" in rels, "指向文件夹的快捷方式会展开")
    ok(any(r["item"].get("token") == "sheetA" and r["item"].get("note") == "快捷方式" for r in rows), "指向文档的快捷方式按文档处理")
    other = [r for r in rows if r["item"]["kind"] == "other"]
    ok(len(other) == 1 and str(other[0]["rel"]) == "思维笔记" and other[0]["item"]["url"], "不支持的类型列进清单，并带上链接")
    c = fb.summarize(rows)
    ok((c["folder"], c["doc"], c["file"], c["other"]) == (2, 10, 5, 1), "统计：文件夹 %d、文档 %d、原始文件 %d、不支持 %d" % (c["folder"], c["doc"], c["file"], c["other"]))
    by = {r["item"].get("token"): r["item"] for r in rows}
    ok(by["docxLong"]["stem"] == "长" * 60, "超长标题截到 180 字节以内（%d 字节）" % len(by["docxLong"]["stem"].encode()))
    ok(by["fileLongName"]["name"] == "很长的文件名" * 10 + ".zip", "超长的文件名截短，但保住扩展名 .zip（%d 字节）" % len(by["fileLongName"]["name"].encode()))
    ok(by["fileNoExt"]["name"] == "版本.2024 备份", "不像扩展名的名字原样保留")
    shallow = fb.walk_drive(client, "", "我的空间", 1)["folders"]
    ok(len(shallow) == 2 and all(f.get("truncated") and not f["items"] for f in shallow), "--max-depth 会标出「更深的层级没有列出」")
    fb.probe_files(client, rows)
    sizes = {r["item"]["token"]: (r["item"].get("size"), r["item"].get("size_error")) for r in rows if r["item"]["kind"] == "file"}
    ok(sizes["fileBig"][0] == len(BIG) and sizes["fileNoPerm"][1].startswith("没有下载权限"), "量大小：大的量出来了，没权限的写明原因")

    print("3. run：整棵树下载一遍")
    out = tmp / "out"
    args = ns(["root"], out)
    code, log = run(fb.cmd_run, args)
    got = files_in(out)
    want_top = ["周报 (2).md", "周报 (2).pdf", "周报 (2).docx", "说明.md", "说明.pdf", "说明.docx", "说明 (2).md",
                "a_b_c.md", "a_b_c.pdf", "a_b_c.docx", "旧版.pdf", "旧版.docx", "快捷-表格.md", "快捷-表格.xlsx", "备份清单.csv",
                "_feishu_backup/结构.json", "_feishu_backup/来源.json"]
    ok(all(w in got for w in want_top), "根目录下生成了 %d 个预期文件" % len(want_top))
    ok("周报/视频.mp4" in got and (out / "周报" / "视频.mp4").read_bytes() == BIG, "大文件断线后从断点接着下完了（%d 字节）" % len(BIG))
    ok("周报/多维.md" in got and "周报/多维-数据表1.xlsx" in got and "周报/多维-表 二.xlsx" in got, "整表导出被拒的多维表格，退回按数据表导出")
    posts = [p for p in STATE["posts"] if p["type"] == "bitable"]
    ok(len(posts) == 3 and [p.get("sub_id") for p in posts[1:]] == ["tbl1", "tbl2"], "按数据表导出时带上了 sub_id")
    ok(not list(out.rglob("*.part")), "没有留下没下完的 .part 文件")
    ok("快捷-子文件夹/深层.pdf" in got, "快捷方式指向的子文件夹也下载了")
    man = manifest(out)
    status = {(m["文件（相对输出目录）"], m["类型"]): m["状态"] for m in man}
    ok(status.get(("旧版.pdf", "PDF")) == "成功" and status.get(("旧版", "Markdown")) == "不支持", "旧版文档：有官方格式，Markdown 标为不支持")
    ok(status.get(("周报/没权限.zip", "原始文件")) == "失败" and status.get(("说明 (2).pdf", "PDF")) == "失败", "没权限的文件、导出失败的文档记为失败")
    ok(status.get(("思维笔记", "思维笔记")) == "不支持", "不支持的类型写进清单")
    ok(all(m["云端链接"] for m in man if m["类型"] == "原始文件" and "视频" in m["文件（相对输出目录）"]), "清单里有云端链接")
    ok(any(m["文件（相对输出目录）"].endswith(".zip") and m["状态"] == "成功" for m in man if "很长" in m["文件（相对输出目录）"]), "超长文件名的原始文件下载成功")
    ok(code == 2 and "失败 3 项" in log and "不支持 2 项" in log, "有失败时退出码是 2，总结里写明失败 3 项、不支持 2 项")
    structure = (out / fb.STATE_NAME / "结构.json").read_text(encoding="utf-8")
    ok("fldA" not in structure and "docxA" not in structure and "深层" in structure, "结构.json 里有名字、没有任何 token")

    print("4. 再 run 一遍：已有的跳过，失败的会重试")
    code, log = run(fb.cmd_run, args)
    again = manifest(out)
    ok(sum(m["状态"] == "已存在" for m in again) == 29 and sum(m["状态"] == "成功" for m in again) == 0, "第二遍 29 项是「已存在」，没有重复下载")
    ok(code == 2 and sum(m["状态"] == "失败" for m in again) == 3, "失败的 3 项仍然报出来（不会被当成成功）")
    mixed = tmp / "mixed"
    mixed.mkdir()
    (mixed / "别的东西.txt").write_text("x")
    args.out = str(mixed)
    code, log = run(fb.cmd_run, args)
    ok(code and "已经有别的文件" in log and not (mixed / "备份清单.csv").exists(), "输出目录里已经有别的文件时拒绝执行")
    args.allow_existing = True
    code, log = run(fb.cmd_run, args)
    ok((mixed / "备份清单.csv").exists(), "加了 --allow-existing 才会放进去")

    print("5. plan：只列清单，不下载")
    args.out = str(tmp / "planonly")
    code, log = run(fb.cmd_plan, args)
    ok(code == 0 and not (tmp / "planonly" / "说明.md").exists() and "这是预览，没有下载任何东西" in log and "[目录] 周报" in log, "plan 只打印清单，不下载")
    ok("共 2 个文件夹，10 篇文档，5 个原始文件" in log, "plan 的统计行")
    args = ns(["https://demo.feishu.cn/wiki/nodex"], tmp / "wiki")
    code, log = run(fb.cmd_run, args)
    got = files_in(tmp / "wiki")
    ok(code == 0 and got == sorted(["知识库文档.md", "知识库文档.pdf", "知识库文档.docx", "备份清单.csv", "_feishu_backup/结构.json",
                                     "_feishu_backup/来源.json"])
       and (tmp / "wiki" / "子目录").is_dir(), "知识库链接：下载文档，空的子目录也建出来")

    print("6. authorize：不用 feishu-docx 自己的链接，改用只申请只读权限的链接")
    os.environ.pop("BROWSER", None)
    for fake, want, word in (("ok", 0, "授权成功"), ("fail", 1, "20027"), ("cached", 0, "已经是登录状态")):
        os.environ["FAKE_AUTH"] = fake
        code, log = run(fb.cmd_authorize, argparse.Namespace(light=False, scopes=None, force=False))
        ok(code == want and word in log, "假 feishu-docx 返回 %s -> 退出码 %d" % (fake, want))
        if fake == "ok":
            ok("scope=docx%3Adocument%3Areadonly+docs%3Adocument.media%3Adownload" in log and "state=STUB-STATE_123" in log and "drive%3Adrive%3Areadonly" in log,
               "授权链接：只申请只读权限，沿用 feishu-docx 生成的 state")
        if fake == "fail":
            ok("20027" in log and "--light" in log, "失败时说明 20027 的原因和 --light 的办法")
    os.environ["FAKE_AUTH"] = "fail"
    code, log = run(fb.cmd_authorize, argparse.Namespace(light=False, scopes=None, force=True))
    ok(fb.TOKEN_FILE.exists() and not (tmp / "token.json.bak").exists() and "旧的登录已还原" in log, "重新授权失败：旧的登录自动放回去，不会掉线")
    os.environ["FAKE_AUTH"] = "ok"
    code, log = run(fb.cmd_authorize, argparse.Namespace(light=True, scopes=None, force=True))
    ok("drive%3Adrive%3Areadonly" not in log and "wiki%3Awiki%3Areadonly" not in log and not (tmp / "token.json.bak").exists(),
       "--light 不申请列文件夹和知识库权限；授权成功后旧的备份被清掉")

    print("7. doctor：缺权限时说清楚下一步")
    (fb.TOKEN_FILE).write_text(json.dumps({"access_token": "fake", "expires_at": 4e9, "scope": " ".join(fb.SCOPES)}))
    code, log = run(fb.cmd_doctor, argparse.Namespace())
    ok(code == 0 and "一切就绪" in log and "fake" not in log, "权限齐全：一切就绪；不打印 App Secret")
    (fb.TOKEN_FILE).write_text(json.dumps({"access_token": "fake", "expires_at": 4e9,
                                            "scope": " ".join(s for s in fb.SCOPES if s != "drive:drive:readonly")}))
    code, log = run(fb.cmd_doctor, argparse.Namespace())
    ok(code == 0 and "✗ 列文件夹、下载原始文件" in log and "✓ 列文件夹：接口可以调用" in log and "一切就绪" in log,
       "令牌里没写列文件夹权限、但接口实际能调：以接口结果为准")
    (fb.TOKEN_FILE).unlink()
    code, log = run(fb.cmd_doctor, argparse.Namespace())
    ok(code == 1 and "✗ 登录" in log and "下一步：运行 authorize" in log, "没登录：提示先 authorize")
    (fb.TOKEN_FILE).write_text(json.dumps({"access_token": "fake", "expires_at": 4e9, "scope": " ".join(fb.SCOPES)}))
    (fb.CONFIG_FILE).write_text("{}")
    code, log = run(fb.cmd_doctor, argparse.Namespace())
    ok(code == 1 and "✗ 应用配置" in log and "config --app-id" in log, "没配置应用：提示先 config --app-id")
    (fb.CONFIG_FILE).write_text(json.dumps({"app_id": "cli_fake", "app_secret": "fakesecret1234567890", "auth_mode": "oauth"}))
    (fb.TOKEN_FILE).write_text(json.dumps({"access_token": "fake", "expires_at": 4e9, "scope": "offline_access"}))
    code, log = run(fb.cmd_doctor, argparse.Namespace())
    ok(code == 1 and "✗ 读文档内容" in log and "✓ 登录" in log and "authorize --force" in log and "--light" in log, "缺多项权限：逐项列出，并给出下一步")

    print("8. config：App Secret 只从剪贴板或输入走，不打印")
    os.environ["FAKE_CFG_OUT"] = str(tmp / "cfg.txt")
    real_stdin = sys.stdin

    def cfg(app_id, secret):
        sys.stdin = io.StringIO(secret + "\n")
        try:
            return run(fb.cmd_config, argparse.Namespace(app_id=app_id, lark=False, secret_stdin=True))
        finally:
            sys.stdin = real_stdin

    code, log = cfg("cli_fake", "fakesecret1234567890")
    ok(code == 0 and (tmp / "cfg.txt").read_text() == "cli_fake|fakesecret1234567890|oauth|" and "fakesecret" not in log,
       "config：交给 feishu-docx 保存，自己不打印 Secret")
    code, log = cfg("not-an-id", "fakesecret1234567890")
    ok(code and "App ID 的样子不对" in log, "App ID 格式不对时拒绝")
    code, log = cfg("cli_fake", "short")
    ok(code and "不像 App Secret" in log and "重置" in log and (tmp / "cfg.txt").read_text() == "cli_fake|fakesecret1234567890|oauth|",
       "读到的内容不是 Secret 时拒绝，并提醒用「复制」、别点「重置」")

    print("9. 一次给多个目标；同名的不同文档不会漏掉；分几次备份，清单会合并")
    doc = lambda tok: "https://demo.feishu.cn/docx/" + tok  # noqa: E731
    multi = tmp / "multi"
    code, log = run(fb.cmd_run, ns([doc("docxP"), doc("docxQ")], multi))
    got = files_in(multi)
    ok(code == 0 and got == sorted(["周报.md", "周报.pdf", "周报.docx", "周报 (2).md", "周报 (2).pdf", "周报 (2).docx", "备份清单.csv",
                                    "_feishu_backup/结构.json", "_feishu_backup/来源.json"]),
       "两篇同名的文档一次备份：第二篇自动叫「周报 (2)」，两篇都下到了")
    rows = manifest(multi)
    by_path = {m["文件（相对输出目录）"]: m for m in rows}
    ok(by_path["周报.md"]["云端链接"].endswith("/docxP") and by_path["周报 (2).md"]["云端链接"].endswith("/docxQ")
       and by_path["周报 (2).md"]["说明"] == "和别的条目同名，加了序号", "清单里两篇各是各的云端链接，加了序号的写明原因")

    def by_link(out, tok):
        return [m for m in manifest(out) if tok in m["云端链接"]]

    code, log = run(fb.cmd_run, ns([doc("docxR")], multi))  # 过几天又备份了第三篇同名的，放到同一个目录
    ok(code == 0 and (multi / "周报 (3).md").exists() and len(by_link(multi, "docxR")) == 3 and len(by_link(multi, "docxP")) == 3,
       "第三次备份另一篇同名的：叫「周报 (3)」，清单里前两篇的记录还在（合并，不是只剩最后一次）")
    code, log = run(fb.cmd_run, ns([doc("docxQ"), doc("docxP")], multi))  # 换个顺序重跑前两篇
    ok(code == 0 and all(m["状态"] == "已存在" for m in by_link(multi, "docxP") + by_link(multi, "docxQ"))
       and by_link(multi, "docxP")[0]["文件（相对输出目录）"] == "周报.md" and by_link(multi, "docxQ")[0]["文件（相对输出目录）"] == "周报 (2).md"
       and not (multi / "周报 (4).md").exists() and len(manifest(multi)) == 9,
       "换个顺序重跑：每篇还是原来的名字，全部跳过，清单仍是 9 行、没有重复")
    structs = json.loads((multi / fb.STATE_NAME / "结构.json").read_text(encoding="utf-8"))
    ok(sorted(s["name"] for s in structs) == ["周报", "周报 (2)", "周报 (3)"] and not any(t in json.dumps(structs) for t in ("docxP", "docxQ", "docxR")),
       "结构.json：三篇各有一条，标题是实际存下来的名字，里面没有 token")

    mixed = tmp / "mixed2"
    mixed.mkdir()
    (mixed / "合同.md").write_text("我自己写的文件")
    code, log = run(fb.cmd_run, ns([doc("docxS")], mixed, allow_existing=True))
    ok(code == 0 and (mixed / "合同.md").read_text() == "我自己写的文件" and (mixed / "合同 (2).md").exists()
       and (mixed / "合同 (2).pdf").exists(), "输出目录里本来就有同名的个人文件：不把它当成「已存在」，文档另存为「合同 (2)」")

    both = tmp / "both"
    targets = ["root", "https://demo.feishu.cn/wiki/nodex", doc("docxU")]
    code, log = run(fb.cmd_run, ns(targets, both))
    ok(code == 2 and (both / "我的空间" / "周报 (2).pdf").exists() and (both / "我的空间" / "快捷-子文件夹" / "深层.pdf").exists()
       and (both / "知识库甲" / "知识库文档.pdf").exists() and (both / "知识库甲" / "子目录").is_dir()
       and (both / "说明.pdf").exists() and not (both / "说明 (2).pdf").exists(),
       "文件夹 + 知识库 + 单篇文档一起备份：前两个各在自己的子文件夹里，文档的文件直接放在输出目录")
    n = len(files_in(both))
    code, log = run(fb.cmd_run, ns(targets, both))
    ok(code == 2 and len(files_in(both)) == n and not (both / "我的空间 (2)").exists() and not (both / "知识库甲 (2)").exists()
       and sum(m["状态"] == "成功" for m in manifest(both)) == 0, "原样再跑一遍：子文件夹名字不变，全部跳过")
    code, log = run(fb.cmd_plan, ns([doc("docxP"), "root"], tmp / "planmulti"))
    ok(code == 0 and "[1/2] 目标：周报" in log and "[2/2] 目标：我的空间" in log and "共 2 个目标，共 2 个文件夹，11 篇文档" in log
       and "以它的名字命名的子文件夹" in log and files_in(tmp / "planmulti") == ["_feishu_backup/结构.json"],
       "plan 也能一次看多个目标，除了结构文件什么都不写")
    code, log = run(fb.cmd_run, ns([doc("docxP")], multi, pdf_only=True))
    kept = {m["类型"]: m["状态"] for m in by_link(multi, "docxP")}
    ok(code == 0 and kept.keys() == {"Markdown", "PDF", "DOCX"} and kept["PDF"] == "已存在",
       "只改了开关重跑（--pdf-only）：这次没碰的 DOCX 那一行还在清单里，没有被挤掉")

    server.shutdown()
    bad = [w for good, w in checks if not good]
    print()
    print("自测全部通过（%d 项）" % len(checks) if not bad else "有 %d 项没通过：\n  - %s" % (len(bad), "\n  - ".join(bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
