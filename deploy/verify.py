# -*- coding: utf-8 -*-
"""NAS 端验证脚本：在 NAS 上跑，模拟 animeko 的调用打真实数据。
用法: cat verify.py | ssh nas 'python3 - <apiKey>'
"""
import http.client
import json
import sys
import urllib.parse

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

KEY = sys.argv[1] if len(sys.argv) > 1 else ""
HOST, PORT = "127.0.0.1", 15022


def get(path, headers=None):
    c = http.client.HTTPConnection(HOST, PORT, timeout=180)
    c.request("GET", path, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, dict(r.getheaders()), data


# 1. 库状态
st, hd, data = get("/api/state")
j = json.loads(data)
print("STATE:", st, json.dumps(j.get("counts"), ensure_ascii=False), "lastScan:", j.get("lastScan"))
pend = j.get("pending", [])
print("PENDING:", len(pend))
for p in pend[:12]:
    print("   pending:", p.get("kind"), p.get("relpath"))

# 2. 真实番剧搜索
for term in ("青之箱", "吊带袜天使", "野生的大魔王", "链锯人", "飙马野郎"):
    q = urllib.parse.urlencode({"searchTerm": term,
                                "includeItemTypes": "Series,Season,Episode,Movie",
                                "fields": "ProviderIds", "ApiKey": KEY})
    st, hd, data = get("/Items?" + q)
    j = json.loads(data)
    items = j.get("Items", [])
    print("SEARCH %r -> %d items" % (term, len(items)))
    for it in items[:8]:
        print("   %s E%s %s | %s | %s" % (
            it.get("Type"), it.get("IndexNumber"),
            (it.get("Name") or "")[:38], it.get("ProviderIds"), it.get("Confidence")))

# 3. 真实文件 Download + Range
q = urllib.parse.urlencode({"searchTerm": "青之箱", "includeItemTypes": "Episode", "ApiKey": KEY})
st, hd, data = get("/Items?" + q)
eps = json.loads(data).get("Items", [])
if eps:
    ep = eps[0]
    st2, hd2, data2 = get("/Items/%s/Download?ApiKey=%s" % (ep["Id"], KEY),
                          {"Range": "bytes=1000000-1000999"})
    print("DOWNLOAD:", st2, hd2.get("Content-Range"), "bytes:", len(data2))
    # 4. MediaStreams（外挂字幕探测）
    q = urllib.parse.urlencode({"ids": ep["Id"], "fields": "MediaStreams", "ApiKey": KEY})
    st3, hd3, data3 = get("/Items?" + q)
    ms = (json.loads(data3).get("Items") or [{}])[0].get("MediaStreams", [])
    print("MEDIASTREAMS:", len(ms), [(m.get("Codec"), m.get("Title")) for m in ms])
    # 5. 字幕接口（若有）
    if ms:
        st4, hd4, data4 = get("/Videos/%s/%s/Subtitles/0/0/Stream.%s?ApiKey=%s"
                              % (ep["Id"], ep["Id"], ms[0].get("Codec", "ass"), KEY))
        print("SUBTITLE:", st4, len(data4), "bytes")
else:
    print("NO EPISODES FOUND for 青之箱")