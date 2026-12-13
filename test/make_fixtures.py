# -*- coding: utf-8 -*-
"""生成本地测试用的假媒体树（幂等，每次重建）。"""
import os
import shutil


def root():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "media")


def w(path, data, mode="wb"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as f:
        f.write(data)


def main():
    r = root()
    if os.path.isdir(r):
        shutil.rmtree(r)

    # --- 番剧/青之箱 ---
    base = os.path.join(r, "番剧", "青之箱 (2024) {tmdb-207347}")
    s1 = os.path.join(base, "Season 1")
    w(os.path.join(base, "tvshow.nfo"),
      '<?xml version="1.0" encoding="utf-8"?>\n'
      "<tvshow>\n"
      "  <title>青之箱</title>\n"
      "  <originaltitle>アオのハコ</originaltitle>\n"
      "  <year>2024</year>\n"
      "  <premiered>2024-10-03</premiered>\n"
      "  <tmdbid>207347</tmdbid>\n"
      "  <plot>测试简介：大喜与千夏。</plot>\n"
      "  <rating>7.0</rating>\n"
      "</tvshow>", "w")
    w(os.path.join(base, "poster.jpg"), b"\xff\xd8\xff\xe0fakejpg" * 10)
    w(os.path.join(s1, "bangumi.ini"), "[Bangumi]\nid=460306\noffset=0\n", "w")
    w(os.path.join(s1, "season.nfo"),
      '<?xml version="1.0" encoding="utf-8"?>\n<season><title>青之箱</title></season>', "w")

    for ep, bgmep in ((1, "1391055"), (2, None)):
        stem = "[测试组] 青之箱 (2024) {tmdb-207347} S01E%02d" % ep
        w(os.path.join(s1, stem + ".mkv"),
          os.urandom(1024 * 1024) + os.urandom(512 * 1024))
        nfo = ('<?xml version="1.0" encoding="utf-8"?>\n<episodedetails>\n'
               "  <title>第%d话</title>\n  <showtitle>青之箱</showtitle>\n"
               "  <plot>测试第%d话简介</plot>\n" % (ep, ep))
        if bgmep:
            nfo += "  <bangumiid>%s</bangumiid>\n" % bgmep
        nfo += "</episodedetails>"
        w(os.path.join(s1, stem + ".nfo"), nfo, "w")
        w(os.path.join(s1, stem + "-thumb.jpg"), b"\xff\xd8\xff\xe0thumb" * 10)
        if ep == 1:
            w(os.path.join(s1, stem + ".ass"),
              "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
              "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,测试字幕中文\n", "w")

    # --- 剧场版/测试电影 ---
    mdb = os.path.join(r, "剧场版", "剧场版 测试电影 (2025) {tmdb-1218925}")
    w(os.path.join(mdb, "剧场版 测试电影 (2025) {tmdb-1218925}.mkv"),
      os.urandom(700 * 1024))
    w(os.path.join(mdb, "movie.nfo"),
      '<?xml version="1.0" encoding="utf-8"?>\n<movie><title>剧场版 测试电影</title><year>2025</year></movie>', "w")

    print("fixtures at", r)


if __name__ == "__main__":
    main()