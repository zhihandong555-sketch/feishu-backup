#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞书云空间 / 知识库 → 本地备份。全程只读：不会修改、移动或删除云端任何内容。

  doctor                    检查环境（工具、配置、登录、权限），并说明下一步该做什么
  config  --app-id <ID>     保存应用配置（App Secret 从剪贴板读，不打印）
  authorize [--light]       登录授权（只申请只读权限）
  plan   <目标>… [--out 目录]   只列清单：会下载什么、多大、哪些不支持（不下载）
  run    <目标>… --out 目录     执行下载。重复执行会跳过已完成的文件，可以断点续传

<目标> 可以是（一次可以给多个）：
  云空间文件夹链接   https://xxx.feishu.cn/drive/folder/<token>
  知识库节点链接     https://xxx.feishu.cn/wiki/<token>
  单篇文档链接       https://xxx.feishu.cn/docx/<token>   （sheets、base 链接也可以）
  root              云空间根目录（「我的空间」）
  my_library        「我的文档库」

一次给多个目标时，单篇文档的文件直接放在输出目录里，文件夹和知识库各放进输出目录下以它的名字命名的子文件夹。
分几次备份到同一个输出目录也可以，备份清单会合并。

每篇文档得到：<名字>.md（正文）、<名字>/（图片、视频、附件）、<名字>.pdf、.docx 或 .xlsx。
上传的原始文件原样下载。目录结构和云端一致，最后生成「备份清单.csv」。
令牌和 App Secret 只在本地读取，不会打印。只用 Python 标准库。
"""

import argparse
import csv
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CFG_DIR = Path.home() / ".feishu-docx"       # feishu-docx 的配置和令牌放在这里，本脚本直接复用
CONFIG_FILE = CFG_DIR / "config.json"
TOKEN_FILE = CFG_DIR / "token.json"
STATE_NAME = "_feishu_backup"                # 输出目录里放记录文件的子目录
MANIFEST_NAME = "备份清单.csv"
OWNERS_NAME = "来源.json"                     # 本地每个名字对应哪个云端条目，用来判断「已存在」的是不是同一个条目
DOC_EXTS = (".md", ".pdf", ".docx", ".xlsx")  # 一篇文档会生成的文件的后缀（图片、附件在同名文件夹里）
REDIRECT_URI = "http://127.0.0.1:9527/"      # feishu-docx 登录时在本机监听的回调地址

# 只申请只读权限。--light 去掉多半要管理员审批的两项，只在用户给出文档链接时够用。
SCOPES = [
    "docx:document:readonly",        # 读文档内容
    "docs:document.media:download",  # 下载文档里的图片、附件
    "docs:document:export",          # 导出 PDF / DOCX / XLSX
    "sheets:spreadsheet:readonly",   # 电子表格
    "bitable:app:readonly",          # 多维表格
    "board:whiteboard:node:read",    # 画板
    "wiki:wiki:readonly",            # 知识库
    "drive:drive:readonly",          # 列文件夹、下载上传的原始文件
    "offline_access",
]
LIGHT_WITHOUT = ("wiki:wiki:readonly", "drive:drive:readonly")
# 列文件夹接口接受这三个权限中的任意一个
LIST_SCOPES = ("drive:drive:readonly", "drive:drive", "space:document:retrieve")
# 每种能力需要的权限（任意一个即可），用于检查令牌够不够用
NEEDED = [
    ("读文档内容", ("docx:document:readonly", "docx:document")),
    ("下载文档里的图片和附件", ("docs:document.media:download",)),
    ("导出 PDF / DOCX / XLSX", ("docs:document:export", "drive:export:readonly")),
    ("读电子表格", ("sheets:spreadsheet:readonly",)),
    ("读多维表格", ("bitable:app:readonly",)),
    ("读知识库", ("wiki:wiki:readonly", "wiki:wiki")),
    ("列文件夹、下载原始文件", LIST_SCOPES),
]

PATH_OF = {"docx": "docx", "doc": "docs", "sheet": "sheets", "bitable": "base"}
EXPORT_TYPE = {"docx": "docx", "doc": "doc", "sheet": "sheet", "bitable": "bitable"}   # 有官方导出接口的类型
EXPORT_EXTS = {"docx": ["pdf", "docx"], "doc": ["pdf", "docx"], "sheet": ["xlsx"], "bitable": ["xlsx"]}
TYPE_LABEL = {"docx": "文档", "doc": "旧版文档", "sheet": "电子表格", "bitable": "多维表格",
              "mindnote": "思维笔记", "file": "原始文件", "folder": "文件夹"}
EXPORT_ERROR = {3: "内部错误", 107: "文档过大", 108: "导出超时", 109: "无内容块权限", 110: "没有权限",
                111: "文档已删除", 122: "文档正在创建副本", 123: "文档不存在", 6000: "图片过多"}
LINK = re.compile(r"(?:feishu\.(?:cn|com)|larksuite\.com|larkoffice\.com)/"
                  r"(drive/folder|drive/me|wiki/space|wiki|docx|docs|sheets?|base)/?([A-Za-z0-9]*)")
BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def say(msg=""):
    print(msg, flush=True)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


# ---------------------------------------------------------------- 接口
class NeedAuth(Exception):
    """没有可用的登录令牌。"""


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__("code=%s %s" % (code, msg))
        self.code, self.msg = code, msg


class Client:
    """飞书开放接口：自动带令牌、过期自动续期、被限频自动重试。"""

    def __init__(self):
        cfg = {}
        if CONFIG_FILE.exists():
            try:
                cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            except ValueError:
                cfg = {}
        self.app_id, self.app_secret = cfg.get("app_id") or "", cfg.get("app_secret") or ""
        self.lark = bool(cfg.get("is_lark"))
        self.www = "https://www.larksuite.com" if self.lark else "https://www.feishu.cn"
        self.accounts = "https://accounts.larksuite.com" if self.lark else "https://accounts.feishu.cn"
        self.base = ("https://open.larksuite.com" if self.lark else "https://open.feishu.cn") + "/open-apis"
        self._lock, self._gate, self._last_open = threading.Lock(), threading.Lock(), 0.0

    # ---- 令牌
    def _load_token(self):
        try:
            tok = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise NeedAuth("还没有登录。先运行：authorize")
        if not tok.get("access_token"):
            raise NeedAuth("还没有登录。先运行：authorize")
        return tok

    def token(self):
        """有效的 access_token，快过期时自动续期。"""
        with self._lock:
            tok = self._load_token()
            if float(tok.get("expires_at") or 0) - time.time() < 300:
                self._refresh(tok)
            return tok["access_token"]

    def _refresh(self, tok):
        """用 refresh_token 换一个新的，写回 feishu-docx 的令牌文件（两边共用一份）。"""
        if not (self.app_id and self.app_secret and tok.get("refresh_token")):
            raise NeedAuth("登录已过期，需要重新授权。先运行：authorize")
        body = json.dumps({"grant_type": "refresh_token", "client_id": self.app_id,
                           "client_secret": self.app_secret, "refresh_token": tok["refresh_token"]}).encode()
        try:
            status, _, raw = self._send("POST", self.base + "/authen/v2/oauth/token", body,
                                        {"Content-Type": "application/json; charset=utf-8"}, tries=1)
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:  # 续期失败一律按「需要重新授权」处理，不把请求内容打出来
            raise NeedAuth("续期登录失败（%s），需要重新授权。先运行：authorize" % type(e).__name__)
        if status != 200 or data.get("code", 0) != 0 or "error" in data or not data.get("access_token"):
            raise NeedAuth("登录已过期，需要重新授权。先运行：authorize")
        tok.update(access_token=data["access_token"],
                   refresh_token=data.get("refresh_token") or tok["refresh_token"],
                   expires_at=time.time() + data.get("expires_in", 7200),
                   scope=data.get("scope", tok.get("scope", "")))
        tmp = TOKEN_FILE.with_name(TOKEN_FILE.name + ".tmp")
        tmp.write_text(json.dumps(tok, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, TOKEN_FILE)

    def scopes(self):
        try:
            return set((self._load_token().get("scope") or "").split())
        except NeedAuth:
            return set()

    # ---- 请求
    @staticmethod
    def _send(method, url, data=None, headers=None, tries=4, timeout=60):
        """返回 (状态码, 响应头, 响应体字节)。HTTP 错误码原样返回，只有网络错误才重试。"""
        last = None
        for attempt in range(tries):
            req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.status, r.headers, r.read()
            except urllib.error.HTTPError as e:
                try:
                    raw = e.read()
                finally:
                    e.close()
                if e.code == 429 and attempt < tries - 1:
                    time.sleep(3 * (attempt + 1))
                    continue
                return e.code, e.headers, raw
            except (OSError, http.client.HTTPException) as e:  # 断线、超时、读到一半断了
                last = e
                if attempt < tries - 1:
                    time.sleep(2 * (attempt + 1))
        raise RuntimeError("网络请求失败：%s" % last)

    def call(self, method, path, params=None, body=None):
        """调一个 JSON 接口，成功返回它的 data；业务错误抛 ApiError（msg 里通常写着缺哪个权限）。"""
        url = self.base + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8", "Authorization": "Bearer " + self.token()}
        status, _, raw = self._send(method, url, data, headers)
        try:
            js = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ApiError(-1, "HTTP %d，接口没有返回 JSON（%s）" % (status, raw[:120]))
        if js.get("code", 0) != 0:
            raise ApiError(js.get("code"), (js.get("msg") or js.get("error_description") or "").strip())
        return js.get("data") or {}

    def open(self, path, headers=None):
        """发起一个下载请求，返回 (状态码, 响应头, 可读的响应体)。HTTP 错误也原样返回，由调用方判断。"""
        with self._gate:  # 下载接口限频 5 次/秒
            wait = 0.22 - (time.time() - self._last_open)
            if wait > 0:
                time.sleep(wait)
            self._last_open = time.time()
        last = None
        for attempt in range(5):
            req = urllib.request.Request(self.base + path, headers=dict({"Authorization": "Bearer " + self.token()}, **(headers or {})))
            try:
                r = urllib.request.urlopen(req, timeout=120)
                return r.status, r.headers, r
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 4:
                    e.close()
                    time.sleep(3 * (attempt + 1))
                    continue
                return e.code, e.headers, e
            except (OSError, http.client.HTTPException) as e:
                last = e
                time.sleep(2 * (attempt + 1))
        raise RuntimeError("网络请求失败：%s" % last)


# ---------------------------------------------------------------- 列清单
def list_folder(client, token):
    """列出一个云空间文件夹里的东西（只有一层）。根目录不分页，也不返回快捷方式。"""
    params = {"page_size": 200, "order_by": "CreatedTime", "direction": "ASC"}
    if token:
        params["folder_token"] = token
    out, page = [], None
    while True:
        p = dict(params, page_token=page) if page else dict(params)
        data = client.call("GET", "/drive/v1/files", params=p)
        out += data.get("files") or []
        page = data.get("next_page_token") or data.get("page_token")  # 字段名以 next_page_token 为准
        if not data.get("has_more") or not page:
            if not token and len(out) >= params["page_size"]:
                say("! 注意：根目录一次最多返回 %d 项，而且不能再翻页。这个账号根目录下的东西可能没列全，"
                    "建议进入各个子文件夹，用文件夹链接分别备份。" % params["page_size"])
            return out


def wiki_node(client, token):
    return client.call("GET", "/wiki/v2/spaces/get_node", params={"token": token}).get("node") or {}


def list_wiki(client, space_id, parent=None):
    """列出一个知识库节点下的子节点（只有一层）。space_id 也可以是 my_library。"""
    out, page = [], None
    while True:
        params = {"page_size": 50}
        if parent:
            params["parent_node_token"] = parent
        if page:
            params["page_token"] = page
        data = client.call("GET", "/wiki/v2/spaces/%s/nodes" % space_id, params=params)
        out += data.get("items") or []
        if not data.get("has_more"):
            return out
        page = data.get("page_token")


def doc_title(client, token, kind):
    """单篇链接没有自带标题，从文档本身取；取不到就叫「未命名」。"""
    path, top, key = {"docx": ("/docx/v1/documents/%s", "document", "title"),
                      "doc": ("/docx/v1/documents/%s", "document", "title"),
                      "sheet": ("/sheets/v3/spreadsheets/%s", "spreadsheet", "title"),
                      "bitable": ("/bitable/v1/apps/%s", "app", "name")}[kind]
    try:
        return (client.call("GET", path % token).get(top) or {}).get(key) or "未命名"
    except ApiError:
        return "未命名"


def folder_title(client, token):
    try:
        data = client.call("POST", "/drive/v1/metas/batch_query",
                           body={"request_docs": [{"doc_token": token, "doc_type": "folder"}], "with_url": False})
        return (data.get("metas") or [{}])[0].get("title") or "文件夹"
    except (ApiError, RuntimeError):
        return "文件夹"


def space_title(client, space_id):
    try:
        return (client.call("GET", "/wiki/v2/spaces/" + space_id).get("space") or {}).get("name") or "知识库"
    except (ApiError, RuntimeError):
        return "知识库"


def doc_url(client, kind, token):
    return "%s/%s/%s" % (client.www, PATH_OF[kind], token)


def parse_target(text):
    """把用户给的链接或关键字归类：{"mode": drive|wiki|wiki_root|single, ...}。"""
    t = (text or "").strip()
    low = t.lower()
    if low == "root" or t in ("根目录", "我的空间"):
        return {"mode": "drive", "token": "", "title": "我的空间"}
    if low == "my_library":
        return {"mode": "wiki_root", "space": "my_library", "title": "我的文档库"}
    m = LINK.search(t)
    if not m or not m.group(2) and m.group(1) != "drive/me":
        raise SystemExit("认不出这个链接或目标（要飞书的 folder / wiki / docx / sheets / base 链接，或 root、my_library）：%s" % text)
    kind, tok = m.group(1), m.group(2)
    client = Client()
    if kind == "drive/folder":
        return {"mode": "drive", "token": tok, "title": folder_title(client, tok)}
    if kind == "drive/me":
        return {"mode": "drive", "token": "", "title": "我的空间"}
    if kind == "wiki/space":
        return {"mode": "wiki_root", "space": tok, "title": space_title(client, tok)}
    if kind == "wiki":
        node = wiki_node(client, tok)
        if node.get("obj_type") == "wiki":
            return {"mode": "wiki", "node": node, "title": node.get("title") or "知识库"}
        return {"mode": "single", "kind": node.get("obj_type"), "token": node.get("obj_token"),
                "url": "%s/wiki/%s" % (client.www, tok), "title": node.get("title")}
    k = {"docx": "docx", "docs": "doc", "sheets": "sheet", "base": "bitable"}[kind]
    return {"mode": "single", "kind": k, "token": tok, "url": doc_url(client, k, tok), "title": None}


# ---------------------------------------------------------------- 整理成树
def safe_name(name, limit=180):
    """能当文件名的名字：去掉系统不允许的字符；太长的截短（macOS 一个文件名最多 255 字节，要给后缀留余地）。"""
    name = BAD_CHARS.sub("_", name or "").strip().strip(".") or "未命名"
    while len(name.encode("utf-8")) > limit:
        name = name[:-1]
    return name.strip(". ") or "未命名"


def split_name(name):
    """把「名字.zip」拆成（名字, .zip）。不像扩展名的（太长或带怪字符）就整个当作名字。"""
    root, ext = os.path.splitext(name or "")
    if re.fullmatch(r"\.[A-Za-z0-9_-]{1,10}", ext):
        return root, ext
    return name or "", ""


class Namer:
    """给同一目录里的条目起互不冲突的本地名字。不区分大小写，因为 Mac 上「A」和「a」会互相覆盖。

    传了 owner 时还会看磁盘：同一个云端条目重复运行拿到同一个名字（这样下好的才跳得过）；别的条目占着这个名字就让开，
    另起一个带 (2) 的——不然会把别的文档误当成「已存在」，悄悄漏掉。"""

    def __init__(self, reserved=(), owner=None):
        self.used = {r.lower(): "" for r in reserved}   # 小写名字 -> 云端条目的标识；"" 表示不是云端条目
        self.owner = owner                              # owner(名字, 额外后缀) -> 磁盘上这个名字属于哪个条目；磁盘上没有返回 None

    def take(self, base, suffix="", key="", extra=()):
        """base 是去掉后缀的名字，suffix 是后缀（原始文件用），key 是这个云端条目的标识，extra 是它还会生成的文件的后缀。"""
        base = base.strip() or "未命名"
        name, i = base + suffix, 1
        while True:
            low = name.lower()
            if low in self.used:
                if key and self.used[low] == key:
                    break  # 同一个条目出现了两次（比如快捷方式指向的本目录里的文档）：用同一个名字，第二遍自然会跳过
            elif not self.owner:
                break
            else:
                who = self.owner(name, extra)
                if who is None or (key and who == key):
                    break
            i += 1
            name = "%s (%d)%s" % (base, i, suffix)
        self.used[low] = key
        return name


def owner_lookup(out, rel, owned):
    """给 Namer 用的 owner：输出目录的 rel 子目录里，名字 name（或 name 加上 extra 里的后缀）已经在磁盘上的话，是哪个条目留下的。
    磁盘上没有返回 None；有、但不是这个条目备份留下的（或没有记录）返回 ""。"""
    names = None

    def owner(name, extra=()):
        nonlocal names
        if names is None:
            try:
                names = {p.name.lower() for p in (out / rel).iterdir()} if (out / rel).is_dir() else set()
            except OSError:
                names = set()
        low = name.lower()
        if low not in names and not any(low + e in names for e in extra):
            return None
        return owned.get(str(rel / name), "")

    return owner


def renamed(name, base, suffix, note=""):
    """名字因为和别的条目重复而加了序号时，在说明里写一句，用户才知道为什么多了个 (2)。"""
    return note if name == base + suffix else "；".join(x for x in ("和别的条目同名，加了序号", note) if x)


def add_doc(namer, kind, token, url, title, note=""):
    """一篇文档：正文存成 <名字>.md，图片附件存进 <名字>/，官方格式是 <名字>.pdf 等，所以这些名字都要占住。"""
    base, key = safe_name(title), "doc:" + token
    stem = namer.take(base, key=key, extra=DOC_EXTS)
    for e in DOC_EXTS:
        namer.used[(stem + e).lower()] = key
    return {"kind": kind, "token": token, "url": url or "", "stem": stem, "note": renamed(stem, base, "", note)}


def walk_drive(client, token, title, max_depth, depth=0, seen=None, where=None, namer=None, rel=Path("")):
    """把一个云空间文件夹（连同子文件夹）整理成一棵树。接口一次只返回一层，子文件夹要再问一次。
    where(rel) 返回某一层目录的 owner（见 owner_lookup）；namer 是最外层共用的起名器；rel 是这一层放在输出目录的哪里。"""
    seen = set() if seen is None else seen
    node = {"name": title or "我的空间", "token": token, "items": [], "folders": [], "truncated": False}
    if max_depth and depth >= max_depth:
        node["truncated"] = True
        return node
    namer = namer or Namer(owner=where(rel) if where else None)
    sub = []
    for e in list_folder(client, token):
        typ, tk, note = e.get("type"), e.get("token") or "", ""
        if typ == "shortcut":  # 快捷方式：按它指向的那个东西处理
            info = e.get("shortcut_info") or {}
            typ, tk, note = info.get("target_type"), info.get("target_token") or "", "快捷方式"
        name = e.get("name")
        if not tk:
            continue
        if typ == "folder" or "/drive/folder/" in (e.get("url") or ""):
            if tk in seen:  # 防止快捷方式指回上级目录时无限递归
                continue
            seen.add(tk)
            sub.append((namer.take(safe_name(name), key="folder:" + tk), tk))
        elif typ in EXPORT_TYPE:
            node["items"].append(add_doc(namer, typ, tk, doc_url(client, typ, tk), name, note))
        elif typ == "file":
            root, ext = split_name(name)
            base = safe_name(root)
            nm = namer.take(base, ext, key="file:" + tk)
            node["items"].append({"kind": "file", "token": tk, "name": nm, "note": renamed(nm, base, ext, note),
                                  "url": e.get("url") or ""})
        else:
            node["items"].append({"kind": "other", "type": typ or "未知", "name": name, "note": note,
                                  "url": e.get("url") or ""})
    for name, tk in sub:
        node["folders"].append(walk_drive(client, tk, name, max_depth, depth + 1, seen, where, None, rel / name))
    return node


def walk_wiki(client, node, max_depth, depth=0, where=None, namer=None, rel=Path("")):
    """把一个知识库节点（连同子节点）整理成一棵树。obj_type 为 wiki 的节点是目录。"""
    out = {"name": node.get("title") or "知识库", "token": node.get("node_token") or node.get("space_id"),
           "items": [], "folders": [], "truncated": False}
    if max_depth and depth >= max_depth:
        out["truncated"] = True
        return out
    namer = namer or Namer(owner=where(rel) if where else None)
    space, sub = node.get("space_id") or "my_library", []
    for c in list_wiki(client, space, node.get("node_token")):
        typ, title = c.get("obj_type"), c.get("title")
        if typ == "wiki":
            sub.append((namer.take(safe_name(title), key="folder:" + c["node_token"]), c))
        elif typ in EXPORT_TYPE:
            out["items"].append(add_doc(namer, typ, c.get("obj_token"), "%s/wiki/%s" % (client.www, c["node_token"]), title))
        else:
            out["items"].append({"kind": "other", "type": typ or "未知", "name": title, "note": "",
                                 "url": "%s/wiki/%s" % (client.www, c.get("node_token"))})
    for name, c in sub:
        out["folders"].append(walk_wiki(client, dict(c, title=name), max_depth, depth + 1, where, None, rel / name))
    return out


def target_key(target):
    """目标自己的标识：同一个文件夹或知识库重复运行时，要拿到同一个子文件夹名字。"""
    if target["mode"] == "drive":
        return "folder:" + (target.get("token") or "")
    if target["mode"] == "wiki":
        return "folder:" + (target["node"].get("node_token") or "")
    return "space:" + (target.get("space") or "my_library")


def build_tree(client, target, max_depth, where=None, namer=None, base=Path("")):
    """where 和 namer 只在 run 时传（要看磁盘上已有的名字）；base 是这棵树放进输出目录的哪个子文件夹（一次备份多个文件夹、知识库时用）。"""
    if target["mode"] == "drive":
        return walk_drive(client, target["token"], target["title"], max_depth, where=where, namer=namer, rel=base)
    if target["mode"] == "wiki":
        return walk_wiki(client, target["node"], max_depth, where=where, namer=namer, rel=base)
    if target["mode"] == "wiki_root":
        return walk_wiki(client, {"space_id": target.get("space") or "my_library", "title": target["title"]}, max_depth,
                         where=where, namer=namer, rel=base)
    namer = namer or Namer((STATE_NAME, MANIFEST_NAME))
    kind = target["kind"]
    title = target["title"] or doc_title(client, target["token"], kind)
    if kind in EXPORT_TYPE:
        item = add_doc(namer, kind, target["token"], target["url"], title)
    else:
        item = {"kind": "other", "type": kind or "未知", "name": title, "note": ""}
    return {"name": safe_name(title), "token": target["token"], "items": [item], "folders": []}


def flatten(node, base=Path("")):
    """按目录顺序展开成一张清单：[{"rel": 相对路径, "item": 条目}]。文件夹也是一行，第一行是这个目标自己。"""
    rows = [{"rel": base, "item": {"kind": "folder", "name": node["name"], "truncated": node.get("truncated"), "token": node.get("token")}}]
    for it in node["items"]:
        n = it.get("stem") or it.get("name")  # 不支持的类型只有名字，也要去掉不能当文件名的字符
        rows.append({"rel": base / (n if it["kind"] != "other" else safe_name(n)), "item": it})
    for sub in node["folders"]:
        rows += flatten(sub, base / sub["name"])
    return rows


def owners_of(rows, root=None, key=""):
    """本地名字 -> 云端条目的标识。文档按名字（不含后缀），原始文件按文件名，文件夹按目录名。
    传进来的是某个目标展开后的清单，第一行（目标自己）不算，由 root / key 指定。"""
    res = {} if root is None else {root: key}
    for r in rows[1:]:
        it, rel = r["item"], str(r["rel"])
        if it["kind"] in EXPORT_TYPE:
            res[rel] = "doc:" + it["token"]
        elif it["kind"] == "file":
            res[rel] = "file:" + it["token"]
        elif it["kind"] == "folder" and it.get("token"):
            res[rel] = "folder:" + it["token"]
    return res


def probe_size(client, token):
    """问一下文件多大（只请求第 1 个字节）。返回 (字节数 或 None, 错误说明)。"""
    try:
        status, headers, body = client.open("/drive/v1/files/%s/download" % token, {"Range": "bytes=0-0"})
    except RuntimeError as e:
        return None, str(e)
    body.close()
    if status == 206:
        m = re.search(r"/(\d+)$", headers.get("Content-Range") or "")
        return (int(m.group(1)) if m else None), ""
    if status == 200:  # 服务端不支持分段：整个文件会开始下发，立刻关掉
        return int(headers.get("Content-Length") or 0) or None, ""
    if status == 403:
        return None, "没有下载权限（HTTP 403）"
    if status == 404:
        return None, "文件不存在或已删除（HTTP 404）"
    return None, "HTTP %d" % status


def probe_files(client, rows):
    """给每个原始文件量一下大小，结果记在条目上。"""
    files = [r["item"] for r in rows if r["item"]["kind"] == "file"]
    for i, it in enumerate(files, 1):
        it["size"], it["size_error"] = probe_size(client, it["token"])
        if len(files) >= 20 and (i % 20 == 0 or i == len(files)):
            say("  已量出大小 %d/%d 个文件" % (i, len(files)))
    return files


def print_tree(node, limit=300):
    lines = []

    def rec(n, indent):
        if n["name"]:  # 名字留空表示这一层不显示（单篇文档时用）
            lines.append("%s[目录] %s%s" % (indent, n["name"], "（更深的层级没有列出）" if n.get("truncated") else ""))
        for it in n["items"]:
            kind = it["kind"]
            label = TYPE_LABEL.get(kind, it.get("type") or kind)
            extra = ""
            if kind == "file":
                if it.get("size_error"):
                    extra = "  %s" % it["size_error"]
                elif it.get("size") is not None:
                    extra = "  %s" % human(it["size"])
            elif kind not in EXPORT_TYPE:
                extra = "  暂不支持导出"
            if it.get("note"):
                extra += "  " + it["note"]
            lines.append("%s%s %s（%s）%s" % (indent, "[文件]" if kind == "file" else ("[文档]" if kind in EXPORT_TYPE else "[其他]"),
                                             it.get("stem") or it.get("name"), label, extra))
        for s in n["folders"]:
            rec(s, indent + "  ")

    rec(node, "")
    for line in lines[:limit]:
        say(line)
    if len(lines) > limit:
        say("…（共 %d 行，只列了前 %d 行）" % (len(lines), limit))


def summarize(rows):
    c = {"doc": 0, "file": 0, "other": 0, "folder": 0, "bytes": 0, "unknown": 0}
    for i, r in enumerate(rows):
        it = r["item"]
        if it["kind"] in EXPORT_TYPE:
            c["doc"] += 1
        elif it["kind"] == "file":
            c["file"] += 1
            if it.get("size") is None:
                c["unknown"] += 1
            else:
                c["bytes"] += it["size"]
        elif it["kind"] == "folder":
            c["folder"] += 0 if i == 0 else 1  # 第一行是目标本身，不算「文件夹」
        else:
            c["other"] += 1
    return c


# ---------------------------------------------------------------- 下载
BIN_DIRS = [Path.home() / ".local" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]  # PATH 里没有时再去这些地方找


def find_cli():
    p = shutil.which("feishu-docx") or next((str(d / "feishu-docx") for d in BIN_DIRS if (d / "feishu-docx").exists()), None)
    if p:
        return p
    uv = shutil.which("uv") or next((str(d / "uv") for d in BIN_DIRS if (d / "uv").exists()), None)
    if uv:
        try:
            d = subprocess.run([uv, "tool", "dir"], capture_output=True, text=True, timeout=20).stdout.strip()
            cand = Path(d) / "feishu-docx" / "bin" / "feishu-docx"
            if cand.exists():
                return str(cand)
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def export_markdown(cli, client, item, folder, overwrite=False):
    """正文和图片附件交给 feishu-docx（它处理各种文档块），存成 <名字>.md 和 <名字>/。"""
    md = folder / (item["stem"] + ".md")
    if md.exists() and md.stat().st_size and not overwrite:
        return "已存在", md.stat().st_size, ""
    cmd = [cli, "export", item["url"], "-o", str(folder), "-n", item["stem"]]
    if client.lark:
        cmd.append("--lark")
    p = subprocess.run(cmd, capture_output=True, text=True, env=dict(os.environ, COLUMNS="240", NO_COLOR="1"))
    if p.returncode == 0 and md.exists():
        return "成功", md.stat().st_size, ""
    tail = " | ".join((p.stdout + p.stderr).strip().splitlines()[-3:])
    return "失败", 0, "feishu-docx export 失败：%s" % tail[-300:]


def poll_export(client, ticket, token):
    """等导出任务出结果。查询接口限频 100 次/分钟，两次查询之间至少隔 0.8 秒。"""
    deadline = time.time() + 9 * 60  # 导出完成 10 分钟后文件会被清理，所以最多等 9 分钟
    while True:
        time.sleep(0.8)
        res = client.call("GET", "/drive/v1/export_tasks/" + ticket, params={"token": token}).get("result") or {}
        if res.get("job_status") not in (1, 2):  # 0 成功，其余失败
            return res
        if time.time() > deadline:
            return {"job_status": 108}


def looks_like(content, ext):
    if ext == "pdf":
        return content.startswith(b"%PDF")
    return content.startswith(b"PK\x03\x04")  # docx、xlsx 本质是 zip


def export_official(client, token, typ, ext, target, overwrite=False, sub_id=None):
    """官方格式导出：创建任务 → 等结果 → 下载。保留 Markdown 存不下的样式（单元格底色等）。"""
    if target.exists() and target.stat().st_size and not overwrite:
        return "已存在", target.stat().st_size, ""
    body = {"file_extension": ext, "token": token, "type": typ}
    if sub_id:
        body["sub_id"] = sub_id  # 多维表格里只导出某一张数据表时用
    data = client.call("POST", "/drive/v1/export_tasks", body=body)
    res = poll_export(client, data["ticket"], token)
    if res.get("job_status") != 0:
        st = res.get("job_status")
        return "失败", 0, "导出失败：%s" % (res.get("job_error_msg") or EXPORT_ERROR.get(st, "job_status=%s" % st))
    buf = bytearray()
    for attempt in range(6):  # 大文件容易断线，断了就从断点接着下
        try:
            status, _, body = client.open("/drive/v1/export_tasks/file/%s/download" % res["file_token"],
                                          {"Range": "bytes=%d-" % len(buf)} if buf else None)
            try:
                if status == 404:
                    return "失败", 0, "导出文件已过期（导出完成 10 分钟后会被清理），重新运行即可"
                if status not in (200, 206):
                    return "失败", 0, "下载导出文件失败：HTTP %d" % status
                if status == 200:
                    buf = bytearray()
                while True:
                    chunk = body.read(1 << 20)
                    if not chunk:
                        break
                    buf += chunk
            finally:
                body.close()
            break
        except (OSError, http.client.HTTPException) as e:  # IncompleteRead 不是 OSError
            if attempt == 5:
                return "失败", 0, "下载多次中断：%s" % e
            time.sleep(3 * (attempt + 1))
    content = bytes(buf)
    if not looks_like(content, ext):
        return "失败", 0, "下载到的内容不是 %s 文件" % ext
    target.write_bytes(content)
    return "成功", len(content), ""


def download_file(client, item, folder, overwrite=False):
    """下载上传的原始文件。先存成 .part，下完再改成正式名字，中断后接着下。"""
    target, part = folder / item["name"], folder / (item["name"] + ".part")
    size = item.get("size")
    if target.exists() and target.stat().st_size and not overwrite and not (size and target.stat().st_size != size):
        return "已存在", target.stat().st_size, ""
    if overwrite:
        have = 0
    else:
        have = part.stat().st_size if part.exists() else 0
    if size and have > size:
        part.unlink()
        have = 0
    for attempt in range(6):
        try:
            status, _, body = client.open("/drive/v1/files/%s/download" % item["token"], {"Range": "bytes=%d-" % have} if have else None)
            try:
                if status == 403:
                    return "失败", 0, "没有下载权限（HTTP 403）：需要在飞书里确认自己能下载这个文件"
                if status == 404:
                    return "失败", 0, "文件不存在或已删除（HTTP 404）"
                if status not in (200, 206):
                    return "失败", 0, "HTTP %d" % status
                if status == 200:
                    have = 0  # 服务端不支持断点，从头下
                    total = int(body.headers.get("Content-Length") or 0) or None
                else:
                    m = re.search(r"/(\d+)$", body.headers.get("Content-Range") or "")
                    total = int(m.group(1)) if m else size
                with open(part, "ab" if have else "wb") as f:
                    while True:
                        chunk = body.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        have += len(chunk)
            finally:
                body.close()
        except (OSError, http.client.HTTPException) as e:
            if attempt == 5:
                return "失败", 0, "下载多次中断：%s" % e
            time.sleep(3 * (attempt + 1))
            continue
        if total and have != total:  # 连接中途断了：从断点接着下
            if attempt == 5:
                return "失败", 0, "下载不完整（%s / %s），重新运行会接着下" % (human(have), human(size))
            continue
        part.replace(target)
        return "成功", have, ""
    return "失败", 0, "下载未完成"


def backup_doc(cli, client, item, folder, args, state):
    """处理一篇文档，返回清单里的几行：[相对路径, 类型, 状态, 大小, 说明]。"""
    kind, rows, link = item["kind"], [], item.get("url") or ""
    tip = same_name_tip(item)

    def add(target, typ, st, size, note):
        rows.append([str(target), typ, st, size or "", note or tip, link])
        if st == "失败":
            state["fail"] += 1

    if kind in ("docx", "sheet", "bitable") and not args.no_md:
        say("    导出 Markdown（含图片、附件）…")
        st, size, note = export_markdown(cli, client, item, folder, args.overwrite)
        add(folder / (item["stem"] + ".md"), "Markdown", st, size, note)
    elif kind == "doc" and not args.no_md:
        add(folder / item["stem"], "Markdown", "不支持", 0, "旧版文档没有 Markdown 导出，只有下面的官方格式")
    if not args.no_official:
        for ext in (["pdf"] if args.pdf_only else EXPORT_EXTS[kind]):
            say("    导出 %s…" % ext.upper())
            target = folder / ("%s.%s" % (item["stem"], ext))
            try:
                st, size, note = export_official(client, item["token"], EXPORT_TYPE[kind], ext, target, args.overwrite)
            except (ApiError, RuntimeError, KeyError) as e:
                if kind == "bitable" and isinstance(e, ApiError):
                    export_bitable_tables(client, item, folder, add, args.overwrite)
                    break
                st, size, note = "失败", 0, str(e)[:300]
            add(target, ext.upper(), st, size, note)
    return rows


def export_bitable_tables(client, item, folder, add, overwrite=False):
    """整张多维表格导出被拒时，退回按数据表逐个导出成 xlsx。"""
    try:
        tables = client.call("GET", "/bitable/v1/apps/%s/tables" % item["token"], params={"page_size": 100}).get("items") or []
    except ApiError as e:
        add(folder / item["stem"], "XLSX", "失败", 0, "整表导出被拒，列数据表也失败：%s" % e)
        return
    for tb in tables:
        target = folder / ("%s-%s.xlsx" % (item["stem"], safe_name(tb.get("name"), 40)))  # 表名截短，免得文件名超长
        try:
            st, size, note = export_official(client, item["token"], "bitable", "xlsx", target, overwrite,
                                             sub_id=tb.get("table_id"))
        except (ApiError, RuntimeError, KeyError) as e:
            st, size, note = "失败", 0, str(e)[:300]
        add(target, "XLSX", st, size, note)


def write_manifest(out, rows):
    """写备份清单。同一个文件出现多行时以最后一行为准（同一个条目列了两次，或者这次是重跑）。"""
    path = out / MANIFEST_NAME
    last = {}
    for r in rows:
        last[(r[0], r[1])] = r
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # 带 BOM，Excel 才能直接看出中文
        w = csv.writer(f)
        w.writerow(["文件（相对输出目录）", "类型", "状态", "大小（字节）", "说明", "云端链接"])
        for r in last.values():
            w.writerow(r)
    return path


def load_manifest(out):
    """以前备份写下的清单（不含表头）。读不出来就当没有。"""
    try:
        with open(out / MANIFEST_NAME, encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
    except (OSError, ValueError, csv.Error):
        return []
    if rows and rows[0] and rows[0][0] == "文件（相对输出目录）":
        rows = rows[1:]
    return [r for r in rows if len(r) == 6]


def untouched(old, rows, args):
    """以前的清单里，这次运行不会写到的行：原样保留。这样分几次备份到同一个目录，清单不会只剩最后一次的。"""
    exact, tables = set(), []
    for r in rows:
        it, rel = r["item"], str(r["rel"])
        if it["kind"] not in EXPORT_TYPE:  # 原始文件和不支持的类型各占一行
            if it["kind"] != "folder":
                exact.add(rel)
            continue
        if not args.no_md:
            exact.add(rel + ".md")
        if not args.no_official:  # 只算这次真的会生成的官方格式
            exact.update("%s.%s" % (rel, ext) for ext in (["pdf"] if args.pdf_only else EXPORT_EXTS[it["kind"]]))
            if it["kind"] == "bitable":
                tables.append(rel + "-")  # 整表导出被拒时按数据表导出：<名字>-<表名>.xlsx
    return [r for r in old if r[0] not in exact and not (r[0].endswith(".xlsx") and r[0].startswith(tuple(tables)))]


def same_name_tip(item):
    """名字因为和别的条目重复而加了序号时，清单的「说明」里写一句。"""
    return "和别的条目同名，加了序号" if "加了序号" in item.get("note", "") else ""


def load_owners(out):
    try:
        data = json.loads((out / STATE_NAME / OWNERS_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_owners(out, owned):
    d = out / STATE_NAME
    d.mkdir(parents=True, exist_ok=True)
    (d / OWNERS_NAME).write_text(json.dumps(owned, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def save_plans(out, trees):
    """把目录结构存一份（不含任何 token），方便以后对照。一次备份了多个目标、或者分几次备份到同一个目录时，各存一份；
    同名的那个（比如重跑同一个目标）会被新的替换。"""
    d = out / STATE_NAME
    d.mkdir(parents=True, exist_ok=True)
    try:
        old = json.loads((d / "结构.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = []
    if isinstance(old, dict):
        old = [old]  # 以前的版本一次只存一个目标

    def clean(n):
        return {
            "name": n["name"],
            "truncated": bool(n.get("truncated")),
            "items": [{k: it[k] for k in ("kind", "stem", "name", "type", "size", "note") if k in it} for it in n["items"]],
            "folders": [clean(s) for s in n["folders"]],
        }

    # 单篇文档用实际存下来的名字（可能带 (2)）作标题，同名的两篇才不会互相顶掉
    new = [clean(dict(t, name=t["items"][0]["stem"] if is_single(t) else t["name"])) for t in trees]
    names = {t["name"] for t in new}
    trees = [t for t in old if isinstance(t, dict) and t.get("name") not in names] + new
    (d / "结构.json").write_text(json.dumps(trees, ensure_ascii=False, indent=1), encoding="utf-8")


def is_single(tree):
    return not tree["folders"] and len(tree["items"]) == 1 and tree["items"][0].get("token") == tree.get("token")


def cmd_plan(args):
    client = Client()
    trees = [build_tree(client, parse_target(t), args.max_depth) for t in args.target]
    rowsets = [flatten(t) for t in trees]
    rows = sum(rowsets, [])
    for i, tree in enumerate(trees, 1):
        say("%s目标：%s" % ("[%d/%d] " % (i, len(trees)) if len(trees) > 1 else "", tree["name"]))
        if is_single(tree):
            print_tree({"name": "", "items": tree["items"], "folders": []})
            say("（单篇，文件直接存进输出目录，不另建文件夹）")
        else:
            print_tree(tree)
            if len(trees) > 1:
                say("（文件夹 / 知识库：放进输出目录下以它的名字命名的子文件夹）")
    if not args.no_sizes:
        probe_files(client, rows)
    parts = [summarize(rs) for rs in rowsets]  # 每个目标各算一次：目标自己那一行不算「文件夹」
    c = {k: sum(p[k] for p in parts) for k in ("folder", "doc", "file", "other", "bytes", "unknown")}
    say("%s共 %d 个文件夹，%d 篇文档，%d 个原始文件（%s%s），%d 项暂不支持导出" % (
        ("共 %d 个目标，" % len(trees)) if len(trees) > 1 else "", c["folder"], c["doc"], c["file"], human(c["bytes"]),
        ("，另有 %d 个量不出大小" % c["unknown"]) if c["unknown"] else "", c["other"]))
    say("这是预览，没有下载任何东西。确认后用 run。")
    if args.out:
        out = Path(args.out).expanduser().resolve()
        save_plans(out, trees)
        say("结构已存到 %s" % (out / STATE_NAME / "结构.json"))
    return 0


def cmd_run(args):
    cli = find_cli()
    if not cli:
        raise SystemExit("没有找到 feishu-docx 命令。先按 skill 里的步骤安装它。")
    client = Client()
    targets = [parse_target(t) for t in args.target]
    out = Path(args.out).expanduser().resolve()
    looks_old = (out / STATE_NAME).exists() or (out / MANIFEST_NAME).exists()  # 像是以前备份过
    if out.is_dir() and any(out.iterdir()) and not looks_old and not args.allow_existing:
        raise SystemExit("输出目录里已经有别的文件：%s\n为了不混在一起，请换一个空文件夹；确定要放在一起就加 --allow-existing。" % out)
    out.mkdir(parents=True, exist_ok=True)
    owned, old = load_owners(out), load_manifest(out)
    where = lambda rel: owner_lookup(out, rel, owned)  # noqa: E731
    top = Namer((STATE_NAME, MANIFEST_NAME), owner=where(Path("")))  # 输出目录最外层的名字：多个目标共用，也和以前备份过的对得上
    plans, rows = [], []
    for target in targets:
        if len(targets) > 1 and target["mode"] != "single":
            # 一次备份多个目标：文件夹、知识库各放进以它的名字命名的子文件夹，单篇文档的文件直接放在输出目录里
            name = top.take(safe_name(target["title"]), key=target_key(target))
            tree, base = build_tree(client, target, args.max_depth, where=where, base=Path(name)), name
        else:
            tree, base = build_tree(client, target, args.max_depth, where=where, namer=top), ""
        rs = flatten(tree, Path(base))  # 多个目标时，文件夹、知识库的内容都在它的子文件夹里
        owned.update(owners_of(rs, root=base or None, key=target_key(target)))
        rows += rs
        plans.append((tree, base))
    save_owners(out, owned)  # 先记下每个名字对应哪个云端条目再开始下载：中途停下，重新运行时名字不变
    save_plans(out, [t for t, _ in plans])
    for tree, base in plans:
        say("目标：%s -> %s" % (tree["name"], out / base if base else out))
    state, manifest, t0 = {"fail": 0}, [], time.time()
    keep = untouched(old, rows, args)

    def flush():
        return write_manifest(out, keep + manifest)

    if not args.no_sizes and not args.no_files:
        probe_files(client, rows)

    for r in rows:  # 文件夹先建好（空的也要有）；不支持的类型要进清单，不能悄悄漏掉
        it = r["item"]
        if it["kind"] == "folder":
            (out / r["rel"]).mkdir(parents=True, exist_ok=True)
        elif it["kind"] == "other":
            manifest.append([str(r["rel"]), TYPE_LABEL.get(it["type"], it["type"]), "不支持", "",
                             "这种类型没有导出接口，只能在飞书里手动下载", it.get("url") or ""])

    docs = [r for r in rows if r["item"]["kind"] in EXPORT_TYPE]
    for i, r in enumerate(docs, 1):  # 文档一篇一篇来：每篇都要跑 feishu-docx，再等官方导出
        say("[%d/%d] %s" % (i, len(docs), r["rel"].name))
        results = backup_doc(cli, client, r["item"], out / r["rel"].parent, args, state)
        for row in results:  # 清单里记相对输出目录的路径，文件夹挪走以后仍然对得上
            row[0] = os.path.relpath(row[0], out)
        manifest += results
        bad = "；".join(x[4] for x in results if x[2] == "失败")
        say("    " + ("✗ " + bad[:200] if bad else "完成"))
        flush()  # 每篇之后都存一次，中途停下也有记录

    files = [] if args.no_files else [r for r in rows if r["item"]["kind"] == "file"]
    if files:
        say("下载 %d 个原始文件（%d 个同时下）" % (len(files), args.jobs))

        def one(r):
            try:
                return r, download_file(client, r["item"], out / r["rel"].parent, args.overwrite)
            except (ApiError, RuntimeError) as e:
                return r, ("失败", 0, str(e)[:300])

        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
            for i, (r, (st, size, note)) in enumerate(ex.map(one, files), 1):
                manifest.append([str(r["rel"]), "原始文件", st, size or "", note or same_name_tip(r["item"]), r["item"].get("url") or ""])
                if st == "失败":
                    state["fail"] += 1
                say("[%d/%d] %s %s%s" % (i, len(files), r["rel"].name, st, ("  " + note[:160]) if st == "失败" else ""))

    ok = sum(1 for r in manifest if r[2] in ("成功", "已存在"))
    path = flush()
    say("")
    say("完成：成功或已有 %d 项，失败 %d 项，不支持 %d 项，用时 %.0f 分钟" % (
        ok, state["fail"], sum(1 for r in manifest if r[2] == "不支持"), (time.time() - t0) / 60))
    say("输出目录：%s" % out)
    say("备份清单：%s" % path)
    bad = [r for r in manifest if r[2] in ("失败", "不支持")]
    for r in bad[:40]:
        say("  [%s] %s  %s" % (r[2], r[0], r[4]))
    if len(bad) > 40:
        say("  …其余见备份清单")
    return 2 if state["fail"] else 0


# ---------------------------------------------------------------- 登录与环境
def cmd_config(args):
    """保存应用配置。App Secret 从剪贴板（Mac）或隐藏输入读取，全程不打印、不经过对话。"""
    cli = find_cli()
    if not cli:
        raise SystemExit("没有找到 feishu-docx 命令。先按 skill 里的步骤安装它。")
    aid = args.app_id.strip()
    if not re.fullmatch(r"cli_[A-Za-z0-9]+", aid):
        raise SystemExit("App ID 的样子不对（应该是 cli_ 开头的一串，在飞书开放平台应用的「凭证与基础信息」里）。收到的是：%s" % aid[:40])
    if args.secret_stdin:
        secret, where = sys.stdin.readline().strip(), "输入"
    elif platform.system() == "Darwin" and shutil.which("pbpaste"):
        secret, where = subprocess.run(["pbpaste"], capture_output=True, text=True).stdout.strip(), "剪贴板"
    else:
        import getpass
        secret, where = getpass.getpass("请粘贴 App Secret（输入时不会显示）：").strip(), "输入"
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", secret):
        raise SystemExit("从%s读到的内容不像 App Secret（应该是一串 16 位以上的字母和数字）。\n"
                         "请回到飞书开放平台，点 App Secret 右边的「复制」按钮（不要点「重置」），再运行一次；"
                         "也可以用 --secret-stdin 从输入里给。" % where)
    p = subprocess.run([cli, "config", "set", "--app-id", aid, "--app-secret", secret, "--auth-mode", "oauth"]
                       + (["--lark"] if args.lark else []), capture_output=True, text=True)
    if platform.system() == "Darwin" and shutil.which("pbcopy"):
        subprocess.run(["pbcopy"], input=b"", check=False)  # 用完就把剪贴板清掉
    if p.returncode != 0:
        raise SystemExit("保存失败：%s" % " | ".join((p.stdout + p.stderr).strip().splitlines()[-3:])[-400:])
    say("已保存应用配置（App ID %s…%s），剪贴板已清空。下一步：authorize" % (aid[:7], aid[-4:]))
    return 0


def permission_report(client):
    """逐项检查能力是否可用。令牌的权限 = 应用上所有已开通的权限，所以直接看令牌就够。"""
    have, lines, missing = client.scopes(), [], []
    for title, any_of in NEEDED:
        ok = any(s in have for s in any_of)
        lines.append(("✓" if ok else "✗") + " " + title + ("" if ok else "（缺 %s）" % " 或 ".join(any_of)))
        if not ok:
            missing.append(title)
    return lines, missing


def cmd_doctor(args):
    mac = platform.system() == "Darwin"
    cli = find_cli()
    print("== 环境检查 ==")
    if mac:
        say("✓ 系统：macOS（验证过的环境）")
    else:
        say("! 系统：%s（这个流程只在 macOS 上验证过，其它系统可能要调整「打开链接」「读剪贴板」的命令）" % platform.system())
    if not cli:
        say("✗ feishu-docx 命令行工具：没安装")
        say("安装方法（需要联网，大约 1 分钟）：")
        say('  curl -LsSf https://astral.sh/uv/install.sh | sh')
        say('  source "$HOME/.local/bin/env"')
        say("  uv tool install feishu-docx")
        say("下一步：安装完再运行 doctor")
        return 1
    ver = ""
    try:
        ver = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    say("✓ feishu-docx 命令行工具：%s（%s）" % (ver or "已安装", cli))
    if not CONFIG_FILE.exists() or not (Client().app_id and Client().app_secret):
        say("✗ 应用配置：还没填 App ID / App Secret")
        say("下一步：还没有应用的话先照 app-setup.md 创建一个；有了之后运行 config --app-id <App ID>（Secret 从剪贴板读）")
        return 1
    client = Client()
    aid = client.app_id
    say("✓ 应用配置：App ID %s…%s" % (aid[:7], aid[-4:]) if len(aid) > 12 else "✓ 应用配置：已填 App ID")
    try:
        client.token()
    except NeedAuth as e:
        say("✗ 登录：%s" % e)
        say("下一步：运行 authorize")
        return 1
    except RuntimeError as e:
        say("✗ 联系不上飞书服务器：%s" % e)
        return 1
    left = (float(client._load_token().get("expires_at") or 0) - time.time()) / 3600
    say("✓ 登录：已授权（令牌可自动续期，剩余 %.1f 小时）" % left)
    print("== 权限检查 ==")
    lines, missing = permission_report(client)
    for line in lines:
        say(line)
    try:
        client.call("GET", "/drive/v1/files", params={"page_size": 1})
        say("✓ 列文件夹：接口可以调用")
        listed = True
    except (ApiError, RuntimeError) as e:
        say("✗ 列文件夹：接口拒绝（%s）" % str(e)[:400])
        listed = False
    rest = [m for m in missing if m != "列文件夹、下载原始文件"]
    if listed and not rest:
        say("一切就绪。可以直接 plan / run。")
        return 0
    say("下一步：到飞书开放平台这个应用的「权限管理」里开通上面缺的权限，再运行一次 doctor。")
    say("  · 标着「需审批」的权限要等管理员审批通过、并发布版本后才生效。")
    say("  · 权限开通了但这里还是 ✗，就运行 authorize --force 重新登录一次。")
    say("  · 只备份文档链接、暂时不需要列文件夹的，可以 authorize --light 先开始。")
    return 1


def cmd_authorize(args):
    cli = find_cli()
    client = Client()
    if not cli:
        raise SystemExit("没有找到 feishu-docx 命令。先按 skill 里的步骤安装它。")
    if not (client.app_id and client.app_secret):
        raise SystemExit("还没有配置应用。先运行：config --app-id <App ID>")
    scopes = args.scopes or [s for s in SCOPES if not (args.light and s in LIGHT_WITHOUT)]
    bak = TOKEN_FILE.with_name("token.json.bak")
    if args.force and TOKEN_FILE.exists():  # 重新授权：把旧令牌挪到一边（不删），否则 feishu-docx 会直接用旧的
        os.replace(TOKEN_FILE, bak)

    def undo():  # 新授权没成，就把旧令牌放回去，别让人平白无故掉线
        if args.force and bak.exists() and not TOKEN_FILE.exists():
            os.replace(bak, TOKEN_FILE)
            say("旧的登录已还原，可以照常使用。")
    # feishu-docx auth 会自己生成一个授权链接并打开浏览器，但它申请的权限比需要的多，应用没开通就会报 20027。
    # 所以这里阻止它打开浏览器，从它的输出里取出 state，自己拼一个只含上面这些权限的链接。
    env = dict(os.environ, BROWSER="/usr/bin/true" if os.path.exists("/usr/bin/true") else "true", COLUMNS="1000", NO_COLOR="1")
    p = subprocess.Popen([cli, "auth"] + (["--lark"] if client.lark else []), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, env=env)
    buf = []
    # 逐行收输出（readlines 会等到进程结束才返回，不能用）
    reader = threading.Thread(target=lambda: buf.extend(iter(p.stdout.readline, "")), daemon=True)
    reader.start()

    def text():
        return "".join(x.rstrip("\r\n") for x in buf)  # 去掉换行，防止链接被折行

    state, t0 = None, time.time()
    while time.time() - t0 < 30:
        m = re.search(r"state=([A-Za-z0-9_-]+)", text())
        if m:
            state = m.group(1)
            break
        if p.poll() is not None:  # 进程已经结束：把它打印过的内容收齐再判断
            reader.join(5)
            m = re.search(r"state=([A-Za-z0-9_-]+)", text())
            state = m.group(1) if m else None
            break
        time.sleep(0.2)
    if not state:
        p.wait()
        out = "".join(buf)
        if p.returncode == 0:
            say("已经是登录状态，不需要重新授权。")
            lines, _ = permission_report(client)
            for line in lines:
                say(line)
            return 0
        undo()
        say("启动授权失败：\n%s" % out[-600:])
        return 1
    url = "%s/open-apis/authen/v1/authorize?%s" % (client.accounts, urllib.parse.urlencode({
        "client_id": client.app_id, "response_type": "code", "redirect_uri": REDIRECT_URI,
        "scope": " ".join(scopes), "state": state}))
    say("请在 2 分钟内完成授权：浏览器里会打开飞书的授权页，点「授权」。")
    say("如果浏览器没有自动打开，手动打开这个链接：\n%s" % url)
    say("如果同时弹出了另一个报错（20027）的页面，那是 feishu-docx 自带的链接，关掉它即可。")
    system = platform.system()
    opener = "open" if system == "Darwin" else ("xdg-open" if system == "Linux" else None)
    if opener:
        try:
            subprocess.run([opener, url], capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        p.wait(timeout=135)
    except subprocess.TimeoutExpired:
        p.kill()
        undo()
        say("等了 2 分钟没有收到授权结果。确认已在浏览器点了「授权」后，重新运行 authorize。")
        return 1
    out = "".join(buf)
    if p.returncode == 0 and "授权成功" in out:
        if args.force and bak.exists():
            bak.unlink()  # 新令牌已经生效，旧的备份可以扔了
        say("授权成功。令牌已保存，以后不用重复授权。")
        print("== 权限检查 ==")
        lines, missing = permission_report(client)
        for line in lines:
            say(line)
        if missing:
            say("这些能力现在用不了：%s。到飞书开放平台的「权限管理」里开通后重新运行 authorize。" % "、".join(missing))
        return 0
    undo()
    say("授权没有完成。常见原因：")
    say("  1. 授权页报 20027：应用没有开通这次申请的某个权限，或者开通了但还没发布版本。")
    say("     权限都开通后重新运行 authorize；只想先用文档链接的，可以加 --light 少申请几项。")
    say("  2. 页面一直没点「授权」，或者还没登录飞书网页版：登录后重新运行 authorize。")
    say("  3. 其它情况，feishu-docx 的输出是：\n%s" % out[-600:])
    return 1


def main():
    ap = argparse.ArgumentParser(description="飞书云空间 / 知识库 → 本地备份（只读）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="检查环境并说明下一步")
    cf = sub.add_parser("config", help="保存应用配置（App Secret 从剪贴板读，不打印）")
    cf.add_argument("--app-id", required=True, help="应用的 App ID，cli_ 开头")
    cf.add_argument("--lark", action="store_true", help="用的是 Lark（海外版）")
    cf.add_argument("--secret-stdin", action="store_true", help="从标准输入读 App Secret（非 Mac 系统用）")
    au = sub.add_parser("authorize", help="登录授权（只申请只读权限）")
    au.add_argument("--light", action="store_true", help="少申请多半要管理员审批的两项（知识库、列文件夹）")
    au.add_argument("--scopes", nargs="+", help="自己指定要申请的权限")
    au.add_argument("--force", action="store_true", help="已经有登录也重新授权（旧令牌会挪到 token.json.bak）")
    for name, hlp in (("plan", "只列清单，不下载"), ("run", "执行下载")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("target", nargs="+", help="文件夹 / 知识库 / 文档链接（可以一次给多个），或 root、my_library")
        s.add_argument("--out", required=(name == "run"), help="输出目录")
        s.add_argument("--max-depth", type=int, default=0, help="最多往下几层文件夹（0 = 不限）")
        s.add_argument("--no-sizes", action="store_true", help="不预先量原始文件的大小")
        if name == "run":
            s.add_argument("--jobs", type=int, default=3, help="同时下载几个原始文件")
            s.add_argument("--no-md", action="store_true", help="不导出 Markdown，只要官方格式")
            s.add_argument("--no-official", action="store_true", help="不导出官方格式，只要 Markdown")
            s.add_argument("--pdf-only", action="store_true", help="官方格式只要 PDF")
            s.add_argument("--no-files", action="store_true", help="不下载上传的原始文件")
            s.add_argument("--overwrite", action="store_true", help="已存在的也重新下载")
            s.add_argument("--allow-existing", action="store_true", help="允许输出目录里已经有别的文件")
    args = ap.parse_args()
    try:
        return {"doctor": cmd_doctor, "config": cmd_config, "authorize": cmd_authorize, "plan": cmd_plan, "run": cmd_run}[args.cmd](args)
    except NeedAuth as e:
        say("✗ %s" % e)
        return 1
    except ApiError as e:
        need = re.search(r"\[([^\]]+)\]", e.msg)
        if e.code == 99991679:  # 接口在方括号里列出它认可的权限，任意一个开通了就行
            say("✗ 权限不够：这个飞书应用还没有开通这一步需要的权限%s。" % ("（下面任意一个即可：%s）" % need.group(1) if need else ""))
            say("  到飞书开放平台这个应用的「权限管理」里开通，再发布版本；需要管理员审批的要等审批通过。")
        elif "token" in e.msg.lower():
            say("✗ 登录已失效：%s" % e)
            say("  运行 authorize --force 重新授权。")
        else:
            say("✗ 飞书接口返回错误：%s" % e)
        return 1
    except RuntimeError as e:
        say("✗ %s" % e)
        return 1
    except KeyboardInterrupt:
        say("\n已中断。已经下完的文件都保留着，重新运行同样的命令会接着做。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
