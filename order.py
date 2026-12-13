#!/usr/bin/env python3
"""GuppyNodes 免费 Guppy Tier (Free) 补货监控 + 有货自动下单。

站点：https://billing.guppynodes.com/products/minecraft-free/guppy-tier-free
架构（两条腿，省钱）：
  1) 纯 HTTP 探库存（无浏览器，秒级）—— 页面出现 "out of stock" 就是没货，静默退出。
  2) 有货才拉起 SeleniumBase UC 头显（xvfb）：登录（Livewire + Turnstile）→ 加购 → checkout 下单
     → 回 /services 核验实例是否真的建出来（判据只看这个，不看 HTTP 200）。

前置（一次性）：该账号必须已绑 Discord（checkout 前有 "verify with Discord" 硬闸，
一次绑定永久记住）。未绑时本脚本会告警提醒，不会静默失败。

通知纪律（cron 腿）：
  - 没货            → 静默
  - 有货但下单失败   → 告警（含截图路径 + 页面文本）
  - 下单成功         → 告警（含实例名/规格）
  - Discord 未绑     → 告警
手动触发（source=manual）时，除“没货”外都会推一条结果。

环境变量：
  GUPPY_EMAIL / GUPPY_PASSWORD   必填
  GUPPY_SERVER_NAME              可选，下单时的服务名，默认 btpp05-guppy
  TG_BOT_TOKEN / TG_CHAT_ID      可选，告警推送（用 @btppnode_bot；DM 一般不带 thread）
  TG_THREAD_ID                   可选
  INPUT_SOURCE                   cron = 定时腿（无事静默），其他 = 手动
  CHROME_BIN                     可选，指定 chrome 路径（本机 arm64 用）
  LOCAL_PROXY                    可选，如 http://127.0.0.1:18080（Turnstile 过不去时挂住宅出口）
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

PRODUCT_URL = ("https://billing.guppynodes.com/products/minecraft-free/guppy-tier-free")
BASE = "https://billing.guppynodes.com"
LOGIN_URL = BASE + "/login"
SERVICES_URL = BASE + "/services"
SITEKEY = "0x4AAAAAACKtLmSN8XKtjB_t"

REPO_URL = "https://github.com/btpp03/guppy-restock-order"
EMAIL = os.environ.get("GUPPY_EMAIL", "").strip()
PW = os.environ.get("GUPPY_PASSWORD", "").strip()
SERVER_NAME = (os.environ.get("GUPPY_SERVER_NAME", "btpp05-guppy").strip()
               or "btpp05-guppy")
SOURCE = (os.environ.get("INPUT_SOURCE", "manual") or "manual").strip()
CHROME_BIN = os.environ.get("CHROME_BIN", "").strip()
LOCAL_PROXY = os.environ.get("LOCAL_PROXY", "").strip()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")
BJ = timezone(timedelta(hours=8))
SHOT = "/tmp/guppy_restock.png"


def log(*a):
    print(datetime.now(BJ).strftime("%H:%M:%S"), *a, flush=True)


def tg(text, force=False):
    tok = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat = os.environ.get("TG_CHAT_ID", "").strip()
    if not (tok and chat):
        log("tg skipped (no creds)")
        return
    if SOURCE == "cron" and not force:
        pass  # cron 腿的静默由调用方控制，这里照发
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


# ────────────────────────── 第 1 条腿：纯 HTTP 探库存 ──────────────────────────

def stock_state():
    """返回 (in_stock, note)。页面出现 'out of stock' 即没货；再要求有 Add to cart。"""
    req = urllib.request.Request(PRODUCT_URL, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            html = r.read().decode("utf-8", "replace")
    except Exception as exc:
        return None, "探测失败: %s" % str(exc)[:160]
    low = html.lower()
    if "out of stock" in low:
        return False, "out of stock"
    has_cart = bool(re.search(r"add to cart", low))
    if "in stock" in low and has_cart:
        return True, "in stock + Add to cart"
    if has_cart:
        return True, "Add to cart present (未见 out of stock)"
    return None, "状态不明（既无 out of stock 也无 Add to cart）—— 可能被 CF 盾拦了"


# ────────────────────────── 第 2 条腿：UC 头显下单 ──────────────────────────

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
  txt: (main.innerText||'').replace(/\n{2,}/g,'\n').slice(0,1200),
  inputs: [...document.querySelectorAll('input,select,textarea')].map(function(e){
    return {id:e.id, name:e.name, type:e.type, req:!!e.required, ph:e.placeholder||'', val:(e.value||'').slice(0,40)};
  }),
  btns: [...document.querySelectorAll('button, a[href]')].map(function(e){
    var t=(e.innerText||'').replace(/\s+/g,' ').trim();
    return t ? (e.tagName==='A' ? 'A:'+t+' -> '+(e.getAttribute('href')||'') : 'B:'+t+':'+e.type) : null;
  }).filter(Boolean).slice(0,40)
});
"""

