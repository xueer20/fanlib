# -*- coding: utf-8 -*-
"""fanlib 本地自检：起服务、模拟 animeko 的全部调用、断言结果。

用法: python test/test_local.py [-v]
"""
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
FANLIB = os.path.normpath(os.path.join(HERE, "..", "fanlib.py"))
CFG = os.path.join(HERE, "config.json")
LIB = os.path.join(HERE, "library.json")
HOST, PORT = "127.0.0.1", 15022

results = []


def check(name, cond, extra="", soft=False):
    results.append((name, bool(cond), soft))
    tag = "PASS" if cond else ("WARN" if soft else "FAIL")
    print("%s %s%s" % (tag, name, (" | " + str(extra)) if extra else ""))


def req(method, path, headers=None, body=None):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=30)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    out = (resp.status, dict(resp.getheaders()), data)
    conn.close()
    return out


def jreq(method, path, headers=None, body=None):
    st, hd, data = req(method, path, headers, body)
    try:
        parsed = json.loads(data.decode("utf-8")) if data else None
    except Exception:
        parsed = None
    return st, hd, parsed, data


def main():
    import make_fixtures
    if os.path.exists(LIB):
        os.remove(LIB)
    make_fixtures.main()

    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, FANLIB, "--config", CFG],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", env=env)
    t0 = time.time()
    up = False
    while time.time() - t0 < 60:
        try:
            s = socket.create_connection((HOST, PORT), 2)
            s.close()
            up = True
            break
        except OSError:
            time.sleep(0.5)
    if not up:
        print("server did not start")
        try:
            print(proc.stdout.read())
        except Exception:
            pass
        return 1
    # 端口先开、扫描在后台：等首扫完成再断言
    t1 = time.time()
    ready = False
    while time.time() - t1 < 90:
        try:
            st, hd, j, raw = jreq("GET", "/api/state?ApiKey=testkey123")
            if st == 200 and (j or {}).get("counts", {}).get("series", 0) >= 1:
                ready = True
                break
        except Exception:
            pass
        time.sleep(1.0)
    if not ready:
        print("startup scan did not finish in time")

    try:
        # t1 错误 ApiKey -> 401
        st, hd, j, raw = jreq("GET", "/Items?searchTerm=x&ApiKey=wrongkey")
        check("t1 错误ApiKey->401", st == 401, st)

        # t2 用户名密码登录
        auth_hdr = ('MediaBrowser Client="Animeko", Device="Animeko", '
                    'DeviceId="test", Version="1.0"')
        st, hd, j, raw = jreq("POST", "/Users/AuthenticateByName",
                              {"Content-Type": "application/json",
                               "Authorization": auth_hdr},
                              json.dumps({"Username": "fanlib", "Pw": "testpass"}))
        token = (j or {}).get("AccessToken")
        check("t2 登录发token", st == 200 and bool(token) and (j.get("User") or {}).get("Id"), j)
        sc = hd.get("Set-Cookie", "") or ""
        cookie = sc.split(";")[0] if "fanlib_session=" in sc else ""
        check("t2c 登录发cookie", bool(cookie), sc[:60])
        st, hd, j, raw = jreq("POST", "/Users/AuthenticateByName",
                              {"Content-Type": "application/json"},
                              json.dumps({"Username": "fanlib", "Pw": "wrong"}))
        check("t2b 错密码->401", st == 401, st)

        # t3 搜索（animeko discovery 调用形状）
        q = urllib.parse.urlencode({
            "searchTerm": "青之箱", "includeItemTypes": "Series,Season,Episode,Movie",
            "fields": "ProviderIds", "enableImages": "false", "recursive": "true",
            "enableTotalRecordCount": "false", "userId": "fanlib", "ApiKey": "testkey123"})
        st, hd, j, raw = jreq("GET", "/Items?" + q)
        items = (j or {}).get("Items", [])
        check("t3 搜索命中>=3条", st == 200 and len(items) >= 3, len(items))
        series = [i for i in items if i.get("Type") == "Series"]
        seasons = [i for i in items if i.get("Type") == "Season"]
        eps = [i for i in items if i.get("Type") == "Episode"]
        check("t3 series.Bangumi=460306",
              bool(series) and (series[0].get("ProviderIds") or {}).get("Bangumi") == "460306",
              series[0].get("ProviderIds") if series else None)
        check("t3 season存在", len(seasons) == 1, len(seasons))
        ep1 = next((e for e in eps if e.get("IndexNumber") == 1), None)
        check("t3 ep1 BangumiSubject=460306 + Bangumi=1391055",
              bool(ep1) and (ep1.get("ProviderIds") or {}).get("BangumiSubject") == "460306"
              and (ep1.get("ProviderIds") or {}).get("Bangumi") == "1391055",
              ep1.get("ProviderIds") if ep1 else None)
        ep2 = next((e for e in eps if e.get("IndexNumber") == 2), None)
        if ep2:
            pid = ep2.get("ProviderIds") or {}
            check("t3b ep2经API映射到集id(软)", pid.get("Bangumi") is not None, pid, soft=True)

        # t4 checkConnection 模拟
        q = urllib.parse.urlencode({
            "searchTerm": "AA测试BB", "limit": "1", "enableTotalRecordCount": "false",
            "includeItemTypes": "Series,Season,Episode,Movie", "ApiKey": "testkey123"})
        st, hd, j, raw = jreq("GET", "/Items?" + q)
        check("t4 checkConnection->200空", st == 200 and (j or {}).get("Items") == [], st)

        # t5 MediaStreams 水合（animeko 的 fields=MediaStreams 调用）
        if ep1:
            q = urllib.parse.urlencode({
                "ids": ep1["Id"], "fields": "MediaStreams", "enableImages": "false",
                "recursive": "false", "enableTotalRecordCount": "false",
                "ApiKey": "testkey123"})
            st, hd, j, raw = jreq("GET", "/Items?" + q)
            its = (j or {}).get("Items", [])
            ms = its[0].get("MediaStreams") if its else []
            check("t5 外挂ass字幕流",
                  st == 200 and len(ms) == 1 and ms[0].get("Codec") == "ass"
                  and ms[0].get("IsExternal") is True and ms[0].get("IsTextSubtitleStream") is True, ms)

            # t6 Download + Range
            st, hd, data = req("GET", "/Items/%s/Download?ApiKey=testkey123" % ep1["Id"],
                               {"Range": "bytes=0-1023"})
            check("t6 Range->206", st == 206 and hd.get("Content-Range", "").startswith("bytes 0-1023/")
                  and len(data) == 1024, (st, hd.get("Content-Range"), len(data)))
            st2, hd2, data2 = req("GET", "/Items/%s/Download?ApiKey=testkey123" % ep1["Id"])
            check("t6b 完整下载", st2 == 200 and len(data2) == 1572864, (st2, len(data2)))

            # t8 stream 模式 + Range
            st3, hd3, data3 = req(
                "GET",
                "/Videos/%s/stream?static=true&MediaSourceId=%s&ApiKey=testkey123" % (ep1["Id"], ep1["Id"]),
                {"Range": "bytes=100-199"})
            check("t8 stream+Range->206", st3 == 206 and len(data3) == 100, (st3, len(data3)))

            # t9 字幕接口
            st4, hd4, data4 = req("GET", "/Videos/%s/%s/Subtitles/0/0/Stream.ass?ApiKey=testkey123"
                                  % (ep1["Id"], ep1["Id"]))
            check("t9 字幕接口内容", st4 == 200 and "测试字幕中文" in data4.decode("utf-8", "replace"), st4)

        # t10 Shows
        if series:
            sid = series[0]["Id"]
            st, hd, j, raw = jreq("GET", "/Shows/%s/Seasons?ApiKey=testkey123" % sid)
            check("t10 Seasons=1", st == 200 and len((j or {}).get("Items", [])) == 1, st)
            st, hd, j, raw = jreq("GET", "/Shows/%s/Episodes?Season=1&ApiKey=testkey123" % sid)
            check("t10b Episodes?Season=1=2", st == 200 and len((j or {}).get("Items", [])) == 2, st)

        # t11 网页：未登录给登录页，带 cookie 给管理页
        st, hd, data = req("GET", "/")
        check("t11a 未登录->登录页", st == 200 and "登录".encode("utf-8") in data
              and b"view-lib" not in data, st)
        st, hd, data = req("GET", "/", {"Cookie": cookie})
        check("t11b cookie->管理页", st == 200 and b"view-lib" in data, st)

        # t12 管理 API
        st, hd, j, raw = jreq("GET", "/api/state")
        check("t12a 无认证->401", st == 401, st)
        st, hd, j, raw = jreq("GET", "/api/state", {"Cookie": cookie})
        c = (j or {}).get("counts", {})
        check("t12 counts=1/2/1", c.get("series") == 1 and c.get("episodes") == 2
              and c.get("movies") == 1, c)

        # t13 bangumi 搜索代理（软：依赖外网）
        st, hd, j, raw = jreq("GET", "/api/bgm-search?q=" + urllib.parse.quote("青之箱"),
                              {"Cookie": cookie})
        res = (j or {}).get("results", [])
        check("t13 bgm-search含460306(软)",
              st == 200 and any(str(r.get("id")) == "460306" for r in res),
              [r.get("id") for r in res][:5], soft=True)

        # t14 token 头认证（用户名密码模式产物）
        st, hd, j, raw = jreq(
            "GET", "/Items?searchTerm=" + urllib.parse.quote("青之箱") + "&userId=x",
            {"Authorization": auth_hdr + ', Token="%s"' % token})
        check("t14 token头认证", st == 200 and len((j or {}).get("Items", [])) >= 3, st)

        # t15 剧场版
        q = urllib.parse.urlencode({"searchTerm": "剧场版 测试电影",
                                    "includeItemTypes": "Movie", "ApiKey": "testkey123"})
        st, hd, j, raw = jreq("GET", "/Items?" + q)
        mvs = (j or {}).get("Items", [])
        check("t15 movie.Bangumi=470660",
              st == 200 and mvs and (mvs[0].get("ProviderIds") or {}).get("Bangumi") == "470660",
              mvs[0].get("ProviderIds") if mvs else None)

    finally:
        proc.terminate()
        try:
            out = proc.stdout.read()
        except Exception:
            out = ""

    hard = [(n, ok) for n, ok, soft in results if not soft]
    npass = sum(1 for _, ok in hard if ok)
    print("\n==== 硬性 %d/%d 通过 ====" % (npass, len(hard)))
    if "-v" in sys.argv:
        print("---- server log tail ----")
        print(out[-4000:])
    return 0 if npass == len(hard) else 2


if __name__ == "__main__":
    sys.exit(main())