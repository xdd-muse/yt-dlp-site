# VPNGate 代理池（可选组件）

给下载站提供一组“验证过能下 YouTube”的备用出口。机房 IP 下 YouTube
常被 bot 验证拦，VPNGate 是志愿者分享的线路，不少是家庭宽带 IP，
能过验证；代价是速度和稳定性参差，所以定位是兜底，不是主力。

## 原理

- 从 VPNGate 公开列表拉候选服务器，逐台试连 OpenVPN
- 每台连接隔离在独立 network namespace 里，对外暴露一个 SOCKS5
  代理：`socks5h://10.98.<slot>.2:1080`
- 槽位只有同时满足两条才算存活：出口 IP 已核实、且经它做一次
  YouTube 提取成功
- 保持 `POOL_SLOTS`（默认 5）台存活；每 `POOL_CHECK_INTERVAL`
  （默认 300 秒）巡检，死了自动换新补位，失败的 IP 冷却 2 小时
- 状态写到 `state.json`，下载站通过 `POOL_STATE` 环境变量读它，
  默认模式失败时自动切池子重试，页面也可强制走代理池

## 部署要点

- 需要 root（建 netns、iptables NAT）、`openvpn`、`microsocks`、
  `iproute2`，以及能跑通 YouTube 提取的 yt-dlp
- 用 `vpngate-pool.service` 模板建 systemd 服务；把
  `HOST_EGRESS` 改成服务器自己的公网 IP（槽位出口必须与它不同
  才算数），不要把真实服务器地址写进代码仓库
- 流量经过志愿者的机器：只适合下公开视频，不要走任何账号流量
