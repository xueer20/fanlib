# -*- coding: utf-8 -*-
"""Probe ani-rss config + data model on the NAS. Read-only.

默认路径是作者 NAS 部署的例子；跑之前改成自己的环境，或用环境变量
FANLIB_PROBE_CFG 覆盖。
"""
import json, os

CFG = os.environ.get("FANLIB_PROBE_CFG", "/vol1/1000/Docker/ANI-RSS/config")

def trunc(v, n=300):
    s = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
    return s[:n]

for fn in ("config.v2.json", "ani.v2.json"):
    p = os.path.join(CFG, fn)
    print("##### %s (%s bytes)" % (fn, os.path.getsize(p)))
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception as e:
        print("parse fail:", e)
        continue
    if not isinstance(d, dict):
        print("  top-level type:", type(d).__name__)
        continue
    for k, v in d.items():
        if isinstance(v, (dict, list)):
            print("  KEY %s: %s len=%d" % (k, type(v).__name__, len(v)))
        else:
            print("  KEY %s: %s" % (k, trunc(v, 120)))
    # dive into containers
    for k, v in d.items():
        if isinstance(v, dict) and len(v) > 2:
            print("  --- sample entries of dict[%s] ---" % k)
            for i, (k2, v2) in enumerate(v.items()):
                if i >= 2:
                    break
                print("    [%s] => %s" % (k2, trunc(v2, 500)))
        elif isinstance(v, list) and len(v) > 0:
            print("  --- sample entries of list[%s] ---" % k)
            for i, v2 in enumerate(v[:2]):
                print("    [%d] => %s" % (i, trunc(v2, 500)))
    print()

# hunt for bangumi/bgm/tmdb/subject references anywhere in ani.v2.json
print("##### keyword hunt in ani.v2.json")
try:
    raw = open(os.path.join(CFG, "ani.v2.json"), encoding="utf-8").read()
    for kw in ("bangumi", "bgm", "tmdb", "subject", "anidb", "tvdb"):
        idx = raw.lower().find(kw)
        print("  kw=%s found=%s at=%d" % (kw, idx >= 0, idx))
        if idx >= 0:
            print("    context: ...%s..." % raw[max(0, idx - 120):idx + 200].replace("\n", " "))
except Exception as e:
    print("  fail:", e)