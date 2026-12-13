# guppy-restock-order

GuppyNodes 免费 **Guppy Tier (Free)** 补货监控 —— 没货静默，有货自动下单，并推 Telegram。

- 目标页：https://billing.guppynodes.com/products/minecraft-free/guppy-tier-free （2.5GB RAM / 300% CPU / 10GB）
- 账号：`btpp05@gmail.com`（GuppyNodes 面板，已邮箱验证）
- 通知：`@btppnode_bot` → 你的 DM

## 它怎么干

四条腿：

1. **纯 HTTP 探库存**：不登录、不起浏览器，页面出现 `out of stock` 就静默退出。
2. **有货才拉起浏览器**：SeleniumBase UC 头显（xvfb）→ 登录（Livewire + Turnstile 自渲染取票）→
   **清空购物车** → 加购 → 勾 ToS → 点 Checkout → 回 `/services` 核验服务真建出来（判据只看这个）。
3. **汇报腿**：每 3 天（北京 09:00）推一条现状（库存 + 账号能否登录 + `/services` 列表 + 各自到期日），
   脚本内门控，不需要第二条腿。
4. **续期腿**：每天北京 09:00 顺带跑一次（和汇报腿同一个 tick）—— 读每个服务的 `Renews on`，
   **距到期 ≤ `RENEW_WINDOW_DAYS`(16) 天**才去点 Renew（Paymenter 的 `Renew in N Days` 是到窗口才解锁的倒计时，
   窗口没开时点了没反应，这是正常的，不告警）；点了之后核对日期是否真的往后走。
   剩 ≤ `RENEW_URGENT_DAYS`(3) 天还续不上 → 告警。`input: renew` 可手动强制跑。

## Paymenter 下单实测要点（2026-12-13 在 bot 免费层跑通，开出 Free Tier #366）

- 点 `Add to cart` 后落在 **`/cart`**，不是 `/checkout`
- **没有单独的填表页**：勾 ToS → 点 `Checkout` 就是最终提交，成功后跳 `/services/<id>`
- **`element.click()` 会被 Livewire 吞掉**（URL 不变、零报错）→ 必须用 CDP 真鼠标事件
- Checkout 前先清空购物车，否则重复加购会叠成多份

## 一次性前置：绑定 Discord

免费产品 checkout 前有硬闸：

> To keep our free services available for real users, we ask you to verify with Discord before checking out.

**绑一次永久记住**，但必须人工绑（Discord OAuth 授权）。没绑时本脚本会推一条告警，不会静默失败。
绑法：登录面板 → Shop → 任一免费产品 → Add to cart → 点 `Link Discord & Continue` → Discord 里 Authorize。

## 触发

| 项 | 值 |
|---|---|
| 定时腿 | cron-job.org job **9071075** → `workflow_dispatch`，**每小时 `:00` UTC** |
| 手动 | Actions 页 `Run workflow`，`source` 留空（manual）；填 `report` 可强制推一条汇报 |

`source=cron` 时：没货静默；有货下单成功/失败、Discord 未绑、探测异常都会推 TG。
汇报腿自动门控在「北京 09:00 且年积日 % 3 == 0」，所以整点腿必须覆盖 09:00 北京（= 01:00 UTC）。

## Secrets

| 名字 | 说明 |
|---|---|
| `GUPPY_EMAIL` | `btpp05@gmail.com` |
| `GUPPY_PASSWORD` | 面板密码 |
| `TG_BOT_TOKEN` | `@btppnode_bot` 的 token |
| `TG_CHAT_ID` | 你的 DM chat id |
| `TG_THREAD_ID` | 可选；DM 话题 id，不填就发到 bot DM 主话题 |

## 本地复跑

```bash
export GUPPY_EMAIL=... GUPPY_PASSWORD=...
export CHROME_BIN=<seleniumbase 自带 chrome-linux-arm64/chrome>   # 本机 arm64 必给
xvfb-run -a python3 order.py                      # INPUT_SOURCE 默认 manual
INPUT_SOURCE=report xvfb-run -a python3 order.py  # 强制推一条汇报
```
Turnstile 过不去时加 `LOCAL_PROXY=http://127.0.0.1:18080`（住宅出口）。

## 已知坑

- `driver.get()` 被 SeleniumBase `uc_special_open_if_cf` 包装，**同一会话第二次 d.get() 会搞死 chromedriver** → 会话内跳转一律走页内 JS（见 `jsnav()`）。
- **本机 arm64 不给 `binary_location` 会起不来**：SeleniumBase 落回 snap chromium，snap 在 xvfb 下读不到 Xauthority → `session not created: cannot connect to chrome at 127.0.0.1:9222`。`_driver()` 已自动取 `CHROME_BIN` 的版本号配 `uc_driver`，并给随机调试端口避免残留进程撞 9222。
- Paymenter 登录提交按钮别用 `/log|sign/i` 找第一个 —— 导航栏的 `Login` 会先命中，点了只 GET 回 `/login`，URL 不变也没报错。要限定在密码框所属的 Livewire 组件内找 `Sign in`。
- Laravel 邮箱验证链接要 auth，匿名点等于没点。