# 有货时：点 Add to cart（a 或 button 都试），兜底直接走 /checkout
ADD_CART_JS = r"""
var el = Array.from(document.querySelectorAll('a,button')).find(function(x){
  return /add to cart|order now|get started/i.test((x.innerText||''));
});
if(el){ el.scrollIntoView({block:'center'}); el.click(); return 'clicked:' + (el.innerText||'').trim(); }
return 'nobtn';
"""

# checkout 页：填空的必填项 + 勾必选同意框 + 点最终提交
CHECKOUT_JS = JS_HELPERS + r"""
var c = arguments[0];
var filled = [];
var inputs = [...document.querySelectorAll('input,select,textarea')];
for (var i=0;i<inputs.length;i++){
  var e = inputs[i];
  if (e.type === 'hidden' || e.disabled) continue;
  if (e.type === 'checkbox' || e.type === 'radio') continue;
  if (e.name === 'cf-turnstile-response') continue;
  if ((e.value||'').trim()) continue;
  var v = '';
  if (/name|first/i.test(e.name||e.id||'')) v = c.name;
  if (/last|surname/i.test(e.name||e.id||'')) v = c.name;
  if (/email/i.test(e.name||e.id||'')) v = c.email;
  if (/address|street|line1/i.test(e.name||e.id||'')) v = c.addr;
  if (/city|town/i.test(e.name||e.id||'')) v = c.city;
  if (/zip|postal/i.test(e.name||e.id||'')) v = c.zip;
  if (/phone|mobile/i.test(e.name||e.id||'')) v = c.phone;
  if (/country/i.test(e.name||e.id||'')) v = e.options && e.options.length ? e.options[1].value : 'US';
  if (!v && e.tagName === 'SELECT'){
    v = e.options && e.options.length ? e.options[Math.min(1, e.options.length-1)].value : '';
  }
  if (!v) continue;
  if (e.tagName === 'SELECT'){
    e.value = v; e.dispatchEvent(new Event('change',{bubbles:true})); filled.push(e.name+':sel');
  } else {
    setVal(e, v); filled.push((e.name||e.id)+'='+v.slice(0,12));
  }
}
var checks = [...document.querySelectorAll('input[type=checkbox]')].filter(function(e){ return e.required || /tos|terms|agree/i.test(e.name||e.id||''); });
checks.forEach(function(e){ if(!e.checked){ e.click(); } });
return JSON.stringify({filled: filled, checks: checks.length, url: location.href});
"""

FINAL_SUBMIT_JS = r"""
var cands = [...document.querySelectorAll('button,a')].filter(function(x){
  var t=(x.innerText||'').replace(/\s+/g,' ').trim();
  return /^(complete order|place order|pay now|checkout|confirm order|order now|pay|complete)$/i.test(t);
});
if(!cands.length){
  cands = [...document.querySelectorAll('button')].filter(function(x){
    return /complete|place order|pay|confirm/i.test(x.innerText||'');
  });
}
if(!cands.length) return 'nobtn';
var b = cands[0];
b.scrollIntoView({block:'center'});
b.click();
return 'clicked:' + (b.innerText||'').replace(/\s+/g,' ').trim();
"""

SERVICES_JS = r"""
var main = document.querySelector('main') || document.body;
return JSON.stringify({
  url: location.href,
  txt: (main.innerText||'').replace(/\n{2,}/g,'\n').slice(0,900),
  rows: [...document.querySelectorAll('table tbody tr, [class*="service"] a')].map(function(e){
    return (e.innerText||'').replace(/\s+/g,' ').trim().slice(0,120);
  }).filter(Boolean).slice(0,10)
});
"""


