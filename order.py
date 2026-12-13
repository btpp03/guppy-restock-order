#!/usr/bin/env python3
"""GuppyNodes 免费 Guppy Tier (Free) 补货监控 + 有货自动下单 + 每 3 天汇报。

站点：https://billing.guppynodes.com/products/minecraft-free/guppy-tier-free

三条腿：
  1) 纯 HTTP 探库存（无浏览器，秒级）。页面出现 "out of stock" = 没货。
  2) 有货才拉起 SeleniumBase UC 头显（xvfb）：登录（Livewire + Turnstile）→ 清空购物车
     → 加购 → 勾 ToS → 点 Checkout → 回 /services 核验实例真的建出来（判据只看这个）。
  3) 汇报腿：每 3 天（北京 09:00）推一条现状（库存 + 账号能否登录 + 现有服务列表）。

前置（一次性）：账号必须已绑 Discord —— Paymenter 免费产品 checkout 前有
"verify with Discord" 硬闸，一次绑定永久记住。未绑时本脚本告警，不静默失败。

Paymenter 下单实测要点（2026-12-13 在 Discord bot 免费层上跑通，开出 Free Tier #366）：
  - 点 Add to cart 后落在 **/cart**，不是 /checkout
  - **没有单独的填表页**：勾 ToS → 点 Checkout 就是最终提交，成功后跳 /services/<id>
  - **`element.click()` 会被 Livewire 吞掉**（URL 不变、零报错）→ 必须用 CDP 真鼠标事件
  - Checkout 前先清空购物车，避免重复条目叠成多份

通知纪律：
  - 没货且非汇报日 → 静默
  - 有货下单成功 / 失败 / Discord 未绑 / 探测异常 → 告警
  - 每 3 天北京 09:00 → 汇报一条（脚本内门控，不需要第二条腿）

环境变量：
  GUPPY_EMAIL / GUPPY_PASSWORD   必填
  TG_BOT_TOKEN / TG_CHAT_ID      告警推送（@btppnode_bot → DM）
  TG_THREAD_ID                   可选
  INPUT_SOURCE                   cron = 定时腿（没货静默）；report = 强制汇报；manual = 手动
  CHROME_BIN                     可选，本机 arm64 必给（snap chromium 在 xvfb 下起不来）
  LOCAL_PROXY                    可选，如 http://127.0.0.1:18080
"""
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

PRODUCT_URL = "https://billing.guppynodes.com/products/minecraft-free/guppy-tier-free"
CART_URL = "https://billing.guppynodes.com/cart"
BASE = "https://billing.guppynodes.com"
LOGIN_URL = BASE + "/login"
SERVICES_URL = BASE + "/services"
SITEKEY = "0x4AAAAAACKtLmSN8XKtjB_t"
PRODUCT_NAME_RE = r"guppy\s*tier"
REPORT_HOUR_BJ = 9          # 腿是整点 UTC 跑的：09 BJ = 01 UTC

REPO_URL = "https://github.com/btpp03/guppy-restock-order"
EMAIL = os.environ.get("GUPPY_EMAIL", "").strip()
PW = os.environ.get("GUPPY_PASSWORD", "").strip()
SOURCE = (os.environ.get("INPUT_SOURCE", "manual") or "manual").strip()
CHROME_BIN = os.environ.get("CHROME_BIN", "").strip()
LOCAL_PROXY = os.environ.get("LOCAL_PROXY", "").strip()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")
BJ = timezone(timedelta(hours=8))
SHOT = "/tmp/guppy_restock.png"


def log(*a):
    print(datetime.now(BJ).strftime("%H:%M:%S"), *a, flush=True)


def tg(text):
    tok = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat = os.environ.get("TG_CHAT_ID", "").strip()
    if not (tok and chat):
        log("tg skipped (no creds) | text=", text[:300])
        return
    payload = {"chat_id": chat, "text": text, "disable_web_page_preview": True}
    th = os.environ.get("TG_THREAD_ID", "").strip()
    if th:
        payload["message_thread_id"] = int(th)
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % tok,
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            log("tg ok", r.status)
    except Exception as exc:
        log("tg failed:", exc)


