# 私人视频下载站（yt-dlp）

粘贴链接 → 服务器用 yt-dlp 下载 → 页面给出文件下载链接。只建议自己用，不要公开开放。

## 给 OpenClaw 的部署指令（整段复制给它）

> 在这台服务器上部署当前目录的 yt-dlp-site：
> 1. 安装依赖：python3、ffmpeg、nodejs（新版 yt-dlp 下 YouTube 需要 JS 运行时），再用 pipx 或 venv 安装最新版 `yt-dlp[default]`，确认 `yt-dlp --version` 和 `ffmpeg -version` 正常。
> 2. 生成一个随机访问口令，写进 systemd 服务的 `ACCESS_TOKEN` 环境变量，不要把口令发到公开渠道。
> 3. 用 `yt-dlp-site.service` 模板建 systemd 服务（改好路径和用户），`systemctl enable --now`，确认 `curl http://127.0.0.1:8765/healthz` 返回 ok。
> 4. 用 Caddy 或现有 Nginx 反代到 127.0.0.1:8765 并配 HTTPS（域名我另外给你）。不要直接把 8765 端口开到公网。
> 5. 用 YouTube 测试视频 https://www.youtube.com/watch?v=jNQXAC9IVRw 实测一遍：提交链接、等完成、下载文件、确认能播放，再把站点地址和口令报给我。
> 6. 设一个每周自动更新 yt-dlp 的定时任务（站点经常改版，yt-dlp 不更新就会失效）。
> 7. 代理（可选）：如果我给了代理地址，把它写进服务的 `PROXY_URL` 环境变量（不要写进代码、不要发到公开渠道），重启服务后在页面点「测试代理出口 IP」确认出口 IP 是代理的，再实测下载一遍。

## 手动运行

```bash
ACCESS_TOKEN='换成你的随机口令' YTDLP_BIN=yt-dlp python3 app.py
# 打开 http://127.0.0.1:8765
```

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| ACCESS_TOKEN | 必填 | 访问口令，没设拒绝启动 |
| HOST / PORT | 127.0.0.1 / 8765 | 只监听本机，靠反代对外 |
| YTDLP_BIN | yt-dlp | yt-dlp 可执行文件路径 |
| DOWNLOAD_DIR | ./downloads | 临时文件目录 |
| MAX_MB / MAX_MINUTES | 500 / 120 | 单个文件大小、时长上限 |
| TTL_SECONDS | 3600 | 文件保留时间，过期自动删 |
| PROXY_URL | 空 | 服务器默认代理，如 `socks5h://user:pass@host:1080` 或本机 `http://127.0.0.1:7890`。含账号密码，只放服务器环境变量，不会发到浏览器 |

## 代理怎么用

页面上有三种模式，每次下载可选：

- **服务器默认**：用 `PROXY_URL` 配的代理（没配就是直连）。适合把你自己的节点固定配在服务器上，页面上什么都不用填。
- **直连**：强制不走代理（会忽略服务器上的代理环境变量）。
- **临时填一个**：在页面填 `socks5h://user:pass@host:1080` 或 `http://host:7890`，只对这一次下载生效，浏览器会记住方便下次。注意：页面填的代理只接受公网地址；本机/内网代理（如服务器上跑的 Clash `127.0.0.1:7890`）必须配在 `PROXY_URL` 里，这是防页面被用来探内网。

下载前可点「测试代理出口 IP」，先确认代理通、出口是哪个 IP，再下视频。服务器 IP 被 YouTube 要求登录验证时，换一个干净出口的代理通常就能绕开；代理本身也要有足够带宽，下视频很吃流量。

## 已内置的防护

- 口令校验（常量时间比较）；没口令不能提交也不能下载文件
- 只接受 http/https 公网链接，拒绝指向内网/本机地址的链接（防 SSRF）
- 同一时间只跑一个下载；大小、时长上限；文件 1 小时后自动删除
- 不接受播放列表（--no-playlist），防一次下爆磁盘

## 注意事项（重要）

- **不要做成公开站**：任何人都能下 = 服务器带宽和磁盘被刷、IP 被 YouTube 等站点封、还可能收到版权投诉。自己用、带口令就好。
- 服务器 IP 下 YouTube 有时会被要求登录验证（机房 IP 常见）。真碰上，优先换出口或只下其他站点；不要把自己的 YouTube 账号 cookie 塞进服务器，有封号风险。
- 下载内容请遵守当地法律和站点条款，只下自己有权保存的内容。
- yt-dlp 要保持更新：`pipx upgrade yt-dlp` 或 venv 里 `pip install -U 'yt-dlp[default]'`。