def _driver():
    from seleniumbase import Driver
    kw = dict(uc=True, headless=False, browser="chrome",
              no_sandbox=True, disable_gpu=True)
    if CHROME_BIN:
        kw["binary_location"] = CHROME_BIN
        try:
            import subprocess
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


def place_order():
    """返回 (ok, detail, screenshot_path)。"""
    d = _driver()
    try:
        ok, info = login(d)
        if not ok:
            d.save_screenshot(SHOT)
            return False, info, SHOT

        jsnav(d, PRODUCT_URL)
        dump = json.loads(d.execute_script(DUMP_JS) or "{}")
        log("product page:", dump.get("txt", "")[:300])
        if "out of stock" in (dump.get("txt") or "").lower():
            return False, "复探时已无货（瞬间被抢）", ""

        log("add to cart:", d.execute_script(ADD_CART_JS))
        time.sleep(6)
        cur = d.current_url
        log("after add to cart:", cur)
        if "/discord/integration/gate" in cur:
            d.save_screenshot(SHOT)
            return False, "卡在 Discord 绑定门（该账号还没绑 Discord，需人工绑一次）", SHOT

        # 若没自动跳 /checkout，兜底直接走
        if "/checkout" not in d.current_url:
            jsnav(d, PRODUCT_URL.rstrip("/") + "/checkout")
        log("checkout dump:", d.execute_script(DUMP_JS))

        log("fill checkout:", d.execute_script(CHECKOUT_JS, {
            "name": "btpp", "email": EMAIL, "addr": "1 Main St",
            "city": "Beijing", "zip": "100000", "phone": "13800000000"}))
        time.sleep(2)
        log("final submit:", d.execute_script(FINAL_SUBMIT_JS))

        for _ in range(25):
            time.sleep(1)
            if "/checkout" not in d.current_url:
                break
        time.sleep(3)
        log("after submit:", d.current_url)
        after = json.loads(d.execute_script(DUMP_JS) or "{}")
        log("after txt:", (after.get("txt") or "")[:400])

        # 判据：/services 里能看到服务
        jsnav(d, SERVICES_URL)
        svc = json.loads(d.execute_script(SERVICES_JS) or "{}")
        log("services:", json.dumps(svc, ensure_ascii=False)[:600])
        txt = (svc.get("txt") or "")
        if re.search(r"no services|no active services|0 services", txt, re.I) and not svc.get("rows"):
            d.save_screenshot(SHOT)
            return False, "提交后 /services 仍为空（订单可能未落）| url=%s | %s" % (
                after.get("url"), (after.get("txt") or "")[:200]), SHOT
        return True, "下单成功 | /services 有服务 | url=%s | %s" % (
            svc.get("url"), json.dumps(svc.get("rows"), ensure_ascii=False)[:300]), ""
    finally:
        try:
            d.quit()
        except Exception:
            pass


# ────────────────────────── 主流程 ──────────────────────────

def main():
    if not EMAIL or not PW:
        log("FATAL: GUPPY_EMAIL / GUPPY_PASSWORD 未配置")
        return 2

    in_stock, note = stock_state()
    log("stock:", in_stock, "|", note)

    if in_stock is False:
        log("no stock -> silent")
        if SOURCE != "cron":
            tg("ℹ️ GuppyNodes 补货监控 | 仍无货（%s）| 来源:%s | %s" % (note, SOURCE, REPO_URL))
        return 0

    if in_stock is None:
        # 状态不明：可能被盾拦，告警（cron 也告警，因为可能是真的探测被拦）
        tg("⚠️ GuppyNodes 补货监控 | 库存探测异常：%s | 来源:%s | %s"
           % (note, SOURCE, REPO_URL))
        return 1

    log("IN STOCK -> 下单流程")
    ok, detail, shot = place_order()
    if ok:
        tg("✅ GuppyNodes 拿到来货！免费 Guppy Tier 已下单 | %s | 服务名 %s | 来源:%s | %s"
           % (detail[:220], SERVER_NAME, SOURCE, REPO_URL), force=True)
        return 0
    tg("❌ GuppyNodes 补货但下单未成功 | %s | 来源:%s | 截图:%s | %s"
       % (detail[:300], SOURCE, shot or "-", REPO_URL), force=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