def report_day():
    """每 3 天一次：北京 09:00 且年积日是 3 的倍数。"""
    n = datetime.now(BJ)
    return n.hour == REPORT_HOUR_BJ and (n.timetuple().tm_yday % 3 == 0)


# ──────────────────── 腿 1：纯 HTTP 探库存 ────────────────────

def stock_state():
    """返回 (in_stock, note)。页面出现 'out of stock' 即没货。"""
    req = urllib.request.Request(PRODUCT_URL, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            html = r.read().decode("utf-8", "replace")
    except Exception as exc:
        return None, "探测失败: %s" % str(exc)[:160]
    low = html.lower()
    if "out of stock" in low:
        return False, "out of stock"
    if "add to cart" in low:
        return True, "in stock + Add to cart"
    return None, "状态不明（无 out of stock 也无 Add to cart）—— 可能被 CF 盾拦了"


# ──────────────────── 腿 2：UC 头显下单 ────────────────────

JS_HELPERS = r"""
function lwRoot(el){ var n = el; while(n){ if(n.getAttribute && n.getAttribute('wire:id')) return n; n = n.parentElement; } return null; }
function setVal(el, v){ var s = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set; s.call(el, v); el.dispatchEvent(new Event('input',{bubbles:true})); el.dispatchEvent(new Event('change',{bubbles:true})); return 'ok'; }
"""

RENDER_JS = r"""
var sk = arguments[0];
var done = arguments[arguments.length-1];
window.__ts_token = '';
function render(){
  var d = document.getElementById('hermes-ts');
  if(!d){
    d = document.createElement('div');
    d.id = 'hermes-ts';
    d.style.cssText = 'position:fixed;left:30px;bottom:90px;z-index:2147483647;background:#fff;padding:10px;';
    document.body.appendChild(d);
  }
  window.turnstile.render(d, {
    sitekey: sk, theme: 'light',
    callback: function(t){ window.__ts_token = t; },
    'error-callback': function(){ window.__ts_token = ''; }
  });
  done('rendered');
}
if (window.turnstile && window.turnstile.render) { render(); }
else {
  var s = document.createElement('script');
  s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
  s.onload = function(){ setTimeout(render, 800); };
  s.onerror = function(){ done('script_error'); };
  document.head.appendChild(s);
}
"""

TOKEN_JS = r"""
var t = window.__ts_token || '';
if (!t) { var e = document.querySelector('[name="cf-turnstile-response"]'); t = e ? (e.value || '') : ''; }
return t;
"""

RESET_JS = r"""
var d = document.getElementById('hermes-ts');
if (window.turnstile && d) { try { window.turnstile.reset(d); } catch(e) {} }
window.__ts_token = '';
return 1;
"""

FILL_LOGIN_JS = JS_HELPERS + r"""
var c = arguments[0];
var pw = document.querySelector('input[type="password"]');
var em = document.querySelector('input[type="email"]') || document.querySelector('input[name="email"]');
var out = {email: setVal(em, c.email), pw: setVal(pw, c.password)};
window.__lw_root = lwRoot(pw);
out.wid = window.__lw_root ? window.__lw_root.getAttribute('wire:id') : null;
return JSON.stringify(out);
"""

INJECT_JS = JS_HELPERS + r"""
var tok = arguments[0];
var out = {hidden:0, livewire:false, wid:null, err:null};
var h = document.querySelector('input[name="cf-turnstile-response"]');
if (h){ setVal(h, tok); out.hidden = (h.value||'').length; }
var root = window.__lw_root || lwRoot(document.querySelector('input[type="password"]'));
if (root) out.wid = root.getAttribute('wire:id');
try {
  if (root && window.Livewire && window.Livewire.find){
    window.Livewire.find(root.getAttribute('wire:id')).set('captcha', tok, false);
    out.livewire = true;
  }
} catch(e){ out.err = String(e); }
return JSON.stringify(out);
"""

SUBMIT_LOGIN_JS = JS_HELPERS + r"""
var root = window.__lw_root || lwRoot(document.querySelector('input[type="password"]')) || document;
var cands = Array.from(root.querySelectorAll('button')).filter(function(x){ return /sign\s*in|log\s*in/i.test(x.textContent||''); });
if(!cands.length) return 'nobtn';
var b = cands.find(function(x){ return x.type === 'submit'; }) || cands[0];
b.scrollIntoView({block:'center'});
b.click();
return 'clicked:' + (b.textContent||'').replace(/\s+/g,' ').trim();
"""

DUMP_JS = r"""
var main = document.querySelector('main') || document.body;
return JSON.stringify({
  url: location.href,
  txt: (main.innerText||'').replace(/\n{2,}/g,'\n').slice(0,1000),
  btns: [...document.querySelectorAll('button, a[href]')].map(function(e){
    var t=(e.innerText||'').replace(/\s+/g,' ').trim();
    return t ? (e.tagName==='A' ? 'A:'+t : 'B:'+t) : null;
  }).filter(Boolean).slice(0,40)
});
"""

SERVICES_JS = r"""
var main = document.querySelector('main') || document.body;
return JSON.stringify({
  url: location.href,
  txt: (main.innerText||'').replace(/\n{2,}/g,'\n').slice(0,900)
});
"""

# 取元素中心坐标（滚到视口中间）——给 CDP 真鼠标点击用
RECT_JS = r"""
var e = (%s);
if(!e) return null;
e.scrollIntoView({block:'center'});
var r = e.getBoundingClientRect();
return JSON.stringify({x: r.x + Math.min(r.width/2, 60), y: r.y + r.height/2});
"""

FIND_ADD_CART = ("[...document.querySelectorAll('a,button')]"
                 ".find(function(x){ return /add to cart|order now/i.test(x.innerText||''); })")
FIND_REMOVE = ("[...document.querySelectorAll('button')]"
               ".find(function(b){ return /^remove$/i.test((b.innerText||'').trim()); })")
FIND_CHECKOUT = ("[...document.querySelectorAll('button')]"
                 ".find(function(b){ return /^checkout$/i.test((b.innerText||'').trim()); })")
FIND_TOS = "document.querySelector('#tos')"


def _driver():
    """本机 arm64 需给 CHROME_BIN（snap chromium 在 xvfb 下起不来 → 'cannot connect to chrome'）。"""
    from seleniumbase import Driver
    kw = dict(uc=True, headless=False, browser="chrome",
              no_sandbox=True, disable_gpu=True,
              port=random.randint(22000, 29000))   # 别用默认 9222，避免残留进程撞端口
    if CHROME_BIN:
        kw["binary_location"] = CHROME_BIN
        try:
            out = subprocess.check_output([CHROME_BIN, "--version"]).decode("utf-8", "replace")
            kw["driver_version"] = out.strip().split()[-1].split(".")[0]
        except Exception:
            pass
    if LOCAL_PROXY:
        kw["proxy"] = LOCAL_PROXY
    return Driver(**kw)


def jsnav(d, url, wait=6):
    """页内跳转：绕开 SeleniumBase uc_special_open_if_cf 包装（同会话第二次 d.get() 会搞死 driver）。"""
    try:
        d.execute_script("window.location.href = arguments[0];", url)
    except Exception as exc:
        log("jsnav warn:", exc)
    time.sleep(wait)
    for _ in range(15):
        try:
            if d.execute_script("return document.readyState") == "complete":
                break
        except Exception:
            pass
        time.sleep(1)


def mouse_click_finder(d, finder, label=""):
    """真鼠标事件点元素：.click() 会被 Livewire 吞掉（URL 不变、零报错）。"""
    try:
        raw = d.execute_script(RECT_JS % finder)
    except Exception as exc:
        return "rect-err %s" % str(exc)[:80]
    if not raw:
        return "notfound"
    box = json.loads(raw)
    for t, b, c in (("mouseMoved", "none", 0), ("mousePressed", "left", 1), ("mouseReleased", "left", 0)):
        d.execute_cdp_cmd("Input.dispatchMouseEvent",
                          {"type": t, "x": int(box["x"]), "y": int(box["y"]),
                           "button": b, "clickCount": c})
        time.sleep(0.15)
    log("  click %s %.0f,%.0f" % (label, box["x"], box["y"]))
    return "clicked"


def solve_token(d):
    d.set_script_timeout(45)
    tok = ""
    for i in range(1, 4):
        if i > 1:
            d.execute_script(RESET_JS)
            time.sleep(2)
        log("render", d.execute_async_script(RENDER_JS, SITEKEY))
        time.sleep(4)
        tok = d.execute_script(TOKEN_JS) or ""
        if tok:
            return tok
        try:
            d.uc_gui_click_captcha()
        except Exception:
            pass
        deadline = time.time() + 40
        while time.time() < deadline:
            tok = d.execute_script(TOKEN_JS) or ""
            if tok:
                return tok
            time.sleep(1)
    return tok


def login(d):
    d.get(LOGIN_URL)
    time.sleep(6)
    log("login page", d.current_url)
    log("fill", d.execute_script(FILL_LOGIN_JS, {"email": EMAIL, "password": PW}))
    tok = solve_token(d)
    if not tok:
        return False, "登录页拿不到 Turnstile token"
    log("token", len(tok), "chars")
    log("inject", d.execute_script(INJECT_JS, tok))
    log("submit", d.execute_script(SUBMIT_LOGIN_JS))
    for _ in range(25):
        time.sleep(1)
        if "/login" not in d.current_url:
            break
    time.sleep(2)
    log("after login", d.current_url)
    if "/login" in d.current_url:
        return False, "登录后仍在 /login（凭据或盾失败）"
    if "/email/verify" in d.current_url:
        return False, "账号邮箱未验证，停在 /email/verify"
    return True, d.current_url


def service_lines(d):
    """读 /services 列表，返回服务条目（丢掉 "Every month - Renews in" / "4 weeks" 这类 UI 碎片）。"""
    jsnav(d, SERVICES_URL)
    svc = json.loads(d.execute_script(SERVICES_JS) or "{}")
    txt = svc.get("txt") or ""
    if re.search(r"no services found", txt, re.I):
        return []
    out = []
    for line in txt.splitlines():
        s = line.strip()
        if not s or s.lower() == "services":
            continue
        if re.match(r"^\d+\s+(day|week|month|year)s?$", s, re.I):      # "4 weeks"
            continue
        if re.match(r"^(every|renews|status|actions|view|cancel|product details"
                    r"|name|price|billing|manage)", s, re.I):
            continue
        if re.match(r"^[\-\d\s%€$.]+$", s):
            continue
        out.append(s)
    return out[:10]


# ── 服务详情 / 续期（Paymenter 的 "Renew in N Days" 是到窗口才解锁的倒计时） ──

SERVICE_HREF_JS = r"""
var seen = {};
[...document.querySelectorAll('a[href]')].forEach(function(a){
  var m = (a.getAttribute('href')||'').match(/\/services\/(\d+)/);
  if (m) seen[m[1]] = true;
});
return JSON.stringify(Object.keys(seen));
"""

DETAIL_JS = r"""
var t = ((document.querySelector('main')||document.body).innerText||'');
var renewEl = [...document.querySelectorAll('a,button')].find(function(e){ return /renew/i.test(e.innerText||''); });
return JSON.stringify({
  url: location.href,
  txt: t.replace(/\n{2,}/g,'\n').slice(0,900),
  renews: (t.match(/Renews on:\s*\n?\s*([^\n]+)/) || [])[1] || null,
  status: (t.match(/Status:\s*\n?\s*([^\n]+)/) || [])[1] || null,
  renewLabel: renewEl ? (renewEl.innerText||'').replace(/\s+/g,' ').trim() : null,
  renewHref: renewEl ? (renewEl.getAttribute('href')||'') : null
});
"""

FIND_RENEW = ("[...document.querySelectorAll('a,button')]"
              ".find(function(e){ return /renew/i.test(e.innerText||''); })")
FIND_CONFIRM = ("[...document.querySelectorAll('button,a')]"
                ".find(function(e){ var t=(e.innerText||'').replace(/\\s+/g,' ').trim();"
                " return /^(renew|confirm|yes|renew now|proceed|continue|order now)$/i.test(t)"
                " && !/renew in/i.test(t); })")

RENEW_WINDOW_DAYS = 16      # 距到期 ≤ 这么多天才动手（"Renew in 14 Days" 到窗口才解锁）
RENEW_URGENT_DAYS = 3       # 剩这么少还续不上 → 告警

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    m = re.match(r"^([A-Za-z]{3})[a-z]*\s+(\d{1,2}),\s*(\d{4})$", s)
    if m and m.group(1).title() in _MONTHS:
        return datetime(int(m.group(3)), _MONTHS[m.group(1).title()], int(m.group(2))).date()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    return None


def service_ids(d):
    jsnav(d, SERVICES_URL)
    try:
        return json.loads(d.execute_script(SERVICE_HREF_JS) or "[]")
    except Exception:
        return []


def service_due_dates(d):
    """[(sid, 'Renews on', 剩余天数), ...]"""
    out = []
    for sid in service_ids(d):
        jsnav(d, "%s/%s" % (SERVICES_URL, sid))
        time.sleep(2)
        st = json.loads(d.execute_script(DETAIL_JS) or "{}")
        due = parse_date(st.get("renews"))
        days = (due - datetime.now(BJ).date()).days if due else None
        out.append((sid, st.get("renews"), days))
    return out


def renew_services():
    """到窗口就点续期。返回 (changed_list, note, shot)。

    纪律：只有「真的续上了」才报；窗口没开（点了没反应）静默；剩 ≤3 天还续不上才告警。
    """
    d = _driver()
    try:
        ok, info = login(d)
        if not ok:
            return [], "登录失败: %s" % info, ""
        ids = service_ids(d)
        log("services:", ids)
        if not ids:
            return [], "没有服务", ""
        changed, notes, urgent = [], [], []
        for sid in ids:
            jsnav(d, "%s/%s" % (SERVICES_URL, sid))
            time.sleep(2)
            st = json.loads(d.execute_script(DETAIL_JS) or "{}")
            due = parse_date(st.get("renews"))
            days = (due - datetime.now(BJ).date()).days if due else None
            log("service", sid, "due", st.get("renews"), "days", days,
                "status", st.get("status"), "label", st.get("renewLabel"))
            if st.get("status") and st["status"].strip().lower() != "active":
                urgent.append("#%s 状态=%s" % (sid, st["status"]))
            if days is None:
                notes.append("#%s 读不到到期日" % sid)
                continue
            if days > RENEW_WINDOW_DAYS:
                notes.append("#%s 剩 %d 天，未到窗口" % (sid, days))
                continue
            before = st.get("renews")
            mouse_click_finder(d, FIND_RENEW, "renew#%s" % sid)
            time.sleep(5)
            if d.execute_script("return !!( " + FIND_CONFIRM + " );"):
                mouse_click_finder(d, FIND_CONFIRM, "confirm")
                time.sleep(6)
            jsnav(d, "%s/%s" % (SERVICES_URL, sid))
            time.sleep(3)
            st2 = json.loads(d.execute_script(DETAIL_JS) or "{}")
            after = st2.get("renews")
            if after and after != before:
                changed.append("#%s %s → %s" % (sid, before, after))
            else:
                notes.append("#%s 点后续期日未变（仍 %s，剩 %d 天，label=%s）"
                             % (sid, after, days, st2.get("renewLabel")))
                if days <= RENEW_URGENT_DAYS:
                    urgent.append("#%s 剩 %d 天仍续不上" % (sid, days))
                    try:
                        d.save_screenshot(SHOT)
                    except Exception:
                        pass
        if changed:
            return changed, "已续期：" + "；".join(changed), ""
        if urgent:
            return [], "⚠️ " + "；".join(urgent), SHOT
        return [], "；".join(notes)[:300], ""
    finally:
        try:
            d.quit()
        except Exception:
            pass


def clear_cart(d):
    """Checkout 前清空购物车，避免重复条目叠成多份。"""
    jsnav(d, CART_URL)
    for _ in range(6):
        if not d.execute_script("return !!( " + FIND_REMOVE + " );"):
            break
        mouse_click_finder(d, FIND_REMOVE, "remove")
        time.sleep(4)


def place_order():
    """返回 (ok, detail, screenshot_path)。"""
    d = _driver()
    try:
        ok, info = login(d)
        if not ok:
            d.save_screenshot(SHOT)
            return False, info, SHOT

        before = service_lines(d)
        log("services before:", before)

        clear_cart(d)

        jsnav(d, PRODUCT_URL)
        dump = json.loads(d.execute_script(DUMP_JS) or "{}")
        if "out of stock" in (dump.get("txt") or "").lower():
            return False, "复探时已无货（瞬间被抢）", ""
        log("add to cart:", mouse_click_finder(d, FIND_ADD_CART, "add2cart"))
        time.sleep(7)
        log("after add2cart:", d.current_url)
        if "/discord/integration/gate" in d.current_url:
            d.save_screenshot(SHOT)
            return False, "卡在 Discord 绑定门（账号未绑 Discord，需人工绑一次）", SHOT

        jsnav(d, CART_URL)
        log("cart dump:", d.execute_script(DUMP_JS))
        if not d.execute_script("return !!( " + FIND_CHECKOUT + " );"):
            d.save_screenshot(SHOT)
            return False, "购物车里没有 Checkout 按钮（加购没成功）", SHOT

        if d.execute_script("var e=document.querySelector('#tos'); return e? e.checked : null;") is False:
            mouse_click_finder(d, FIND_TOS, "tos")
            time.sleep(3)
        log("tos checked:", d.execute_script(
            "var e=document.querySelector('#tos'); return e? e.checked : null;"))

        mouse_click_finder(d, FIND_CHECKOUT, "checkout")
        for _ in range(25):
            time.sleep(1)
            if CART_URL not in d.current_url:
                break
        time.sleep(4)
        log("after checkout:", d.current_url)
        after_txt = (json.loads(d.execute_script(DUMP_JS) or "{}").get("txt") or "")
        log("after txt:", after_txt[:300])

        after = service_lines(d)
        log("services after:", after)
        hit = [x for x in after if re.search(PRODUCT_NAME_RE, x, re.I)]
        if hit:
            return True, "下单成功 | 服务: %s" % hit[0], ""
        if len(after) > len(before):
            return True, "服务数增加 %d→%d | %s" % (len(before), len(after), after), ""
        d.save_screenshot(SHOT)
        return False, ("提交后 /services 未见新服务 | url=%s | %s"
                       % (d.current_url, after_txt[:200])), SHOT
    finally:
        try:
            d.quit()
        except Exception:
            pass


# ──────────────────── 腿 3：每 3 天汇报 ────────────────────

def build_report():
    """汇报文案（会真登录一次去读服务列表）。"""
    in_stock, note = stock_state()
    if in_stock:
        stock_line = "🟢 有货！"
    elif in_stock is False:
        stock_line = "⚪ 无货（%s）" % note
    else:
        stock_line = "⚠️ 探测异常：%s" % note
    lines = ["📋 GuppyNodes 三天一览 | %s" % datetime.now(BJ).strftime("%F %H:%M"),
             "· 库存：%s" % stock_line]
    try:
        d = _driver()
        try:
            ok, info = login(d)
            if ok:
                svc = service_lines(d)
                lines.append("· 账号：✅ 登录 OK，/services 共 %d 项" % len(svc))
                for s in svc[:6]:
                    lines.append("   - %s" % s[:60])
                try:
                    dues = service_due_dates(d)
                    if dues:
                        lines.append("· 续期：" + " / ".join(
                            "#%s %s（剩 %s 天）" % (sid, d_, dd) for sid, d_, dd in dues[:4]))
                except Exception as exc:
                    lines.append("· 续期：读不到（%s）" % str(exc)[:80])
            else:
                lines.append("· 账号：❌ %s" % info)
        finally:
            try:
                d.quit()
            except Exception:
                pass
    except Exception as exc:
        lines.append("· 账号：❌ 浏览器起不来：%s" % str(exc)[:120])
    lines.append("· 监控：每小时跳一次，有货即自动下单；本汇报每 3 天一条")
    lines.append(REPO_URL)
    return "\n".join(lines)


# ──────────────────────── 主流程 ────────────────────────

def main():
    if not EMAIL or not PW:
        log("FATAL: GUPPY_EMAIL / GUPPY_PASSWORD 未配置")
        return 2

    now_bj = datetime.now(BJ)
    do_report = (SOURCE == "report") or (SOURCE == "cron" and report_day())
    do_renew = (SOURCE == "renew") or (SOURCE == "cron" and now_bj.hour == REPORT_HOUR_BJ)
    in_stock, note = stock_state()
    log("stock:", in_stock, "|", note, "| report:", do_report, "| renew:", do_renew)

    if SOURCE == "renew":
        changed, rnote, shot = renew_services()
        if changed:
            tg("✅ GuppyNodes 续期成功 | %s | %s" % (rnote[:240], REPO_URL))
        elif rnote.startswith("⚠️"):
            tg("❌ GuppyNodes 续期告警 | %s | 截图:%s | %s" % (rnote[:300], shot or "-", REPO_URL))
        else:
            log("renew: nothing to do ->", rnote)
            tg("ℹ️ GuppyNodes 续期腿 | %s | %s" % (rnote[:240], REPO_URL))
        return 0

    if in_stock is False:
        if do_renew:
            changed, rnote, shot = renew_services()
            if changed:
                tg("✅ GuppyNodes 续期成功 | %s | %s" % (rnote[:240], REPO_URL))
            elif rnote.startswith("⚠️"):
                tg("❌ GuppyNodes 续期告警 | %s | 截图:%s | %s" % (rnote[:300], shot or "-", REPO_URL))
            else:
                log("renew: nothing to do ->", rnote)
        if do_report:
            log("no stock -> report")
            tg(build_report())
        elif not do_renew:
            if SOURCE == "manual":
                tg("ℹ️ GuppyNodes | 仍无货（%s）| 来源:%s | %s" % (note, SOURCE, REPO_URL))
            else:
                log("no stock -> silent")
        return 0

    if in_stock is None:
        tg("⚠️ GuppyNodes 补货监控 | 库存探测异常：%s | 来源:%s | %s"
           % (note, SOURCE, REPO_URL))
        return 1

    log("IN STOCK -> 下单流程")
    ok, detail, shot = place_order()
    if ok:
        tg("✅ GuppyNodes 来货了！免费 Guppy Tier 已下单 | %s | 来源:%s | %s"
           % (detail[:240], SOURCE, REPO_URL))
        return 0
    tg("❌ GuppyNodes 补货但下单未成功 | %s | 来源:%s | 截图:%s | %s"
       % (detail[:300], SOURCE, shot or "-", REPO_URL))
    return 1


if __name__ == "__main__":
    sys.exit(main())
