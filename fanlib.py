#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fanlib — 轻量番剧库服务（Jellyfin API 子集，专为 animeko 的 Jellyfin 数据源设计）

替代 Jellyfin 在「ani-rss → qBittorrent → 媒体库 → animeko」链路里的角色：
  1. 扫描 ani-rss 整理好的媒体目录（番剧/剧场版/已完结番剧）
  2. 解析目录里已有的元数据（tvshow.nfo / season.nfo / 每集 .nfo / bangumi.ini），
     用 ani-rss 的订阅记录（ani.v2.json 的 bgmUrl）+ Bangumi API 补全匹配
  3. 对外提供 animeko 实际调用的那套 Jellyfin REST 接口（约 7 个）+ 文件流（Range）
  4. 自带一个极简网页：看库、处理待匹配、触发重扫

仅用 Python 标准库，兼容 Python 3.9+（NAS 上是 3.11）。
配置见 config.example.json；用法见 README.md。
"""

import argparse
import configparser
import hashlib
import http.server
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

VERSION = "1.0.0"
ROOT_ID = "fanlib-root"

log = logging.getLogger("fanlib")

VIDEO_EXTS = {
    ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv",
    ".flv", ".webm", ".mpg", ".mpeg", ".vob", ".ogv", ".divx", ".rm", ".rmvb",
}
TEXT_SUB_EXTS = {".ass", ".ssa", ".srt", ".vtt"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

CONTENT_TYPES = {
    ".mkv": "video/x-matroska", ".mp4": "video/mp4", ".m4v": "video/mp4",
    ".avi": "video/x-msvideo", ".mov": "video/quicktime", ".ts": "video/mp2t",
    ".m2ts": "video/mp2t", ".wmv": "video/x-ms-wmv", ".flv": "video/x-flv",
    ".webm": "video/webm", ".mpg": "video/mpeg", ".mpeg": "video/mpeg",
    ".vob": "video/mpeg", ".ogv": "video/ogg", ".divx": "video/x-divx",
    ".rm": "application/vnd.rn-realmedia", ".rmvb": "application/vnd.rn-realmedia",
    ".ass": "text/x-ssa", ".ssa": "text/x-ssa", ".srt": "application/x-subrip",
    ".vtt": "text/vtt", ".sub": "text/vnd.dvb.subtitle",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".nfo": "text/xml", ".json": "application/json",
}

# 剧集号解析（ani-rss 的 renameTemplate 产出 SxxExx；其余为兜底）
EP_PATTERNS = [
    re.compile(r"[Ss](\d{1,2})[Ee][Pp]?\.?(\d{1,3}(?:\.5)?)"),
    re.compile(r"[Ee][Pp]?\.?(\d{1,3}(?:\.5)?)\b"),
    re.compile(r"第\s*(\d{1,3}(?:\.5)?)\s*[话話集]"),
    re.compile(r"-\s*(\d{1,3}(?:\.5)?)\s*(?:\[|$| |【)"),
    re.compile(r"\[(\d{1,3}(?:\.5)?)\]"),
]
SEASON_DIR_RE = re.compile(r"[Ss]eason\s*(\d{1,2})")

TAG_RES = [
    re.compile(r"\s*\[tmdbid=\d+\]"),
    re.compile(r"\s*\{tmdb-?\d+\}"),
    re.compile(r"\s*\{tmdbid=\d+\}"),
    re.compile(r"\s*\(\d{4}\)"),
    re.compile(r"\s*\[\d{4}\]"),
]


# ---------------------------------------------------------------- utils

def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha1_id(*parts):
    h = hashlib.sha1()
    for p in parts:
        h.update(p.encode("utf-8"))
    return h.hexdigest()[:32]


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log.warning("load_json %s failed: %s", path, e)
        return default


def save_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def clean_title(name):
    """去掉 [tmdbid=X] / {tmdb-X} / (2024) 等标签，得到干净标题。"""
    s = name
    for rx in TAG_RES:
        s = rx.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_key(s):
    """模糊比较键：casefold + 去掉所有非字母数字汉字。"""
    if not s:
        return ""
    s = s.casefold()
    s = re.sub(r"[\s\-_\.·〜~～!！?？，,。.…:：;；'\"“”‘’()（）\[\]【】{}｛｝<>《》]", "", s)
    return s


def bgm_subject_id_from_url(url):
    if not url:
        return None
    m = re.search(r"/subject/(\d+)", url)
    return m.group(1) if m else None


def ep_num_to_str(x):
    try:
        f = float(x)
        return str(int(f)) if f == int(f) else str(x)
    except (TypeError, ValueError):
        return str(x)


def http_get_json(url, headers=None, timeout=20):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0 (fanlib/%s)" % VERSION)
    req.add_header("Accept", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


# ---------------------------------------------------------------- config

DEFAULT_CONFIG = {
    "listen": "0.0.0.0",
    "port": 15022,
    "mediaRoot": "",              # 媒体库目录；相对路径按 config 文件所在目录解析
    "seriesRoots": ["番剧", "已完结番剧"],
    "movieRoots": ["剧场版"],
    "aniRssConfig": "",           # ani-rss 的 ani.v2.json；留空跳过补匹配
    "libraryFile": "",            # 默认 = config 同目录/library.json
    "apiKey": "",                 # animeko「ApiKey 认证模式」用的密钥
    "users": {},                  # 用户名密码模式: {"fanlib": "密码"}
    "scanIntervalSeconds": 300,
    "bgmApi": "https://api.bgm.tv",
    "bgmToken": "",               # 可选：bangumi OAuth token（公开接口不需要）
    "episodeCacheHours": 24,
    "autoSearchBind": True,       # 标题精确命中且唯一时自动绑定 bangumi 条目
}


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    user_cfg = load_json(path, {})
    if not isinstance(user_cfg, dict):
        raise SystemExit("config %s 必须是 JSON 对象" % path)
    cfg.update(user_cfg)
    cfg["_configPath"] = os.path.abspath(path)
    cfgdir = os.path.dirname(cfg["_configPath"])
    # 相对路径按 config 文件所在目录解析（绝对路径原样用），换机器不用改出一模一样的目录
    for k in ("mediaRoot", "aniRssConfig", "libraryFile"):
        v = cfg.get(k) or ""
        if v and not os.path.isabs(v):
            cfg[k] = os.path.normpath(os.path.join(cfgdir, v))
    if not cfg.get("libraryFile"):
        cfg["libraryFile"] = os.path.join(cfgdir, "library.json")
    return cfg


# ---------------------------------------------------------------- bangumi 客户端（带缓存）

class Bgm:
    def __init__(self, cfg, cache):
        self.cfg = cfg
        self.cache = cache  # lib["bgm"]: subjectId -> {"fetchedAt":..., "subject":..., "episodes":[...]}

    def _headers(self):
        h = {}
        if self.cfg.get("bgmToken"):
            h["Authorization"] = "Bearer " + self.cfg["bgmToken"]
        return h

    def search(self, name, limit=10):
        """旧版搜索接口（v0 没有搜索路由）。返回已按 type==2(动画) 过滤的列表。"""
        url = "%s/search/subject/%s?resp=%s" % (
            self.cfg["bgmApi"], urllib.parse.quote(name),
            urllib.parse.quote('{"type":2}'),
        )
        try:
            data = http_get_json(url, self._headers())
        except Exception as e:
            log.warning("bgm search %r failed: %s", name, e)
            return []
        out = []
        for r in (data.get("list") or []):
            if r.get("type") != 2:
                continue
            out.append({
                "id": str(r.get("id")),
                "name": r.get("name") or "",
                "name_cn": r.get("name_cn") or "",
                "air_date": r.get("air_date") or "",
                "summary": (r.get("summary") or "")[:200],
                "images": r.get("images") or {},
                "score": r.get("score"),
            })
            if len(out) >= limit:
                break
        return out

    def _cache_fresh(self, sid):
        ent = self.cache.get(sid)
        if not ent:
            return False
        ttl = float(self.cfg.get("episodeCacheHours", 24)) * 3600
        return (time.time() - float(ent.get("fetchedAt", 0))) < ttl

    def subject(self, sid, force=False):
        sid = str(sid)
        if not force and self._cache_fresh(sid):
            return self.cache[sid].get("subject")
        try:
            s = http_get_json("%s/v0/subjects/%s" % (self.cfg["bgmApi"], sid), self._headers())
        except Exception as e:
            log.warning("bgm subject %s failed: %s", sid, e)
            return self.cache.get(sid, {}).get("subject")
        ent = self.cache.setdefault(sid, {})
        ent["fetchedAt"] = time.time()
        ent["subject"] = {
            "id": sid,
            "name": s.get("name") or "",
            "name_cn": s.get("name_cn") or "",
            "air_date": s.get("date") or "",
            "type": s.get("platform") or "",
            "summary": (s.get("summary") or "")[:500],
            "images": s.get("images") or {},
            "total_episodes": s.get("total_episodes"),
            "score": s.get("rating"),
        }
        return ent["subject"]

    def episodes(self, sid, force=False):
        """返回 [{id, ep, sort, type, airdate, name, name_cn}]，按 sort/ep 排序。"""
        sid = str(sid)
        if not force and self._cache_fresh(sid) and self.cache.get(sid, {}).get("episodes") is not None:
            return self.cache[sid]["episodes"]
        try:
            data = http_get_json(
                "%s/v0/episodes?subject_id=%s" % (self.cfg["bgmApi"], sid), self._headers())
        except Exception as e:
            log.warning("bgm episodes %s failed: %s", sid, e)
            return self.cache.get(sid, {}).get("episodes") or []
        eps = []
        for e in (data.get("data") or []):
            eps.append({
                "id": str(e.get("id")),
                "ep": e.get("ep"),
                "sort": e.get("sort"),
                "type": e.get("type"),
                "airdate": e.get("airdate") or "",
                "name": e.get("name") or "",
                "name_cn": e.get("name_cn") or "",
            })
        eps.sort(key=lambda x: (x["sort"] if x["sort"] is not None else 0,
                                x["ep"] if x["ep"] is not None else 0))
        self.cache.setdefault(sid, {})["episodes"] = eps
        return eps

    def map_episode_id(self, sid, lib_ep, offset=0):
        """把库内集号映射到 bangumi 集 id。优先 type==0(正片)。找不到返回 None。"""
        eps = self.episodes(sid)
        if not eps:
            return None, None
        tried = []
        for cand in (lib_ep - offset, lib_ep + offset, lib_ep):
            if cand in tried or cand <= 0:
                continue
            tried.append(cand)
            hits = [e for e in eps if ep_num_to_str(e["ep"]) == ep_num_to_str(cand)]
            main = [e for e in hits if e["type"] == 0] or hits
            if main:
                return main[0]["id"], main[0]
        return None, None


# ---------------------------------------------------------------- ani-rss 订阅索引

class AniRssIndex:
    def __init__(self, cfg):
        self.cfg = cfg
        self.records = []
        self.by_key = {}

    def load(self):
        self.records = []
        self.by_key = {}
        path = self.cfg.get("aniRssConfig") or ""
        if not path or not os.path.exists(path):
            log.warning("ani-rss 配置不存在: %s（只用目录内元数据匹配）", path)
            return
        data = load_json(path, [])
        if not isinstance(data, list):
            log.warning("ani.v2.json 不是列表，跳过")
            return
        for rec in data:
            if not isinstance(rec, dict):
                continue
            self.records.append(rec)
            sid = bgm_subject_id_from_url(rec.get("bgmUrl"))
            for field in ("title", "mikanTitle", "themoviedbName", "jpTitle"):
                v = rec.get(field)
                if v:
                    k = norm_key(clean_title(str(v)))
                    if k:
                        self.by_key.setdefault(k, rec)
        log.info("ani-rss 订阅索引: %d 条", len(self.records))

    def find(self, cleaned_name):
        k = norm_key(cleaned_name)
        if not k:
            return None
        if k in self.by_key:
            return self.by_key[k]
        # 退一步：包含关系（标题里可能多/少季数后缀）
        for key, rec in self.by_key.items():
            if key and (key in k or k in key):
                return rec
        return None

    @staticmethod
    def subject_of(rec):
        return bgm_subject_id_from_url(rec.get("bgmUrl")) if rec else None


# ---------------------------------------------------------------- 扫描器

def parse_nfo(path):
    """容错解析 nfo，返回 dict（取常见字段）。"""
    out = {}
    txt = read_text(path)
    if not txt.strip():
        return out
    try:
        root = ET.fromstring(txt)
    except ET.ParseError:
        return out
    def text(tag):
        el = root.find(tag)
        if el is not None and el.text:
            return el.text.strip()
        return None
    for tag in ("title", "originaltitle", "showtitle", "bangumiid", "tmdbid",
                "year", "premiered", "releasedate", "plot", "rating", "runtime"):
        v = text(tag)
        if v is not None:
            out[tag] = v
    return out


def parse_bangumi_ini(path):
    """返回 (subjectId, offset) 或 (None, None)。"""
    txt = read_text(path)
    if not txt.strip():
        return None, None
    try:
        cp = configparser.ConfigParser()
        cp.read_string(txt)
        sid = cp.get("Bangumi", "id", fallback=None)
        off = cp.getint("Bangumi", "offset", fallback=0)
        return (str(sid).strip() if sid else None), off
    except Exception:
        m = re.search(r"id\s*=\s*(\d+)", txt)
        o = re.search(r"offset\s*=\s*(-?\d+)", txt)
        return (m.group(1) if m else None), (int(o.group(1)) if o else 0)


def parse_ep_from_name(fname):
    """返回 (season, episode) 浮点或 None。"""
    for rx in EP_PATTERNS:
        m = rx.search(fname)
        if m:
            if rx is EP_PATTERNS[0]:
                return int(m.group(1)), float(m.group(2))
            return None, float(m.group(1))
    return None, None


class Scanner:
    def __init__(self, cfg):
        self.cfg = cfg

    def _list_videos(self, dirpath):
        vids = []
        try:
            for name in sorted(os.listdir(dirpath)):
                p = os.path.join(dirpath, name)
                if os.path.isfile(p) and os.path.splitext(name)[1].lower() in VIDEO_EXTS:
                    vids.append(name)
        except Exception as e:
            log.warning("listdir %s: %s", dirpath, e)
        return vids

    def _files_in(self, dirpath):
        try:
            return sorted(os.listdir(dirpath))
        except Exception:
            return []

    def scan(self):
        cfg = self.cfg
        root = cfg["mediaRoot"]
        result = {"series": [], "movies": [], "scannedAt": now_iso(), "root": root}
        if not os.path.isdir(root):
            log.error("mediaRoot 不存在: %s", root)
            return result

        # --- 番剧（剧集型） ---
        for sub in cfg.get("seriesRoots", []):
            base = os.path.join(root, sub)
            if not os.path.isdir(base):
                continue
            for series_name in sorted(os.listdir(base)):
                sdir = os.path.join(base, series_name)
                if not os.path.isdir(sdir):
                    continue
                entry = {
                    "root": sub, "name": series_name, "path": sdir,
                    "relpath": os.path.relpath(sdir, root),
                    "nfo": parse_nfo(os.path.join(sdir, "tvshow.nfo")),
                    "seasons": [],
                }
                # 季目录
                season_dirs = []
                loose_videos = []
                for name in sorted(os.listdir(sdir)):
                    p = os.path.join(sdir, name)
                    if os.path.isdir(p):
                        season_dirs.append((name, p))
                    elif os.path.splitext(name)[1].lower() in VIDEO_EXTS:
                        loose_videos.append(name)
                if loose_videos:
                    entry["seasons"].append(self._scan_season(sdir, None, loose_videos, entry))
                for sname, spath in season_dirs:
                    m = SEASON_DIR_RE.search(sname)
                    snum = int(m.group(1)) if m else None
                    vids = self._list_videos(spath)
                    if not vids and not any(
                        os.path.splitext(f)[1].lower() in TEXT_SUB_EXTS
                        for f in self._files_in(spath)
                    ):
                        continue  # 空目录/纯图片目录
                    entry["seasons"].append(
                        self._scan_season(spath, snum, vids, entry, dir_name=sname))
                result["series"].append(entry)

        # --- 剧场版 ---
        for sub in cfg.get("movieRoots", []):
            base = os.path.join(root, sub)
            if not os.path.isdir(base):
                continue
            for mname in sorted(os.listdir(base)):
                mdir = os.path.join(base, mname)
                if not os.path.isdir(mdir):
                    continue
                vids = self._list_videos(mdir)
                if not vids:
                    # 可能内嵌一层
                    for name in sorted(os.listdir(mdir)):
                        p = os.path.join(mdir, name)
                        if os.path.isdir(p):
                            vids += [os.path.join(name, v) for v in self._list_videos(p)]
                if not vids:
                    continue
                result["movies"].append({
                    "root": sub, "name": mname, "path": mdir,
                    "relpath": os.path.relpath(mdir, root),
                    "nfo": parse_nfo(os.path.join(mdir, "tvshow.nfo")) or parse_nfo(
                        os.path.join(mdir, "movie.nfo")),
                    "videos": vids,
                })
        return result

    def _scan_season(self, spath, snum, vids, entry, dir_name=None):
        ini_id, ini_off = parse_bangumi_ini(os.path.join(spath, "bangumi.ini"))
        season = {
            "name": dir_name or ("Season %s" % snum if snum else "Season 1"),
            "path": spath,
            "number": snum,
            "bangumiIni": {"id": ini_id, "offset": ini_off},
            "nfo": parse_nfo(os.path.join(spath, "season.nfo")),
            "episodes": [],
        }
        files = self._files_in(spath)
        # 外部字幕按词干分组
        subs_by_stem = {}
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in TEXT_SUB_EXTS:
                subs_by_stem.setdefault(os.path.splitext(f)[0], []).append(f)
        thumbs = {}
        for f in files:
            stem, ext = os.path.splitext(f)
            if ext.lower() in IMAGE_EXTS and stem.lower().endswith("-thumb"):
                thumbs[stem[:-6]] = f
        for vname in vids:
            stem, ext = os.path.splitext(vname)
            vpath = os.path.join(spath, vname)
            try:
                st = os.stat(vpath)
                size, mtime = st.st_size, st.st_mtime
            except OSError:
                size, mtime = 0, 0
            sn, en = parse_ep_from_name(vname)
            if sn is None and snum is not None:
                sn = snum
            nfo = parse_nfo(os.path.join(spath, stem + ".nfo")) if (stem + ".nfo") in files else {}
            subs = []
            for i, sf in enumerate(subs_by_stem.get(stem, [])):
                sext = os.path.splitext(sf)[1].lower().lstrip(".")
                subs.append({
                    "file": sf, "path": os.path.join(spath, sf),
                    "codec": "subrip" if sext == "srt" else sext,
                    "index": i,
                })
            season["episodes"].append({
                "file": vname, "path": vpath, "stem": stem, "ext": ext.lower(),
                "size": size, "mtime": mtime,
                "seasonFromName": sn, "episode": en,
                "nfo": nfo, "subs": subs,
                "thumb": os.path.join(spath, thumbs[stem]) if stem in thumbs else None,
            })
        return season


# ---------------------------------------------------------------- 建库（匹配 + 条目）

class Builder:
    def __init__(self, cfg, store, bgm):
        self.cfg = cfg
        self.store = store
        self.bgm = bgm

    def build(self, raw):
        lib = self.store.lib  # 持久层（bindings/offsets/bgm 缓存/manual）
        items = {}
        pending = []
        idx = AniRssIndex(self.cfg)
        idx.load()

        bindings = lib.setdefault("bindings", {})     # relpath -> subjectId
        offsets = lib.setdefault("offsets", {})       # subjectId -> int

        def resolve_subject(entry, kind):
            """返回 (subjectId, source, offset)。source: binding/ini/anirss/search/pending"""
            rp = entry["relpath"]
            if rp in bindings:
                return bindings[rp], "binding", int(offsets.get(bindings[rp], 0))
            # 1) bangumi.ini（季目录里 ani-rss 写的）
            ini_ids = []
            for s in entry.get("seasons", []):
                bi = s.get("bangumiIni") or {}
                if bi.get("id"):
                    ini_ids.append(str(bi["id"]))
            if ini_ids:
                sid = ini_ids[0]
                bindings[rp] = sid
                return sid, "ini", int(offsets.get(sid, 0))
            # 2) ani-rss 订阅记录
            rec = idx.find(clean_title(entry["name"]))
            sid = AniRssIndex.subject_of(rec)
            if sid:
                bindings[rp] = sid
                return sid, "anirss", int(offsets.get(sid, 0))
            # 3) bangumi 搜索自动绑定
            if self.cfg.get("autoSearchBind", True):
                q = clean_title(entry["name"])
                results = self.bgm.search(q, limit=5)
                nk = norm_key(q)
                exact = [r for r in results
                         if norm_key(r["name_cn"]) == nk or norm_key(r["name"]) == nk]
                if len(exact) == 1:
                    sid = exact[0]["id"]
                    bindings[rp] = sid
                    return sid, "search", int(offsets.get(sid, 0))
            return None, "pending", 0

        # --- 剧集型 ---
        for entry in raw["series"]:
            sid, src, offset = resolve_subject(entry, "series")
            subj_meta = self.bgm.subject(sid) if sid else None
            series_id = sha1_id("series", entry["relpath"])
            clean = clean_title(entry["name"])
            nfo = entry.get("nfo") or {}
            year = None
            for k in ("year",):
                try:
                    year = int(nfo.get(k))
                except (TypeError, ValueError):
                    year = None
            if year is None and nfo.get("premiered"):
                try:
                    year = int(nfo["premiered"][:4])
                except ValueError:
                    year = None

            items[series_id] = {
                "id": series_id, "type": "Series", "name": entry["name"],
                "clean_name": clean,
                "original_title": nfo.get("originaltitle"),
                "series_name": clean, "season_name": None,
                "parent_id": ROOT_ID, "series_id": None, "season_id": None,
                "index_number": None, "parent_index_number": None,
                "path": entry["path"], "is_folder": True,
                "subject_id": sid, "episode_id": None,
                "match_source": src,
                "confidence": "subject" if sid else "pending",
                "year": year,
                "overview": (nfo.get("plot") or (subj_meta or {}).get("summary") or "")[:800],
                "root": entry["root"],
            }
            if not sid:
                pending.append({"relpath": entry["relpath"], "name": entry["name"],
                                "kind": "series", "root": entry["root"]})

            for season in entry.get("seasons", []):
                snum = season.get("number") or 1
                season_id = sha1_id("season", entry["relpath"], season["name"])
                items[season_id] = {
                    "id": season_id, "type": "Season", "name": entry["name"],
                    "clean_name": clean,
                    "original_title": None,
                    "series_name": clean, "season_name": "Season %d" % snum,
                    "parent_id": series_id, "series_id": series_id, "season_id": season_id,
                    "index_number": snum, "parent_index_number": None,
                    "path": season["path"], "is_folder": True,
                    "subject_id": sid, "episode_id": None,
                    "match_source": src,
                    "confidence": "subject" if sid else "pending",
                    "year": year, "overview": None, "root": entry["root"],
                }
                # 该季的 bangumi.ini 可能给出比 series 级更准的 subject/offset
                eff_sid = sid
                eff_offset = offset
                bi = season.get("bangumiIni") or {}
                if bi.get("id"):
                    eff_sid = str(bi["id"])
                    eff_offset = int(offsets.get(eff_sid, bi.get("offset") or 0))
                for ep in season.get("episodes", []):
                    ep_id = sha1_id("episode", ep["path"])
                    ep_no = ep.get("episode")
                    # bangumi 集 id：nfo 优先，其次 API 映射
                    bgm_ep_id = (ep.get("nfo") or {}).get("bangumiid")
                    ep_match = "none"
                    if bgm_ep_id:
                        ep_match = "episode"
                    elif eff_sid and ep_no is not None:
                        mapped, _ = self.bgm.map_episode_id(eff_sid, ep_no, eff_offset)
                        if mapped:
                            bgm_ep_id = mapped
                            ep_match = "episode"
                    provider = {}
                    if eff_sid:
                        provider["BangumiSubject"] = eff_sid
                    if bgm_ep_id:
                        provider["Bangumi"] = bgm_ep_id
                    conf = ("episode" if (eff_sid and bgm_ep_id)
                            else ("subject" if eff_sid else "pending"))
                    disp = (ep.get("nfo") or {}).get("title") or ep["stem"]
                    items[ep_id] = {
                        "id": ep_id, "type": "Episode", "name": disp,
                        "clean_name": clean,
                        "original_title": (ep.get("nfo") or {}).get("originaltitle"),
                        "series_name": clean, "season_name": "Season %d" % snum,
                        "parent_id": season_id, "series_id": series_id, "season_id": season_id,
                        "index_number": (int(float(ep_no)) if ep_no is not None else None),
                        "index_number_exact": ep_no,
                        "parent_index_number": snum,
                        "path": ep["path"], "is_folder": False,
                        "container": ep["ext"].lstrip("."),
                        "size": ep.get("size"), "mtime": ep.get("mtime"),
                        "subject_id": eff_sid, "episode_id": bgm_ep_id,
                        "match_source": src, "ep_match": ep_match,
                        "confidence": conf,
                        "year": year, "overview": (ep.get("nfo") or {}).get("plot"),
                        "subs": ep.get("subs") or [],
                        "thumb": ep.get("thumb"),
                        "root": entry["root"],
                        "season_dir_name": season["name"],
                    }
                    if conf == "pending":
                        pending.append({
                            "relpath": os.path.relpath(ep["path"], raw["root"]),
                            "name": ep["stem"], "kind": "episode",
                            "root": entry["root"],
                        })

        # --- 剧场版 ---
        for entry in raw["movies"]:
            sid, src, offset = resolve_subject(entry, "movie")
            subj_meta = self.bgm.subject(sid) if sid else None
            clean = clean_title(entry["name"])
            nfo = entry.get("nfo") or {}
            for rel in entry["videos"]:
                vpath = os.path.join(entry["path"], rel)
                vname = os.path.basename(rel)
                stem, ext = os.path.splitext(vname)
                try:
                    st = os.stat(vpath)
                    size, mtime = st.st_size, st.st_mtime
                except OSError:
                    size, mtime = 0, 0
                mid = sha1_id("movie", entry["relpath"], rel)
                provider = {}
                if sid:
                    provider["Bangumi"] = sid
                subs = []
                sdir = os.path.dirname(vpath)
                for f in self._safe_list(sdir):
                    if os.path.splitext(f)[1].lower() in TEXT_SUB_EXTS and \
                       os.path.splitext(f)[0] == stem:
                        sext = os.path.splitext(f)[1].lower().lstrip(".")
                        subs.append({"file": f, "path": os.path.join(sdir, f),
                                     "codec": "subrip" if sext == "srt" else sext,
                                     "index": len(subs)})
                items[mid] = {
                    "id": mid, "type": "Movie", "name": clean,
                    "clean_name": clean,
                    "original_title": nfo.get("originaltitle"),
                    "series_name": clean, "season_name": None,
                    "parent_id": ROOT_ID, "series_id": None, "season_id": None,
                    "index_number": None, "parent_index_number": None,
                    "path": vpath, "is_folder": False,
                    "container": ext.lstrip("."),
                    "size": size, "mtime": mtime,
                    "subject_id": sid, "episode_id": None,
                    "match_source": src,
                    "confidence": "subject" if sid else "pending",
                    "year": None,
                    "overview": (nfo.get("plot") or (subj_meta or {}).get("summary") or "")[:800],
                    "subs": subs, "thumb": None, "root": entry["root"],
                }
                if not sid:
                    pending.append({"relpath": os.path.relpath(vpath, raw["root"]),
                                    "name": stem, "kind": "movie", "root": entry["root"]})

        lib["items"] = items
        lib["pending"] = pending
        lib["lastScan"] = now_iso()
        lib["counts"] = {
            "series": sum(1 for i in items.values() if i["type"] == "Series"),
            "seasons": sum(1 for i in items.values() if i["type"] == "Season"),
            "episodes": sum(1 for i in items.values() if i["type"] == "Episode"),
            "movies": sum(1 for i in items.values() if i["type"] == "Movie"),
            "pending": len(pending),
        }
        return lib

    @staticmethod
    def _safe_list(d):
        try:
            return sorted(os.listdir(d))
        except Exception:
            return []


# ---------------------------------------------------------------- 持久层

class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.path = cfg["libraryFile"]
        self.lock = threading.Lock()
        self.lib = load_json(self.path, {})
        if not isinstance(self.lib, dict):
            self.lib = {}
        self.lib.setdefault("version", 1)
        self.lib.setdefault("bindings", {})
        self.lib.setdefault("offsets", {})
        self.lib.setdefault("bgm", {})
        self.lib.setdefault("items", {})
        self.lib.setdefault("pending", [])

    def save(self):
        with self.lock:
            save_json_atomic(self.path, self.lib)

    # bgm 缓存挂在 lib["bgm"] 上，Bgm 客户端直接用它
    @property
    def bgm_cache(self):
        return self.lib.setdefault("bgm", {})


# ---------------------------------------------------------------- Jellyfin 序列化

def content_type_for(path):
    return CONTENT_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")


def sub_label(sub):
    name = os.path.basename(sub["file"]).lower()
    if any(k in name for k in ("简", "gb", "chs", "sc")):
        return "简体中文"
    if any(k in name for k in ("繁", "big5", "cht", "tc")):
        return "繁体中文"
    if any(k in name for k in ("日", "jp", "jpn")):
        return "日语"
    return sub.get("codec", "").upper()


def item_to_jellyfin(it, include_streams=False):
    d = {
        "Name": it["name"],
        "Id": it["id"],
        "Type": it["type"],
        "IsFolder": bool(it.get("is_folder")),
        "ServerId": "fanlib",
        "LocationType": "FileSystem",
        "Path": it.get("path"),
        "Container": it.get("container"),
        "Size": it.get("size"),
        "DateCreated": datetime.fromtimestamp(it["mtime"], timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ") if it.get("mtime") else None,
        "ProviderIds": {},
        "MatchSource": it.get("match_source"),
        "Confidence": it.get("confidence"),
        "SubjectId": it.get("subject_id"),
        "FanlibCleanName": it.get("clean_name"),
    }
    if it.get("original_title"):
        d["OriginalTitle"] = it["original_title"]
    if it.get("series_name"):
        d["SeriesName"] = it["series_name"]
    if it.get("season_name"):
        d["SeasonName"] = it["season_name"]
    if it.get("index_number") is not None:
        d["IndexNumber"] = it["index_number"]
    if it.get("parent_index_number") is not None:
        d["ParentIndexNumber"] = it["parent_index_number"]
    if it.get("year"):
        d["ProductionYear"] = it["year"]
    if it.get("overview"):
        d["Overview"] = it["overview"]
    if it.get("series_id"):
        d["SeriesId"] = it["series_id"]
    if it.get("season_id"):
        d["SeasonId"] = it["season_id"]
    if it.get("parent_id"):
        d["ParentId"] = it["parent_id"]
    pid = d["ProviderIds"]
    if it.get("subject_id"):
        if it["type"] == "Episode":
            pid["BangumiSubject"] = it["subject_id"]
        else:
            pid["Bangumi"] = it["subject_id"]
    if it.get("episode_id"):
        pid["Bangumi"] = it["episode_id"]
    if include_streams:
        streams = []
        for s in it.get("subs") or []:
            streams.append({
                "Type": "Subtitle",
                "Codec": s.get("codec"),
                "Index": s.get("index", 0),
                "IsExternal": True,
                "IsTextSubtitleStream": True,
                "SupportsExternalStream": True,
                "Title": sub_label(s),
                "Language": ("chi" if "中文" in sub_label(s) else
                             "jpn" if sub_label(s) == "日语" else None),
                "Path": s.get("path"),
            })
        d["MediaStreams"] = streams
    else:
        d["MediaStreams"] = []
    return d


def search_match(it, term):
    t = term.casefold()
    fields = [it.get("name"), it.get("clean_name"), it.get("original_title"),
              it.get("series_name"), it.get("season_name")]
    return any(f and t in f.casefold() for f in fields if f)


TYPE_ORDER = {"Series": 0, "Season": 1, "Movie": 2, "Episode": 3}


def sort_items(items):
    return sorted(
        items,
        key=lambda it: (TYPE_ORDER.get(it["type"], 9),
                        (it.get("series_name") or it.get("clean_name") or it["name"]),
                        it.get("parent_index_number") or 0,
                        it.get("index_number") if it.get("index_number") is not None else 0),
    )


# ---------------------------------------------------------------- HTTP 服务

WEB_UI = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>fanlib · 番剧库</title>
<style>
:root{color-scheme:dark}
body{font-family:system-ui,"Microsoft YaHei",sans-serif;background:#14161a;color:#dcdfe4;margin:0}
header{padding:14px 20px;background:#1c1f26;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header b{color:#7ecbff} .stat{font-size:13px;color:#9aa2ad}
button{background:#2b6cb0;color:#fff;border:0;border-radius:6px;padding:6px 14px;cursor:pointer}
button:hover{background:#3182ce} input{background:#23262e;color:#dcdfe4;border:1px solid #3a3f4a;border-radius:6px;padding:6px 10px}
main{padding:16px 20px;max-width:1000px;margin:0 auto}
.card{background:#1c1f26;border-radius:8px;padding:12px 16px;margin-bottom:10px}
.series{font-weight:600;color:#9fd0ff} .ep{margin-left:22px;font-size:14px;color:#c3c9d1}
.badge{display:inline-block;font-size:11px;border-radius:4px;padding:1px 6px;margin-left:6px}
.b-episode{background:#1d4ed855;color:#93c5fd}.b-subject{background:#854d0e55;color:#fcd34d}
.b-pending{background:#7f1d1d55;color:#fca5a5}
.tabs{display:flex;gap:8px;margin-bottom:14px}
.tabs button.on{background:#2b6cb0}.tabs button{background:#23262e}
.small{font-size:12px;color:#8b93a0}
a{color:#7ecbff}
</style></head><body>
<header><b>fanlib</b> <span class="stat" id="stats">…</span>
<button onclick="rescan()">重新扫描</button>
<span class="small">animeko 数据源地址: http://本机IP:__PORT__ （Jellyfin 类型）</span></header>
<main>
<div class="tabs">
<button id="t-lib" class="on" onclick="tab('lib')">库</button>
<button id="t-pend" onclick="tab('pend')">待匹配 <span id="pcount"></span></button>
<button id="t-cfg" onclick="tab('cfg')">配置</button>
</div>
<div id="view-lib"></div>
<div id="view-pend" style="display:none"></div>
<div id="view-cfg" style="display:none"></div>
</main>
<script>
async function j(u,o){const r=await fetch(u,o);if(r.status===401){location.href='/';throw new Error('login')}return r.json()}
function badge(c){const m={episode:['b-episode','集级匹配'],subject:['b-subject','条目匹配'],pending:['b-pending','待匹配'],none:['b-pending','未匹配']};
const x=m[c]||m.none;return `<span class="badge ${x[0]}">${x[1]}</span>`}
async function loadLib(){const d=await j('/api/library');let h='';
for(const s of d.series){h+=`<div class="card"><span class="series">${s.name}</span> ${badge(s.confidence)} ${s.subject_id?`<a href="https://bgm.tv/subject/${s.subject_id}" target="_blank" class="small">bgm:${s.subject_id}</a>`:''}<div class="small">${s.count} 集 · 来源:${s.source}</div>`;
for(const e of s.episodes){h+=`<div class="ep">EP${e.index??'?'} ${e.name} ${badge(e.confidence)}${e.episode_id?` <span class="small">bgmE:${e.episode_id}</span>`:''}${e.subs?` <span class="small">外挂字幕×${e.subs}</span>`:''}</div>`}
h+='</div>'}
document.getElementById('view-lib').innerHTML=h||'<div class="card">库是空的</div>'}
async function loadPend(){const d=await j('/api/state');const p=d.pending||[];
document.getElementById('pcount').textContent=p.length?`(${p.length})`:'';
let h='<div class="card small">在下面搜索 Bangumi 条目并绑定；绑定后点「重新扫描」。</div>';
for(const x of p){h+=`<div class="card"><b>${x.name}</b> <span class="small">${x.relpath}</span><br>
<input placeholder="搜索番剧名…" oninput="srch(this,'res-${x.relpath.replace(/\\W/g,'_')}')" style="width:220px">
<span id="res-${x.relpath.replace(/\\W/g,'_')}"></span></div>`}
document.getElementById('view-pend').innerHTML=h}
async function srch(inp,id){if(inp.value.length<2)return;const d=await j('/api/bgm-search?q='+encodeURIComponent(inp.value));
document.getElementById(id).innerHTML=(d.results||[]).map(r=>`<button style="margin:2px" onclick="bind('${id}','${r.id}','${(r.name_cn||r.name).replace(/'/g,"\\\\'")}')">${r.name_cn||r.name} (${r.air_date||'?'})</button>`).join(' ')}
async function bind(id,sid,name){const x=[...document.querySelectorAll('#view-pend .card')].find(c=>c.querySelector('#'+CSS.escape(id)));
const rel=x.querySelector('b').nextElementSibling.textContent;
await j('/api/bind',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({relpath:rel,subjectId:sid})});
loadAll()}
async function loadCfg(){const d=await j('/api/config');let h='<div class="card"><pre class="small" style="white-space:pre-wrap">'+JSON.stringify(d,null,1)+'</pre></div>';
h+='<div class="card small">animeko → 数据源管理 → 添加「Jellyfin」：<br>服务器地址 http://&lt;NAS IP&gt;:__PORT__ ｜ 认证方式 ApiKey：User ID 任填 fanlib，API Key 见上面 apiKey ｜ 或用户名密码模式用 users 里的账号。</div>';
document.getElementById('view-cfg').innerHTML=h}
async function loadAll(){const s=await j('/api/state');
document.getElementById('stats').textContent=`v${s.version} · 上次扫描 ${s.lastScan||'-'} · 番剧${s.counts.series} 集${s.counts.episodes} 电影${s.counts.movies} 待匹配${s.counts.pending} `;
await loadLib();await loadPend()}
function tab(t){for(const k of['lib','pend','cfg']){document.getElementById('view-'+k).style.display=k===t?'':'none';document.getElementById('t-'+k).className=k===t?'on':''}
if(t==='cfg')loadCfg()}
async function rescan(){await j('/api/rescan',{method:'POST'});setTimeout(loadAll,1500)}
loadAll();
</script></body></html>
"""

