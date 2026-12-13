# guppy-restock-order

GuppyNodes 免费 **Guppy Tier (Free)** 补货监控 —— 没货静默，有货自动下单，并推 Telegram。

- 目标页：https://billing.guppynodes.com/products/minecraft-free/guppy-tier-free （2.5GB RAM / 300% CPU / 10GB）
- 账号：`btpp05@gmail.com`（GuppyNodes 面板，已邮箱验证）
- 通知：`@btppnode_bot` → 你的 DM

## 它怎么干

两条腿，省 Actions 时间也省盾的消耗：

1. **纯 HTTP 探库存**（无浏览器）：页面出现 `out of stock` → 没货，直接退出（cron 腿静默）。
2. **有货才拉起浏览器**：SeleniumBase UC 头显（xvfb）→ 登录（Paymenter/Livewire + Cloudflare Turnstile，
   自渲染取票 + 注入 Livewire `captcha`）→ 点 Add to cart → checkout 下单
   → 回 `/services` **核验实例真的建出来了**（判据只看这个，不看 HTTP 200 或 token 长度）。

## 一次性前置：绑定 Discord

免费产品 checkout 前有硬闸：

> To keep our free services available for real users, we ask you to verify with Discord before checking out.

**绑一次永久记住**，但是必须人工绑（Discord OAuth 授权）。没绑时本脚本会推一条告警，
不会静默失败。绑法：登录面板 → Shop → 任一免费产品 → Add to cart → 点 `Link Discord & Continue` → Discord 里 Authorize。

## 触发

| 项 | 值 |
|---|---|
| 定时腿 | cron-job.org → `workflow_dispatch`（本账号 GA 原生 schedule 不 fire） |
| 手动 | Actions 页 `Run workflow`，`source` 留空（manual） |

`source=cron` 时：没货静默；有货下单失败 / 成功 / Discord 未绑 / 库存探测异常 都会推 TG。

## Secrets

| 名字 | 说明 |
|---|---|
| `GUPPY_EMAIL` | `btpp05@gmail.com` |
| `GUPPY_PASSWORD` | 面板密码 |
| `GUPPY_SERVER_NAME` | 下单服务名，默认 `btpp05-guppy` |
| `TG_BOT_TOKEN` | `@btppnode_bot` 的 token |
| `TG_CHAT_ID` | 你的 DM chat id |
| `TG_THREAD_ID` | 可选；DM 话题 id，不填就发到 bot DM 主话题 |

## 本地复跑

```bash
export GUPPY_EMAIL=... GUPPY_PASSWORD=...
xvfb-run -a python3 order.py          # INPUT_SOURCE 默认 manual
```

本机 arm64 另加 `CHROME_BIN=<seleniumbase 自带 chrome-linux-arm64/chrome>`；
Turnstile 过不去时加 `LOCAL_PROXY=http://127.0.0.1:18080`（住宅出口）。

## 已知坑

- `driver.get()` 被 SeleniumBase `uc_special_open_if_cf` 包装，**同一会话第二次 d.get() 会搞死 chromedriver** → 会话内跳转一律走页内 JS（见 `jsnav()`）。
- Paymenter 登录提交按钮别用 `/log|sign/i` 找第一个 —— 导航栏的 `Login` 会先命中，点了只 GET 回 `/login`，URL 不变也没报错。要限定在密码框所属的 Livewire 组件内找 `Sign in`。
- Laravel 邮箱验证链接要 auth，匿名点等于没点。
