# fanlib — 轻量番剧库服务（Jellyfin 替身）

替代 Jellyfin 在「ani-rss → qBittorrent → 媒体库 → animeko」链路里的角色：
**刮削建库 + 给 animeko 供视频数据**。单文件 Python（纯标准库），常驻内存几十 MB。

```
ani-rss(订阅/下载/整理/写nfo) → qBittorrent → Media 目录
                                                  │ 扫描+解析 nfo/bangumi.ini + Bangumi API 匹配
                                                  ▼
                                              fanlib (本服务, :15022)
                                                  │ Jellyfin 兼容 API + 文件流(Range)
                                                  ▼
                                              animeko「Jellyfin 数据源」→ 播放 → Bangumi 进度
```

## 它做什么 / 不做什么

做：
- 扫描 ani-rss 整理好的目录（`番剧/`、`已完结番剧/`、`剧场版/`），解析现成元数据
  （tvshow.nfo / season.nfo / 每集 .nfo / bangumi.ini），用 ani-rss 订阅记录（bgmUrl）
  和 Bangumi API 补全匹配，建库。
- 对外提供 animeko 实际调用的 Jellyfin REST 子集 + 支持 Range 的文件流 + 外挂字幕接口。
- 自带网页（库浏览 / 待匹配处理 / 配置查看 / 手动重扫）；网页与管理 API **要登录**（账号 = config.json 的 `users`）。

不做：
- 转码（stream 模式直出原流；animeko 播放模式默认 download，够用）。
- 播放进度（animeko→Bangumi 已覆盖）。
- 不动你的文件（只读 Media 目录；库数据存在自己的 library.json）。

## 部署（NAS / fnOS / 任何 Linux）

1. 建一个目录（任意位置，比如 `/opt/fanlib`），放入 `fanlib.py` 和 `config.json`（参考 `config.example.json`）。
2. `config.json` 关键字段——**路径相对、绝对都行**：相对路径按 config 文件所在目录解析，
   不必复刻作者那套 `/vol1`、`/vol2` 目录：
   - `mediaRoot`: 你的媒体库目录（ani-rss/qBittorrent 整理出来的那个目录）
   - `aniRssConfig`: ani-rss 的 `ani.v2.json` 路径（补匹配用；留空跳过）
   - `libraryFile`: 库数据文件，默认 = config 同目录的 `library.json`
   - `apiKey`: 随机长字符串（animeko ApiKey 模式用）
   - `users`: `{"fanlib": "密码"}`（animeko 用户名密码模式用，二选一即可）
3. systemd（示例单元——**把里面两个路径改成你自己的安装目录**）：

```ini
[Unit]
Description=fanlib anime library service
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /vol1/1000/Docker/fanlib/fanlib.py --config /vol1/1000/Docker/fanlib/config.json
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now fanlib
journalctl -u fanlib -f        # 看日志
```

调试：`python3 fanlib.py --config config.json --scan-once` 只扫一遍打印摘要。

## animeko 配置

数据源管理 → 添加「Jellyfin」：
- 服务器地址：填**观看设备能摸到 NAS :15022 的任意地址**——同局域网 IP、你自己的公网入口
  （反代/域名/虚拟网，怎么通怎么填）。下面是作者环境的例子，仅供参考别照抄：
  局域网 `http://192.168.110.100:15022`、EasyTier 虚拟网 `http://10.126.126.1:15022`、
  Lucky 反代的公网域名 `https://fanlib.xueer20.cn:8888`。
- 认证方式 **ApiKey**：User ID 填 `fanlib`（任意非空），API Key 填 config 里的 `apiKey`
- 或认证方式 **用户名密码**：`fanlib` / config 里的密码
- 播放模式：`download`（默认）即可

确认没问题后，Jellyfin 可以停掉留档（别删）：
```bash
docker stop jellyfin && docker update --restart=no jellyfin
```

## 接口兼容（animeko 用到的子集）

| animeko 调用 | fanlib 实现 |
|---|---|
| `POST /Users/AuthenticateByName` | ✓（用户名密码模式） |
| `GET /Items`（searchTerm/parentId/ids/fields/includeItemTypes/分页） | ✓ |
| `GET /Shows/{id}/Seasons`、`GET /Shows/{id}/Episodes?Season=` | ✓ |
| `GET /Items/{id}/Download` | ✓（Range/206） |
| `GET /Videos/{id}/stream?static=true` | ✓（直出原流） |
| `GET /Videos/{id}/{id}/Subtitles/{i}/0/Stream.{codec}` | ✓ |
| `GET /Items/{id}/Images/{type}` | ✓（本地 poster/fanart/thumb） |
| 认证头 `MediaBrowser Token="..."` / `ApiKey` 查询参数 | ✓ |

条目 `ProviderIds` 按 animeko 的匹配规则写：
Episode → `BangumiSubject`=条目id、`Bangumi`=集id；Series/Season/Movie → `Bangumi`=条目id。

## 匹配优先级

1. 网页里手动绑定（library.json 的 bindings，最优先）
2. 季目录里的 `bangumi.ini`（ani-rss 写的，含 id+offset）
3. ani-rss 订阅记录 `ani.v2.json` 的 `bgmUrl`（标题归一化匹配）
4. Bangumi 搜索（标题精确且唯一时自动绑定，`autoSearchBind`）
5. 都失败 → 网页「待匹配」页手动搜索绑定

集级：每集 .nfo 的 `<bangumiid>` 优先；没有则用 Bangumi 剧集接口按集号映射
（支持 offset 修正）。集号从文件名 `SxxExx` 等模式解析。

## 网页与管理 API

- `http://NAS:15022/` — 网页界面（库 / 待匹配 / 配置）。**未登录访问 `/` 给登录页**：
  账号 = config.json `users` 里的账号，登录发 cookie `fanlib_session`（内存态，重启服务要重登）。
- `/api/state`、`/api/library`、`/api/rescan`、`/api/bind`、`/api/bgm-search`、`/api/config`
  同样要**登录 cookie 或 `ApiKey`/`MediaBrowser Token` 头**，否则 401。
- `/System/Info`、`/login` 无需认证。
- animeko 等 API 客户端不受影响：走 `ApiKey` 查询参数 / `MediaBrowser Token` 头
  （或用户名密码模式的 `/Users/AuthenticateByName`）。
- 教训（2026-12-13）：Lucky 的"基本认证"挂在这个域名边缘会把 animeko 一起 401 掉
  （它的 HTTP 客户端只发 ApiKey/MediaBrowser 头，不发 HTTP Basic，URL 里带 user:pass 也不认），
  所以门装在 fanlib 内部；Lucky 上 fanlib 规则的基本认证保持**关闭**（凭证留档在规则里，
  拨回启用会再次切断 animeko）。

## 本地测试

```
python test/make_fixtures.py      # 造假媒体树
python test/test_local.py -v      # 起服务、模拟 animeko 调用、断言
```

## 已知边界（v1）

- 不转码；播放器解不了的封装（如某些 mkv 内封字幕）交给播放器自身处理。
- Bangumi 剧集列表缓存默认 24h（`episodeCacheHours`）；新集没出来时点「重新扫描」或调小缓存。
- 同名多版本（同集多个字幕组文件）会各自成为一条条目，animeko 里手动选源。
- `library.json` 里的 bindings 是粘性的：ani-rss 以后改了订阅，要手动解绑/改 library.json。