LOGIN_HTML = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>fanlib · 登录</title>
<style>
:root{color-scheme:dark}
body{font-family:system-ui,"Microsoft YaHei",sans-serif;background:#14161a;color:#dcdfe4;margin:0;display:flex;align-items:center;justify-content:center;min-height:100vh}
.card{background:#1c1f26;border-radius:10px;padding:28px 32px;width:300px}
b{color:#7ecbff} input{background:#23262e;color:#dcdfe4;border:1px solid #3a3f4a;border-radius:6px;padding:8px 10px;width:100%;box-sizing:border-box;margin:6px 0 12px}
button{background:#2b6cb0;color:#fff;border:0;border-radius:6px;padding:8px 14px;cursor:pointer;width:100%}
button:hover{background:#3182ce} .small{font-size:12px;color:#8b93a0} #err{color:#fca5a5;font-size:13px;min-height:18px}
</style></head><body>
<div class="card">
<b>fanlib</b> <span class="small">番剧库管理</span>
<div style="height:14px"></div>
<input id="u" placeholder="用户名" autocomplete="username">
<input id="p" type="password" placeholder="密码" autocomplete="current-password">
<div id="err"></div>
<button onclick="go()">登录</button>
<div class="small" style="margin-top:10px">账号 = config.json 里 users 的账号；animeko 等 API 客户端仍走 ApiKey，不受影响。</div>
</div>
<script>
async function go(){
 const r=await fetch('/Users/AuthenticateByName',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({Username:document.getElementById('u').value,Pw:document.getElementById('p').value})});
 if(r.ok){location.href='/'}else{document.getElementById('err').textContent='账号或密码不对'}
}
document.getElementById('p').addEventListener('keydown',e=>{if(e.key==='Enter')go()});
</script></body></html>
"""


class FanlibHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "fanlib/" + VERSION

    # ---- 基础工具 ----
    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, code, body=b"", headers=None, head_only=False):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

    def _json(self, code, obj, head_only=False):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   {"Content-Type": "application/json; charset=utf-8"}, head_only)

    def _404(self, head_only=False):
        self._json(404, {"error": "not found"}, head_only)

    def _401(self, head_only=False):
        self._json(401, {"error": "Unauthorized"}, head_only)

    # ---- 认证 ----
    def _authorized(self, query):
        cfg = self.server.cfg
        cookie = self.headers.get("Cookie") or ""
        mc = re.search(r"fanlib_session=([A-Za-z0-9]+)", cookie)
        if mc and mc.group(1) in self.server.tokens:
            return True
        key = cfg.get("apiKey") or ""
        qk = (query.get("ApiKey") or query.get("api_key") or [""])[0]
        if key and qk == key:
            return True
        auth = self.headers.get("Authorization") or ""
        m = re.search(r'Token="([^"]+)"', auth)
        if m:
            t = m.group(1)
            if key and t == key:
                return True
            if t in self.server.tokens:
                return True
        xk = self.headers.get("X-Emby-Token")
        if key and xk == key:
            return True
        return False

    # ---- GET 路由 ----
    def do_GET(self):
        try:
            self._route(head_only=False)
        except Exception as e:
            log.exception("GET error: %s", e)
            try:
                self._500()
            except Exception:
                pass

    def do_HEAD(self):
        try:
            self._route(head_only=True)
        except Exception:
            pass

    def _route(self, head_only):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        seg = [urllib.parse.unquote(s) for s in path.split("/") if s]

        # --- 无需认证 ---
        if path == "/login":
            self._send(200, LOGIN_HTML.encode("utf-8"),
                       {"Content-Type": "text/html; charset=utf-8"}, head_only)
            return
        if path == "/System/Info":
            self._json(200, {"ServerName": "fanlib", "Version": VERSION,
                             "ProductName": "fanlib", "OperatingSystem": "python"}, head_only)
            return
        # --- 网页与管理 API：登录 cookie 或 ApiKey/Token 才放行 ---
        if path == "/":
            if self._authorized(query):
                html = WEB_UI.replace("__PORT__", str(self.server.cfg.get("port")))
            else:
                html = LOGIN_HTML
            self._send(200, html.encode("utf-8"),
                       {"Content-Type": "text/html; charset=utf-8"}, head_only)
            return
        if path.startswith("/api/"):
            if not self._authorized(query):
                self._401(head_only)
                return
            self._api(path, query, head_only)
            return

        # --- 认证 ---
        if not self._authorized(query):
            self._401(head_only)
            return

        srv = self.server
        lib_items = srv.store.lib.get("items", {})

        # GET /Items
        if seg == ["Items"] and len(seg) == 1:
            self._items_query(query, head_only)
            return
        # GET /Items/{id} 或 /Items/{id}/Download 或 /Items/{id}/Images/{type}
        if len(seg) >= 2 and seg[0] == "Items":
            item_id = seg[1]
            it = lib_items.get(item_id)
            if len(seg) == 2:
                if not it:
                    self._404(head_only)
                else:
                    self._json(200, item_to_jellyfin(it, True), head_only)
                return
            if len(seg) == 3 and seg[2] == "Download":
                if not it:
                    self._404(head_only)
                else:
                    self._stream(it.get("path"), head_only)
                return
            if len(seg) == 4 and seg[2] == "Images":
                self._image(it, seg[3], head_only)
                return
            self._404(head_only)
            return
        # GET /Shows/{id}/Seasons | /Shows/{id}/Episodes
        if len(seg) >= 3 and seg[0] == "Shows":
            series_id = seg[1]
            if seg[2] == "Seasons":
                out = sort_items([it for it in lib_items.values()
                                  if it["type"] == "Season" and it.get("series_id") == series_id])
                self._json(200, {"Items": [item_to_jellyfin(it) for it in out],
                                 "TotalRecordCount": len(out),
                                 "StartIndex": 0}, head_only)
                return
            if seg[2] == "Episodes":
                season = (query.get("Season") or [None])[0]
                out = sort_items([it for it in lib_items.values()
                                  if it["type"] == "Episode" and it.get("series_id") == series_id
                                  and (season is None
                                       or str(it.get("parent_index_number")) == str(season))])
                self._json(200, {"Items": [item_to_jellyfin(it) for it in out],
                                 "TotalRecordCount": len(out),
                                 "StartIndex": 0}, head_only)
                return
            self._404(head_only)
            return
        # GET /Videos/{id}/stream
        if len(seg) >= 3 and seg[0] == "Videos":
            vid = seg[1]
            it = lib_items.get(vid)
            if not it:
                self._404(head_only)
                return
            if seg[2] == "stream":
                self._stream(it.get("path"), head_only)
                return
            # /Videos/{id}/{id}/Subtitles/{index}/0/Stream.{codec}
            if len(seg) >= 5 and seg[2] == vid and seg[3] == "Subtitles":
                try:
                    idx = int(seg[4])
                except ValueError:
                    self._404(head_only)
                    return
                subs = it.get("subs") or []
                match = None
                for s in subs:
                    if s.get("index") == idx:
                        match = s
                        break
                if match is None and idx < len(subs):
                    match = subs[idx]
                if not match:
                    self._404(head_only)
                else:
                    self._stream(match.get("path"), head_only)
                return
            self._404(head_only)
            return
        self._404(head_only)

    # ---- /Items 查询 ----
    def _items_query(self, query, head_only):
        lib_items = list(self.server.store.lib.get("items", {}).values())
        get = lambda k: (query.get(k) or [None])[0]

        ids = get("ids")
        if ids:
            idset = set(ids.split(","))
            lib_items = [it for it in lib_items if it["id"] in idset]
        parent = get("parentId")
        if parent:
            lib_items = [it for it in lib_items
                         if it.get("parent_id") == parent or it.get("series_id") == parent
                         or it.get("season_id") == parent]
        term = get("searchTerm")
        if term:
            lib_items = [it for it in lib_items if search_match(it, term)]
        types = get("includeItemTypes")
        if types:
            tset = set(types.split(","))
            lib_items = [it for it in lib_items if it["type"] in tset]
        fields = (get("fields") or "")
        include_streams = "MediaStreams" in fields

        ordered = sort_items(lib_items)
        total = len(ordered)
        try:
            start = int(get("startIndex") or 0)
        except ValueError:
            start = 0
        try:
            limit = int(get("limit") or 0)
        except ValueError:
            limit = 0
        page = ordered[start:(start + limit) if limit > 0 else None]
        body = {
            "Items": [item_to_jellyfin(it, include_streams) for it in page],
            "TotalRecordCount": total if (get("enableTotalRecordCount") or "").lower() != "false" else total,
            "StartIndex": start,
        }
        self._json(200, body, head_only)

    # ---- 文件流（Range） ----
    def _stream(self, fpath, head_only):
        if not fpath or not os.path.isfile(fpath):
            self._404(head_only)
            return
        size = os.path.getsize(fpath)
        ctype = content_type_for(fpath)
        rng = self.headers.get("Range")
        start, end, status = 0, size - 1, 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
            if m and (m.group(1) or m.group(2)):
                try:
                    if m.group(1):
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else size - 1
                    else:
                        start = max(0, size - int(m.group(2)))
                        end = size - 1
                    end = min(end, size - 1)
                    if start > end or start >= size:
                        self._send(416, b"", {"Content-Range": "bytes */%d" % size,
                                              "Accept-Ranges": "bytes"}, head_only)
                        return
                    status = 206
                except ValueError:
                    pass
        headers = {
            "Content-Type": ctype,
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
        }
        if status == 206:
            headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
        try:
            mt = os.path.getmtime(fpath)
            headers["Last-Modified"] = datetime.fromtimestamp(
                mt, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        except OSError:
            pass
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if head_only:
            return
        try:
            with open(fpath, "rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _image(self, it, kind, head_only):
        cand = []
        if it.get("type") in ("Episode", "Movie"):
            if it.get("thumb"):
                cand.append(it["thumb"])
        p = it.get("path") or ""
        d = os.path.dirname(p) if it.get("is_folder") else os.path.dirname(os.path.dirname(p))
        if it.get("type") == "Series" or it.get("is_folder"):
            cand += [os.path.join(d, "poster.jpg"), os.path.join(d, "season01-poster.jpg")]
        cand += [os.path.join(d, "fanart.jpg")]
        for c in cand:
            if c and os.path.isfile(c):
                self._stream(c, head_only)
                return
        self._404(head_only)

    # ---- POST ----
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            if path == "/Users/AuthenticateByName":
                self._auth_by_name(body)
                return
            if path.startswith("/api/"):
                if not self._authorized(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)):
                    self._401()
                    return
                self._api_post(path, body)
                return
            self._404()
        except Exception as e:
            log.exception("POST error: %s", e)
            try:
                self._500()
            except Exception:
                pass

    def _auth_by_name(self, body):
        try:
            req = json.loads(body.decode("utf-8"))
        except Exception:
            req = {}
        username = req.get("Username") or ""
        password = req.get("Pw") or ""
        users = self.server.cfg.get("users") or {}
        if username in users and users[username] == password:
            token = uuid.uuid4().hex
            user_id = "fanlib-" + sha1_id(username)[:12]
            self.server.tokens[token] = {"userId": user_id, "username": username,
                                         "at": time.time()}
            body = json.dumps({"AccessToken": token,
                               "User": {"Id": user_id, "Name": username}},
                              ensure_ascii=False).encode("utf-8")
            self._send(200, body,
                       {"Content-Type": "application/json; charset=utf-8",
                        "Set-Cookie": "fanlib_session=%s; Path=/; SameSite=Lax; HttpOnly" % token})
        else:
            self._401()

    def _500(self):
        self._json(500, {"error": "internal"})

    # ---- fanlib 管理 API / 网页数据 ----
    def _api(self, path, query, head_only):
        srv = self.server
        lib = srv.store.lib
        if path == "/api/state":
            self._json(200, {
                "version": VERSION,
                "lastScan": lib.get("lastScan"),
                "counts": lib.get("counts", {}),
                "pending": lib.get("pending", []),
                "bindings": lib.get("bindings", {}),
            }, head_only)
            return
        if path == "/api/config":
            cfg = dict(srv.cfg)
            cfg.pop("_configPath", None)
            if cfg.get("bgmToken"):
                cfg["bgmToken"] = cfg["bgmToken"][:8] + "…"
            self._json(200, cfg, head_only)
            return
        if path == "/api/library":
            items = lib.get("items", {})
            series_list = []
            for it in items.values():
                if it["type"] != "Series":
                    continue
                eps = [e for e in items.values()
                       if e["type"] == "Episode" and e.get("series_id") == it["id"]]
                movies = [e for e in items.values()
                          if e["type"] == "Movie" and e.get("parent_id") == ROOT_ID
                          and os.path.dirname(e.get("path") or "") == it.get("path")]
                eps = sort_items(eps + movies)
                series_list.append({
                    "id": it["id"], "name": it["name"],
                    "subject_id": it.get("subject_id"),
                    "confidence": it.get("confidence"),
                    "source": it.get("match_source"),
                    "count": len(eps),
                    "episodes": [{
                        "id": e["id"], "name": e["name"],
                        "index": e.get("index_number"),
                        "confidence": e.get("confidence"),
                        "episode_id": e.get("episode_id"),
                        "subs": len(e.get("subs") or []),
                    } for e in eps],
                })
            series_list.sort(key=lambda s: s["name"])
            self._json(200, {"series": series_list}, head_only)
            return
        if path == "/api/bgm-search":
            q = (query.get("q") or [""])[0]
            if not q:
                self._json(200, {"results": []}, head_only)
                return
            results = srv.bgm.search(q, limit=10)
            self._json(200, {"results": results}, head_only)
            return
        self._404(head_only)

    def _api_post(self, path, body):
        srv = self.server
        try:
            data = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            data = {}
        if path == "/api/rescan":
            srv.do_scan_async("manual")
            self._json(200, {"ok": True})
            return
        if path == "/api/bind":
            rp = data.get("relpath") or ""
            sid = str(data.get("subjectId") or "")
            if rp and sid:
                with srv.store.lock:
                    srv.store.lib.setdefault("bindings", {})[rp] = sid
                    off = data.get("offset")
                    if off is not None:
                        srv.store.lib.setdefault("offsets", {})[sid] = int(off)
                srv.store.save()
                srv.do_scan_async("rebind")
                self._json(200, {"ok": True})
            else:
                self._json(400, {"error": "relpath/subjectId required"})
            return
        self._404()


# ---------------------------------------------------------------- 主程序

class FanlibServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, cfg, store, bgm, do_scan_async):
        super().__init__(addr, handler)
        self.cfg = cfg
        self.store = store
        self.bgm = bgm
        self.tokens = {}
        self._do_scan_async = do_scan_async

    @property
    def do_scan_async(self):
        return self._do_scan_async

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if not isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            log.warning("server error from %s: %s", client_address, exc)


def main(argv=None):
    ap = argparse.ArgumentParser(description="fanlib — 轻量番剧库服务")
    ap.add_argument("--config", default="config.json", help="配置文件路径")
    ap.add_argument("--scan-once", action="store_true", help="只扫描一次并打印摘要后退出")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )

    cfg = load_config(args.config)
    store = Store(cfg)
    bgm = Bgm(cfg, store.bgm_cache)
    scanner = Scanner(cfg)
    builder = Builder(cfg, store, bgm)
    scan_lock = threading.Lock()

    def do_scan(reason):
        with scan_lock:
            t0 = time.time()
            raw = scanner.scan()
            lib = builder.build(raw)
            store.save()
            c = lib.get("counts", {})
            log.info("scan(%s): 番剧%s 季%s 集%s 电影%s 待匹配%s (%.1fs)",
                     reason, c.get("series"), c.get("seasons"), c.get("episodes"),
                     c.get("movies"), c.get("pending"), time.time() - t0)

    if args.scan_once:
        do_scan("once")
        lib = store.lib
        print(json.dumps({"lastScan": lib.get("lastScan"), "counts": lib.get("counts"),
                          "pending": lib.get("pending", [])[:20],
                          "bindings": lib.get("bindings")},
                         ensure_ascii=False, indent=1))
        return

    def scan_loop():
        interval = max(30, int(cfg.get("scanIntervalSeconds", 300)))
        while True:
            time.sleep(interval)
            try:
                do_scan("tick")
            except Exception as e:
                log.warning("periodic scan failed: %s", e)

    def do_scan_async(reason):
        threading.Thread(target=do_scan, args=(reason,), daemon=True).start()

    addr = (cfg.get("listen", "0.0.0.0"), int(cfg.get("port", 15022)))
    srv = FanlibServer(addr, FanlibHandler, cfg, store, bgm, do_scan_async)
    log.info("fanlib %s 启动: http://%s:%d  (mediaRoot=%s)",
             VERSION, cfg.get("listen"), addr[1], cfg.get("mediaRoot"))
    # 首扫放后台，不阻塞端口监听
    threading.Thread(target=do_scan, args=("startup",),
                     name="startup-scan", daemon=True).start()
    threading.Thread(target=scan_loop, name="scan-loop", daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()