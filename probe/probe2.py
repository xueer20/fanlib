# -*- coding: utf-8 -*-
"""Probe 2: full ani-rss subscription record + media dir structure + NFO samples. Read-only.

下面两个路径是作者 NAS 部署的例子；跑之前改成自己的环境，或用环境变量
FANLIB_PROBE_ANI / FANLIB_PROBE_MEDIA 覆盖。
"""
import json, os, glob

CFG_ANI = os.environ.get("FANLIB_PROBE_ANI", "/vol1/1000/Docker/ANI-RSS/config/ani.v2.json")
MEDIA = os.environ.get("FANLIB_PROBE_MEDIA", "/vol2/1000/qBittorrent/ANI-RSS/Media")

subs = json.load(open(CFG_ANI, encoding="utf-8"))
print("### subscription records: %d" % len(subs))
keys = set()
for s in subs:
    if isinstance(s, dict):
        keys.update(s.keys())
print("### union of keys: %s" % sorted(keys))
withbgm = [s for s in subs if isinstance(s, dict) and s.get("bgmUrl")]
print("### records with bgmUrl: %d" % len(withbgm))
if subs:
    print("### FULL first record:")
    print(json.dumps(subs[0], ensure_ascii=False, indent=1)[:2600])

print("\n### MEDIA tree (series dirs):")
for root in ("番剧", "剧场版", "已完结番剧"):
    p = os.path.join(MEDIA, root)
    if os.path.isdir(p):
        for d in sorted(os.listdir(p)):
            full = os.path.join(p, d)
            if os.path.isdir(full):
                seasons = sorted(x for x in os.listdir(full) if os.path.isdir(os.path.join(full, x)))
                print("  [%s] %s | seasons=%s" % (root, d, seasons))

print("\n### one season dir listing + episode files:")
cands = glob.glob(os.path.join(MEDIA, "番剧", "*", "Season *"))
for c in cands[:2]:
    print("  DIR: %s" % c)
    for f in sorted(os.listdir(c))[:12]:
        fp = os.path.join(c, f)
        sz = os.path.getsize(fp) if os.path.isfile(fp) else -1
        print("    %s (%d bytes)" % (f, sz))

print("\n### tvshow.nfo sample:")
nfos = glob.glob(os.path.join(MEDIA, "番剧", "*", "tvshow.nfo"))
for n in nfos[:2]:
    print("  FILE: %s" % n)
    print(open(n, encoding="utf-8", errors="replace").read()[:900])

print("\n### episode nfo sample:")
enfos = glob.glob(os.path.join(MEDIA, "番剧", "*", "Season *", "*.nfo"))
for n in enfos[:2]:
    print("  FILE: %s" % n)
    print(open(n, encoding="utf-8", errors="replace").read()[:900])