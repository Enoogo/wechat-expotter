# -*- coding: utf-8 -*-
"""tests/test_html.py — 验证网页导出的结构 / 样式 / 引用 / 语音 / 转发 / 设置。

检查点（静态部分）：
    * 数据驱动 + 分块渲染（window.WX_DATA / window.WX_DAY + IntersectionObserver）；
    * 自己的气泡 #B9F2B1、对方 #F0F0F2、背景 #FBFBFB，**气泡没有描边**，四角圆角可调；
    * 引用消息用独立气泡显示在正文气泡下方，只占一行，不带“跳转”字样；
    * 引用图片直接显示小图；语音没有音量条，最右侧有灰色时长；
    * 搜索结果悬浮显示（position:fixed），不再插在每日消息顶部；
    * 不再有日期列表 / daySel；日期时间跳转只用 tq；
    * 合并转发的聊天记录折叠成卡片（只显示前 5 行，点开弹窗）；
    * 左上角设置面板：表情开关、时间显示方式、三个滑杆、设为默认值；
    * window.WX_DEFAULTS 带着这三个滑杆的导出默认值。

检查点（JavaScript）：用 node + 一个极简 DOM stub 真跑一遍（node 不在 PATH 就跳过）。
    * 单文件模式渲染全部消息 + 日期分隔线；
    * 搜索过滤、清空恢复、关闭后点搜索框重新浮出结果；
    * 时间跳转瞬时滚动；
    * 语音 / 转发 / 设置面板脚本都能跑通不报错。

用法：python tests\\test_html.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import wxcore  # noqa: E402


QUOTE_XML = """<msg><appmsg><title>这是一条示例回复</title><type>57</type><refermsg>
<type>1</type><svrid>123</svrid><fromusr>wxid_other</fromusr>
<displayname>Alice</displayname><content>Hello world</content>
<createtime>1793940000</createtime></refermsg></appmsg></msg>"""

# 引用“图片”：content 里是转义过的 <msg><img md5=.../></msg>
QUOTE_IMG_XML = """<msg><appmsg><title>这图真好看</title><type>57</type><refermsg>
<type>3</type><svrid>124</svrid><fromusr>wxid_other</fromusr>
<displayname>wxid_other</displayname>
<content>&lt;msg&gt;&lt;img aeskey="abc" md5="107c8359b986d7ee9c1f35b301efa2ba" /&gt;&lt;/msg&gt;</content>
<createtime>1793940000</createtime></refermsg></appmsg></msg>"""

STICKER_XML = ('<msg><emoji md5="abcdef0123456789abcdef0123456789" type="2" len="1000" '
               'cdnurl="http://example/x" /></msg>')

# 合并转发的聊天记录（type 19，内容在 recorditem 里）
RECORD_ITEM = (
    '<recordinfo><title>Bob与宝儿的聊天记录</title><desc>蚕: 你好</desc>'
    '<datalist count="7">' +
    "".join(
        '<dataitem datatype="1"><datadesc>第%d条内容</datadesc><sourcename>%s</sourcename>'
        '<sourcetime>2025-07-31 17:4%d:03</sourcetime></dataitem>' % (i, "甲" if i % 2 else "乙", i)
        for i in range(1, 8)) +
    '</datalist></recordinfo>')
FORWARD_XML = ('<msg><appmsg><title>Bob与宝儿的聊天记录</title><type>19</type>'
               '<recorditem><![CDATA[' + RECORD_ITEM + ']]></recorditem></appmsg></msg>')

# 语音回复：语音 + extcommoninfo 里只有 svrid 的引用
VOICE_REF_XML = ('<msg><voicemsg voicelength="6518" voiceformat="4" />'
                 '<extcommoninfo><refermsg><svrid>555</svrid>'
                 '<createtime>1793940000</createtime></refermsg></extcommoninfo></msg>')

# 引用一条“引用回复”：content 是**二次转义**的整段 XML（用户报的那条）
NESTED_QUOTE_XML = (
    '<msg><appmsg><title>好像是啊</title><type>57</type><refermsg>'
    '<type>49</type><svrid>126</svrid><fromusr>wxid_other</fromusr>'
    '<displayname>Alice</displayname>'
    '<content>&amp;lt;?xml version="1.0"?&amp;gt;&amp;lt;msg&amp;gt;'
    '&amp;lt;appmsg&amp;gt;&amp;lt;title&amp;gt;这也要听？！&amp;lt;/title&amp;gt;'
    '&amp;lt;type&amp;gt;57&amp;lt;/type&amp;gt;&amp;lt;refermsg&amp;gt;'
    '&amp;lt;/refermsg&amp;gt;&amp;lt;/appmsg&amp;gt;&amp;lt;/msg&amp;gt;</content>'
    '<createtime>1793940000</createtime></refermsg></appmsg></msg>')

# 转发记录里再套一层转发记录（datatype=17 + recordxml）
NESTED_RECORD = (
    '<recordinfo><title>外层转发</title><datalist count="2">'
    '<dataitem datatype="17"><datatitle>内层转发</datatitle>'
    '<datadesc>甲: 这句是拍平的\n乙: 不该出现两遍</datadesc>'
    '<sourcename>甲</sourcename><sourcetime>2026-05-16 20:56:41</sourcetime>'
    '<recordxml><recordinfo><title>内层转发</title><datalist count="2">'
    '<dataitem datatype="1"><datadesc>内层第一条</datadesc><sourcename>乙</sourcename>'
    '<sourcetime>2026-05-15 22:52</sourcetime></dataitem>'
    '<dataitem datatype="1"><datadesc>内层第二条</datadesc><sourcename>甲</sourcename>'
    '<sourcetime>2026-05-15 22:53</sourcetime></dataitem>'
    '</datalist></recordinfo></recordxml></dataitem>'
    '<dataitem datatype="1"><datadesc>外层第二条</datadesc><sourcename>甲</sourcename>'
    '<sourcetime>2026-05-16 21:00</sourcetime></dataitem>'
    '</datalist></recordinfo>')
FORWARD_NESTED_XML = ('<msg><appmsg><title>外层转发</title><type>19</type>'
                      '<recorditem><![CDATA[' + NESTED_RECORD + ']]></recorditem>'
                      '</appmsg></msg>')


def make_row(local_id, ts, content, local_type=1, sender=1, server_id=None):
    return {"local_id": local_id, "server_id": server_id or (1000 + local_id),
            "local_type": local_type,
            "sort_seq": ts * 1000, "real_sender_id": sender, "create_time": ts,
            "status": 2, "message_content": content, "packed_info_data": None}


def build_messages():
    rows = [
        make_row(1, 1793850000, "第一天最早的消息 hello world [Wilt]", sender=2),
        make_row(2, 1793850060, "同一天第二条", sender=1),
        make_row(3, 1793940000, QUOTE_XML, local_type=49, sender=1),
        make_row(4, 1793940100, "第二天的消息", sender=2),
        make_row(5, 1793940200, STICKER_XML, local_type=47, sender=2),
        make_row(6, 1793940300, '<sysmsg type="revokemsg"><revokemsg><content>X recalled a '
                                'message</content></revokemsg></sysmsg>', local_type=10000, sender=2),
        make_row(8, 1793940320, QUOTE_IMG_XML, local_type=49, sender=1),
        make_row(9, 1793940400, FORWARD_XML, local_type=49, sender=2),
        make_row(11, 1793940600, NESTED_QUOTE_XML, local_type=49, sender=0),
        make_row(12, 1793940700, FORWARD_NESTED_XML, local_type=49, sender=2),
    ]
    # 语音 + 转文字（packed_info_data：field5 {field1:2, field2:text}）
    text = "这是转出来的字"
    inner = b"\x08\x02\x12" + bytes([len(text.encode())]) + text.encode()
    packed = b"\x2a" + bytes([len(inner)]) + inner
    rows.append({"local_id": 7, "server_id": 1007, "local_type": 34,
                 "sort_seq": 1793940400 * 1000, "real_sender_id": 1,
                 "create_time": 1793940400, "status": 2,
                 "message_content": '<msg><voicemsg voicelength="2200" /></msg>',
                 "packed_info_data": packed})
    rows.append(make_row(10, 1793940500, VOICE_REF_XML, local_type=34, sender=1))
    # 语音转文字 + 引用同时存在：转写要挨着语音，引用在转写下面
    rows.append({"local_id": 13, "server_id": 1013, "local_type": 34,
                 "sort_seq": 1793940800 * 1000, "real_sender_id": 1,
                 "create_time": 1793940800, "status": 2,
                 "message_content": VOICE_REF_XML, "packed_info_data": packed})

    msgs = []
    for r in rows:
        m = wxcore.render_message(r, None, transcript_enabled=True)
        m.sender = "我" if r["real_sender_id"] == 1 else "对方"
        if m.kind == "sticker":
            m.sticker_file = "media/emojis/abcdef0123456789abcdef0123456789.webp"
        if m.kind == "image":
            m.image_file = "media/images/107c8359b986d7ee9c1f35b301efa2ba.jpg"
        if m.kind == "voice":
            m.voice_file = "media/voices/v_test.mp3"
        msgs.append(m)
    return msgs


def make_ctx():
    """给引用块用的上下文（图片 / 表情 / 名字 / 被引用消息）。"""
    def lookup(svrid):
        if str(svrid) == "555":
            return {"text": "被引用的那句原文", "image": "", "sticker": "",
                    "who": "对方", "ts": 1793939000}
        return None

    return wxcore.RenderCtx(
        resolve_name=lambda v: "对方" if wxcore.looks_like_wxid(v or "") else (v or ""),
        image_url=lambda md5: "media/images/%s.jpg" % md5,
        sticker_url=lambda md5: "media/emojis/%s.webp" % md5,
        ref_lookup=lookup,
        ref_index=lambda sid: ("20261106", 3) if str(sid) in ("123", "124") else None)


def find_node():
    exe = shutil.which("node") or shutil.which("node.exe")
    if exe:
        return exe
    for cand in (r"node.exe",
                 r"C:\Program Files\nodejs\node.exe"):
        if os.path.exists(cand):
            return cand
    return None


JS_STUBS = r"""
// ---------------- 极简 DOM stub（够跑 CHAT_JS / SETTINGS_JS / EMOJI_JS） ----------------
var CALLS = { scrollIntoView: 0, scrollTo: 0, scrollBy: 0 };
function matchSel(el, sel) {
  var parts = String(sel).split(','), i, p, tag, cls;
  for (i = 0; i < parts.length; i++) {
    p = parts[i].trim();
    tag = '';
    cls = '';
    if (p.indexOf('.') >= 0) { tag = p.slice(0, p.indexOf('.')); cls = p.slice(p.indexOf('.') + 1); }
    else { tag = p; }
    if (tag && tag !== '*' && el.tagName !== tag) continue;
    if (cls && !(el.classList && el.classList.contains(cls))) continue;
    return true;
  }
  return false;
}
function walkAll(root, out) {
  var kids = root.children || [];
  for (var i = 0; i < kids.length; i++) { out.push(kids[i]); walkAll(kids[i], out); }
  return out;
}
function El(tag) {
  this.tagName = tag || 'div';
  this.nodeType = 1;
  this.children = [];
  this.style = { setProperty: function (k, v) { this[k] = v; } };
  this._html = '';
  this._text = '';
  this._attrs = {};
  this._listeners = {};
  this._classes = {};
  this.id = '';
  var self = this;
  this.classList = {
    add: function (c) { self._classes[c] = 1; },
    remove: function (c) { delete self._classes[c]; },
    contains: function (c) { return !!self._classes[c]; },
    toggle: function (c, on) { if (on) self._classes[c] = 1; else delete self._classes[c]; }
  };
}
Object.defineProperty(El.prototype, 'className', {
  get: function () {
    var out = [];
    for (var k in this._classes) if (this._classes[k]) out.push(k);
    return out.join(' ');
  },
  set: function (v) {
    this._classes = {};
    var parts = String(v || '').split(/\s+/);
    for (var i = 0; i < parts.length; i++) if (parts[i]) this._classes[parts[i]] = 1;
  }
});
Object.defineProperty(El.prototype, 'firstElementChild', {
  get: function () { return this.children.length ? this.children[0] : null; }
});
Object.defineProperty(El.prototype, 'firstChild', {
  get: function () { return this.children.length ? this.children[0] : null; }
});
Object.defineProperty(El.prototype, 'parentNode', {
  get: function () { return this._parent || null; }
});
Object.defineProperty(El.prototype, 'innerHTML', {
  get: function () { return this._html; },
  set: function (v) {
    this._html = v;
    this.children = [];
    if (v) {
      // 只挑出 .row / .sys / .fwd 这类顶层片段做最小还原（够跑测试）
      var re = /<div class="(row[^"]*|sys[^"]*|fwd|multi)"([^>]*)>/g, m, made = [];
      while ((m = re.exec(v))) {
        var el = new El('div');
        el.className = m[1];
        var idm = /id="([^"]+)"/.exec(m[2] || '');
        if (idm) el.id = idm[1];
        var sidm = /data-sid="([^"]+)"/.exec(m[2] || '');
        if (sidm) el._attrs['data-sid'] = sidm[1];
        el._html = v.slice(m.index, m.index + 400);
        // 补几个子节点，方便 querySelector 找到 .mt / .quote / .vplay
        if (el._classes['row']) {
          var mt = new El('div'); mt.className = 'mt'; mt._text = '2026-11-06 10:00:00';
          mt._parent = el;
          el.children.push(mt);
          if (/class="quote"/.test(el._html)) {
            var q = new El('div'); q.className = 'quote';
            q._attrs['data-ref'] = (/data-ref="([^"]+)"/.exec(el._html) || [])[1] || '';
            q._attrs['data-refday'] = (/data-refday="([^"]+)"/.exec(el._html) || [])[1] || '';
            q._attrs['data-refi'] = (/data-refi="([^"]+)"/.exec(el._html) || [])[1] || '';
            q._parent = el;
            el.children.push(q);
          }
          if (/class="vplay"/.test(el._html)) {
            var v = new El('div'); v.className = 'voice';
            var b = new El('button'); b.className = 'vplay'; v.children.push(b);
            var t = new El('div'); t.className = 'vtrack'; v.children.push(t);
            v._parent = el;
            el.children.push(v);
          }
        }
        el._parent = this;
        made.push(el);
      }
      if (made.length) this.children = made;
      else { var c = new El('div'); c._fromHtml = v; this.children.push(c); }
    }
  }
});
Object.defineProperty(El.prototype, 'textContent', {
  get: function () { return this._text; },
  set: function (v) { this._text = String(v); }
});
Object.defineProperty(El.prototype, 'value', {
  get: function () { return this._value || ''; },
  set: function (v) { this._value = v; }
});
El.prototype.setAttribute = function (k, v) { this._attrs[k] = String(v); };
El.prototype.getAttribute = function (k) { return this._attrs[k] === undefined ? null : this._attrs[k]; };
El.prototype.appendChild = function (child) {
  if (child && child.tagName === 'script' && (child.src || (child._attrs && child._attrs.src))) {
    var src = String(child.src || (child._attrs && child._attrs.src) || '');
    var m = /([0-9]{8})\.js$/.exec(src);
    if (m && typeof DAYDATA !== 'undefined' && DAYDATA[m[1]] && typeof window.WX_DAY === 'function') {
      (function (key, recs) {
        setTimeout(function () {
          window.WX_DAY(key, recs);
          if (child.onload) child.onload();
        }, 0);
      })(m[1], DAYDATA[m[1]]);
      return child;
    }
    if (typeof window.WX_SEARCH !== 'undefined' && window.WX_SEARCH && src.indexOf('search') >= 0) {
      setTimeout(function () { if (child.onload) child.onload(); }, 0);
      return child;
    }
    if (src.indexOf('search') >= 0) {
      setTimeout(function () { if (child.onload) child.onload(); }, 0);
      return child;
    }
    return child;
  }
  if (child && child._isFragment) {
    for (var i = 0; i < child.children.length; i++) { child.children[i]._parent = this; this.children.push(child.children[i]); }
    return child;
  }
  if (child && child._parent && child._parent.children) {
    var arr = child._parent.children, k = arr.indexOf(child);
    if (k >= 0) arr.splice(k, 1);
  }
  if (child) child._parent = this;
  this.children.push(child);
  return child;
};
El.prototype.insertBefore = function (child, ref) {
  var idx = 0;
  for (var i = 0; i < this.children.length; i++) if (this.children[i] === ref) { idx = i; break; }
  if (child && child._isFragment) {
    for (var j = child.children.length - 1; j >= 0; j--) this.children.splice(idx, 0, child.children[j]);
    return child;
  }
  this.children.splice(idx, 0, child);
  return child;
};
El.prototype.querySelectorAll = function (sel) {
  var all = walkAll(this, []), out = [];
  for (var i = 0; i < all.length; i++) if (matchSel(all[i], sel)) out.push(all[i]);
  return out;
};
El.prototype.querySelector = function (sel) {
  var r = this.querySelectorAll(sel);
  return r.length ? r[0] : null;
};
El.prototype.addEventListener = function (ev, fn) {
  (this._listeners[ev] = this._listeners[ev] || []).push(fn);
};
El.prototype.fire = function (ev, arg) {
  var ls = this._listeners[ev] || [];
  for (var i = 0; i < ls.length; i++) ls[i].call(this, arg || {});
};
El.prototype.scrollIntoView = function () { CALLS.scrollIntoView++; };
El.prototype.closest = function (sel) { return matchSel(this, sel) ? this : null; };
El.prototype.contains = function () { return false; };
El.prototype.getBoundingClientRect = function () { return {left: 0, top: 0, width: 200, height: 16}; };

var BODY = new El('body');
var DOCEL = new El('html');
var HEAD = new El('head');
var IDS = {};
['list', 'sentinel', 'topSentinel', 'q', 'qFrom', 'qTo', 'qBtn', 'qClear', 'results',
 'hit', 'tq', 'jump', 'lightbox', 'lightboxImg', 'wxAudio', 'fwdModal',
 'fwdTitle', 'fwdBody', 'fwdClose', 'gear', 'settingsPanel', 'settingsClose',
 'emojiToggle', 'timeMode', 'chatWidth', 'bubbleWidth', 'radius', 'vChat',
 'vBubble', 'vRadius', 'saveDefault', 'resetDefault',
 'transcriptToggle', 'revokedToggle', 'hoverLayout', 'hoverTrigger', 'colorSelf', 'colorOther',
 'colorHl', 'swSelf', 'swOther', 'swHl', 'timeFmt', 'timeFmtRow', 'timeFmtCustom',
 'hoverQuote', 'hoverDetail'].forEach(function (id) {
  var el = new El(id === 'list' ? 'main' : 'div');
  el.id = id;
  IDS[id] = el;
});
var document = {
  body: BODY,
  head: HEAD,
  documentElement: DOCEL,
  getElementById: function (id) { return IDS[id] || null; },
  createElement: function (tag) { return new El(tag); },
  createDocumentFragment: function () { var f = new El('frag'); f._isFragment = true; return f; },
  addEventListener: function () {},
  querySelectorAll: function (sel) {
    // 测试里的 IDS 元素没有挂到 BODY 上，这里一起搜（真实浏览器当然都在 document 里）
    var out = BODY.querySelectorAll(sel);
    for (var k in IDS) {
      if (IDS[k] && IDS[k].querySelectorAll) out = out.concat(IDS[k].querySelectorAll(sel));
    }
    return out;
  }
};
var STORE = {};
var localStorage = {
  getItem: function (k) { return STORE[k] === undefined ? null : STORE[k]; },
  setItem: function (k, v) { STORE[k] = String(v); },
  removeItem: function (k) { delete STORE[k]; }
};
var window = {
  WX_DATA: DATA,
  WX_META: META,
  WX_DEFAULTS: DEFAULTS,
  WX_DAYS: [],
  scrollY: 0,
  innerHeight: 800,
  scrollTo: function () { CALLS.scrollTo++; },
  scrollBy: function () { CALLS.scrollBy++; },
  addEventListener: function () {}
};
var IntersectionObserver = function (cb) { this.cb = cb; this.observe = function () {}; };
function requestAnimationFrame(fn) { setTimeout(fn, 0); }
var location = { hash: '', href: '' };
"""

JS_CHECKS = r"""
var out = {};
function daysInList() {
  var n = 0;
  for (var i = 0; i < IDS.list.children.length; i++) {
    if (IDS.list.children[i].className === 'day') n++;
  }
  return n;
}
out.rendered = IDS.list.children.length;
out.days = daysInList();
out.hit = IDS.hit.textContent;
out.chatWidth = DOCEL.style['--maxw'];
out.radius = DOCEL.style['--radius'];
out.hidesRevoked = BODY.classList.contains('hide-revoked');
out.revokedRows = IDS.list.querySelectorAll('.revoked-row').length;
IDS.q.value = 'hello';
IDS.q.fire('input');
setTimeout(function () {
  out.searchHit = IDS.hit.textContent;
  out.searchRendered = IDS.list.children.length;
  IDS.q.value = '';
  IDS.q.fire('input');
  setTimeout(function () {
    out.cleared = IDS.hit.textContent;
    IDS.tq.value = '2026-11-06T00:00:00';
    IDS.jump.fire('click');
    setTimeout(function () {
      out.scrolls = CALLS.scrollIntoView;
      out.afterJump = IDS.list.children.length;
      // 设置：模拟拖动滑杆
      IDS.chatWidth.value = '1000';
      IDS.chatWidth.fire('input');
      out.chatWidth2 = DOCEL.style['--maxw'];
      IDS.bubbleWidth.value = '50';
      IDS.bubbleWidth.fire('input');
      out.bubble = DOCEL.style['--bubble-max'];
      IDS.timeMode.value = 'gap';
      IDS.timeMode.fire('change');
      out.gap = BODY.classList.contains('tm-gap');
      // 时间格式：默认编码 + 自定义编码 + 应用到已渲染的 .mt
      window.WX_APPLY_TIME_FORMAT();
      var mts = IDS.list.querySelectorAll('.mt');
      out.timeDefault = mts.length ? mts[0].textContent : '';
      out.timeAlt = window.WX_FMT_TIME(1793940000, '%Y-%m-%d %H:%M:%S');
      // 悬浮菜单选项（设置里勾选/取消勾选）
      out.hover = window.WX_HOVER_ACTIONS().join(',');
      window.WX_SET_HOVER_ACTIONS(['quote']);
      out.hoverAfter = window.WX_HOVER_ACTIONS().join(',');
      out.hoverStore = STORE['wx_hover_actions_v1'] || '';
      window.WX_SET_HOVER_ACTIONS(['quote', 'detail']);
      // 新增设置：转文字开关 / 悬浮排列 / 显示方式 / 颜色
      IDS.transcriptToggle.checked = false;
      IDS.transcriptToggle.fire('change');
      out.hideTr = BODY.classList.contains('hide-tr');
      IDS.revokedToggle.checked = true;
      IDS.revokedToggle.fire('change');
      out.showsRevoked = !BODY.classList.contains('hide-revoked');
      IDS.hoverLayout.value = 'h';
      IDS.hoverLayout.fire('change');
      out.hlayout = window.WX_HOVER_PREFS().layout;
      IDS.hoverTrigger.value = 'click';
      IDS.hoverTrigger.fire('change');
      out.htrigger = window.WX_HOVER_PREFS().trigger;
      IDS.colorSelf.value = '#123456';
      IDS.colorSelf.fire('input');
      out.selfc = DOCEL.style['--bubble-self'];
      IDS.saveDefault.fire('click');
      out.saved = STORE['wx_html_prefs_v1'] || '';
      console.log(JSON.stringify(out));
    }, 700);
  }, 400);
}, 400);
"""


CONT_STUBS = r"""
var DAYDATA = {};
var META = {mode: 'continuous', day: '20261105', total: 12, daydir: 'days/',
            quotesfile: 'quotes.js'};
var DEFAULTS = {chat: 880, bubble: 68, radius: 12, time: 'always',
                timefmt: '%H:%M:%S %Y-%m-%d %a', emoji: true};
var DAYS = [
  {key: '20261105', label: '2026年11月5日 星期四', count: 6, file: '20261105.html', t0: 1793850000, t1: 1793850300},
  {key: '20261106', label: '2026年11月6日 星期五', count: 6, file: '20261106.html', t0: 1793940000, t1: 1793940600}
];
DAYDATA['20261105'] = DAY1;
DAYDATA['20261106'] = DAY2;
"""

CONT_POST = r"""
window.WX_DAYS = DAYS;
window.WX_SEARCH = [{d: '20261105', t: ['hello world', '同一天第二条']},
                    {d: '20261106', t: ['第二天的消息', '引用原文']}];
"""

CONT_CHECKS = r"""
var out = {};
setTimeout(function () {
  out.daysRendered = IDS.list.children.length;
  out.hit = IDS.hit.textContent;
  // 点一下搜索框就应该立刻浮出结果框（内容可以慢一点）
  IDS.results.classList.remove('on');
  IDS.q.fire('click');
  out.instantOpen = IDS.results.classList.contains('on');
  // 搜索全部记录（只搜 20261106 之后）
  IDS.q.value = '第二天';
  IDS.qFrom.value = '2026-11-06';
  IDS.qBtn.fire('click');
  setTimeout(function () {
    out.searchHit = IDS.hit.textContent;
    out.resultCount = 0;
    for (var i = 0; i < IDS.results.children.length; i++) {
      if (IDS.results.children[i].className === 'ri') out.resultCount++;
    }
    out.resultsOn = IDS.results.classList.contains('on');
    // 点第一条结果 → 跳到 20261106；面板应关闭
    var first = null;
    for (var j = 0; j < IDS.results.children.length; j++) {
      if (IDS.results.children[j].className === 'ri') { first = IDS.results.children[j]; break; }
    }
    if (first) first.fire('click');
    setTimeout(function () {
      out.afterJumpDays = IDS.list.children.length;
      out.scrolls = CALLS.scrollIntoView;
      out.resultsClosed = !IDS.results.classList.contains('on');
      // 搜索框里的叉：同时清空关键词和日期范围
      IDS.qFrom.value = '2026-11-06';
      IDS.qTo.value = '2026-11-07';
      IDS.qClear.fire('click');
      out.clearedRange = (IDS.q.value === '' && IDS.qFrom.value === ''
                          && IDS.qTo.value === '');
      out.highlighted = 0;
      for (var k = 0; k < IDS.list.children.length; k++) {
        if (IDS.list.children[k].classList.contains('hl')) out.highlighted++;
      }
      // 关闭后再次点击搜索框：只重新浮出结果，不改变搜索框自身
      IDS.q.fire('click');
      out.resultsReopen = IDS.results.classList.contains('on');
      // 引用跳转（跨天）
      window.WX_JUMP_REF('2001', '20261105', 0);
      setTimeout(function () {
        out.scrolls2 = CALLS.scrollIntoView;
        console.log(JSON.stringify(out));
      }, 900);
    }, 900);
  }, 600);
}, 400);
"""


def extract_js(html, needle):
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    for b in blocks:
        if needle in b:
            return b
    return ""


def check_js_syntax(node, blocks):
    """把每个 <script> 交给 node 做语法检查（不执行）。"""
    work = tempfile.mkdtemp(prefix="wrg_js_")
    try:
        for i, body in enumerate(blocks):
            p = os.path.join(work, "b%d.js" % i)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write("(function(){\n" + body + "\n})();\n")
            r = subprocess.run([node, "--check", p], capture_output=True, text=True,
                               encoding="utf-8", timeout=60)
            assert r.returncode == 0, "第 %d 段脚本语法有错：%s\n%s" % (i, r.stderr[:800], body[:400])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    msgs = build_messages()
    ctx = make_ctx()
    session = {"username": "wxid_target", "name": "测试会话", "kind": "单聊"}
    defaults = {"chat": 880, "bubble": 68, "radius": 12, "time": "always",
                "timefmt": "%H:%M:%S %Y-%m-%d %a", "emoji": True}
    html = wxcore.build_session_html(session, msgs, "wxid_me", "2026-11-09 23:00:00",
                                     ctx=ctx, defaults=defaults)
    print("HTML size:", len(html.encode("utf-8")))

    # --- 1) 静态检查 ---
    assert "window.WX_DATA = [" in html, "应该用数据驱动而不是直接铺 DOM"
    assert "--bg:#FBFBFB" in html, "背景色应该是 #FBFBFB"
    assert "--bubble-self:#B9F2B1" in html and "--bubble-other:#F0F0F2" in html, "气泡配色不对"
    assert "border-radius:var(--radius)" in html, "气泡应该是四角圆角"
    assert ".bubble::after" not in html, "不应该再有小凸起"
    # 高亮不要深色、不要圆角
    assert "--hl:#EDF7E8" in html, "跳转高亮应该是浅色"
    row_hl = re.search(r"\.row\.hl\{[^}]*\}", html, re.S)
    assert row_hl and "border-radius:0" in row_hl.group(0), "高亮行不该有圆角"
    # 气泡不能有描边
    bubble_css = re.search(r"\.bubble\{[^}]*\}", html, re.S)
    assert bubble_css and "box-shadow" not in bubble_css.group(0), "气泡外面不该有灰色边框"
    assert "IntersectionObserver" in html, "应该分块加载"
    assert 'id="tq"' in html and 'id="jump"' in html, "缺日期/时间跳转"
    assert 'id="daySel"' not in html and "日期下拉" not in html, "日期列表/下拉应该删掉"
    assert ".results{display:none;position:fixed" in html, "搜索结果应该悬浮显示"
    assert "behavior: 'smooth'" not in html and "behavior:'smooth'" not in html, \
        "跳转不应该再用平滑滚动"
    assert 'id="lightbox"' in html, "缺大图预览"
    assert 'id="gear"' in html and 'id="settingsPanel"' in html, "左上角应该有设置按钮"
    assert 'id="chatWidth"' in html and 'id="bubbleWidth"' in html and 'id="radius"' in html, \
        "设置面板要有三个滑杆（聊天宽度 / 气泡宽度 / 圆角）"
    assert 'id="timeMode"' in html, "设置面板要有时间显示方式"
    assert 'id="transcriptToggle"' in html, "设置面板要有语音转文字开关"
    assert 'id="hoverLayout"' in html and 'id="hoverTrigger"' in html, \
        "设置面板要有悬浮菜单排列/显示方式"
    assert 'id="colorSelf"' in html and 'id="colorOther"' in html and 'id="colorHl"' in html, \
        "设置面板要能改三个颜色"
    assert 'id="qClear"' in html and 'class="qclear"' in html, "搜索框里要有清理叉"
    assert ">清空</button>" not in html, "独立的“清空”按钮应该删掉"
    assert 'id="hovertools"' not in html and "hovertools" in html, "悬浮菜单样式缺失"
    assert "flex-direction:column" in html, "悬浮菜单默认应该竖着排列"
    assert "--bubble-self:#B9F2B1" in html and "var(--hl)" in html, "颜色变量缺失"
    assert ".fwd{background:#fff;border-radius:var(--radius)" in html, \
        "转发卡片圆角要跟气泡圆角同步"
    assert 'id="saveDefault"' in html and "设为默认值" in html, "要有「设为默认值」按钮"
    assert 'id="fwdModal"' in html, "缺转发记录弹窗"
    assert 'id="wxAudio"' in html, "缺共享 audio 元素（语音播放器用）"
    assert "返回会话列表" not in html, "应该删掉返回会话列表按钮"
    assert "语音转文字：" not in html, "不要再显示“语音转文字：”"
    assert "这是转出来的字" in html, "转文字内容要显示"
    assert '"🥀"' in html, "微信表情映射缺失"
    assert "media/emojis/abcdef0123456789abcdef0123456789.webp" in html, "表情包图片没渲染"
    assert "sticker-img" in html, "表情包应该用图片显示"
    assert "days.js" in html, "按天页要加载 days.js"
    assert "window.WX_DEFAULTS = " in html, "缺显示默认值"
    assert '--maxw' in html and '--bubble-max' in html and '--radius' in html, "CSS 变量缺失"
    # 悬浮菜单 / 被引 / 详细信息 / 引用索引
    assert 'id="detailModal"' in html and 'id="detailBody"' in html, "缺详细信息弹窗"
    assert "hovertools" in html and "HOVER_LABELS" in html, "缺气泡悬浮菜单"
    assert "showQuotedBy" in html and "quotesfile" in html, "缺「被引」功能和引用索引"
    assert "showDetail" in html and "message_details" not in html, ""
    assert "WX_QUOTES" in wxcore.build_quotes_js({}), "引用索引变量名不对"
    qjs = wxcore.build_quotes_js({"123": [["20261105", 3, "甲", 1793850000, "原文"]]})
    assert '"123"' in qjs and '"20261105"' in qjs, qjs

    # 系统消息（红包）：内容是 HTML 片段，要合理渲染；原始数据不能丢
    hb = ('<img src="SystemMessages_HongbaoIcon.png"/> Opened '
          '<_wc_custom_link_ color="#FD9931" href="weixin://weixinhongbao/opendetail?'
          'sendid=1000000000000000001&amp;sign=f8a9">Red Packet</_wc_custom_link_>')
    hb_msg = wxcore.render_message({
        "local_id": 9001, "server_id": 9002, "local_type": 10000, "sort_seq": 1,
        "real_sender_id": 1, "create_time": 1793940000, "status": 2,
        "message_content": hb, "packed_info_data": None})
    hb_html = wxcore.render_message_html(hb_msg)
    assert "syicon" in hb_html and "🧧" in hb_html, hb_html
    assert "syslink" in hb_html and "Red Packet" in hb_html, hb_html
    visible = re.sub(r'data-raw="[^"]*"', "", hb_html)
    text_only = re.sub(r"<[^>]+>", "", visible)
    assert "_wc_custom_link_" not in text_only and "SystemMessages_" not in text_only, text_only
    assert "Opened" in text_only and "Red Packet" in text_only, text_only
    assert "weixin://weixinhongbao" in hb_html, "红包原始链接要保留（悬停可见）"
    hb_detail = wxcore.message_details(hb_msg)
    assert "weixin://weixinhongbao" in (hb_detail.get("raw") or ""), "详细信息里要有原始内容"
    assert hb_detail.get("text") == "Opened Red Packet", hb_detail

    m = re.search(r"window\.WX_DATA = \[\n(.*)\n\];\n</script>", html, re.S)
    assert m, "数据块结构不对"
    recs = json.loads("[" + m.group(1) + "]")
    print("records:", len(recs), "days:", len({r['d'] for r in recs}))
    assert len(recs) == len(msgs)
    # 默认时间格式：23:57:34 2026-07-08 Wed（"时:分:秒 年-月-日 星期"）
    assert all(re.search(r"\d{2}:\d{2}:\d{2} \d{4}-\d{2}-\d{2} [A-Z][a-z]{2}", r["h"])
               for r in recs), \
        "每条消息都应该显示日期时间（默认 HH:MM:SS YYYY-MM-DD Www）"
    stamps = []
    for r in recs:
        stamps += re.findall(r'<div class="mt">([^<]*)</div>', r["h"])
    assert stamps and all(re.fullmatch(r"\d{2}:\d{2}:\d{2} \d{4}-\d{2}-\d{2} [A-Z][a-z]{2}", s)
                           for s in stamps), stamps[:3]
    assert '"timefmt": "%H:%M:%S %Y-%m-%d %a"' in html, "页面默认值里要带时间格式（含星期）"
    assert 'id="timeFmt"' in html and 'id="timeFmtCustom"' in html, "设置里要能改时间格式（含自定义编码）"
    assert all(r["id"] and r["sid"] for r in recs), "每条记录都要有跳转锚点"
    assert all(r.get("dk") for r in recs), "记录要带日期 key（连续模式按天加载要用）"

    quote_rec = [r for r in recs if 'class="quote"' in r["h"]]
    print("引用记录:", len(quote_rec))
    assert len(quote_rec) >= 2, "引用回复必须显示被引用的原文"
    q0 = quote_rec[0]["h"]
    assert "Hello world" in q0, "引用原文不对"
    assert "Alice" in q0, "引用块里要显示是谁说的"
    assert '<span class="qw">Alice: </span>' in q0, "引用发送人要同行显示（发送人: 内容）"
    assert 'data-ref="123"' in q0 and 'data-refday="20261106"' in q0, "引用块要带跳转信息"
    assert 'data-refi="3"' in q0, "引用块要带当天第几条（连续模式精准跳转）"
    assert '<div class="row me"' in q0 and '<div class="bubble">' in q0, "引用回复要渲染成自己的气泡"
    # 引用不在正文气泡内部，而是正文气泡结束后的独立 .quote
    assert '<div class="bubble"><div class="quote"' not in q0, "引用块不能塞进正文气泡里"
    assert re.search(r'<div class="bubble">.*?</div><div class="quote"', q0, re.S), \
        "引用块应该在正文气泡的外面/下方"
    assert '<div class="quote"' in q0 and "qjump" not in q0, "引用块不要显示“跳转”字样"
    assert 'title="点击跳转到这条消息"' not in q0, "不要用 hover 提示“跳转”"

    # 引用图片：直接给小图；发起人是 wxid 时要换成名字
    img_quote = [r for r in quote_rec if "class=\"qi\"" in r["h"]]
    assert img_quote, "引用图片应该直接显示小图"
    assert "media/images/107c8359b986d7ee9c1f35b301efa2ba.jpg" in img_quote[0]["h"]
    assert "wxid_other" not in img_quote[0]["h"], "引用里的发送人不能显示成 wxid"
    assert "对方: " in img_quote[0]["h"], "wxid 要换成备注/昵称"

    # 引用“引用回复”：content 是二次转义的 XML，不能把整段 XML 当正文显示
    nested_quote = [r for r in quote_rec if "这也要听" in r["h"]]
    assert nested_quote, "二次转义的引用应该能取出 <title>"
    nq = nested_quote[0]["h"]
    assert "<?xml" not in nq and "&lt;?xml" not in nq, nq
    assert '<span class="qt">这也要听？！</span>' in nq, nq
    nested_detail = [r for r in recs if "这也要听" in json.dumps(r.get("o") or {},
                                                                ensure_ascii=False)]
    assert nested_detail and "<?xml" not in json.dumps(nested_detail[0]["o"],
                                                       ensure_ascii=False), "详细信息里也不能是整段 XML"

    # 引用回复的纯文本格式：正文←谁: 原文（不再用“[引用回复] … ↳ 引用 …”）
    plain = [r for r in recs if "←" in (r.get("x") or "")]
    assert plain, "搜索文本里要有“正文←发送人: 原文”格式"
    assert ": " in plain[0]["x"], plain[0]["x"]
    assert "↳ 引用" not in plain[0]["x"], plain[0]["x"]

    # 语音：自定义播放器，没有 🔊
    voice = [r for r in recs if 'class="voice"' in r["h"]]
    assert voice, "语音消息没渲染"
    assert 'class="vplay"' in voice[0]["h"] and 'class="vtrack"' in voice[0]["h"], "语音播放器缺控件"
    assert 'class="vvol"' not in voice[0]["h"] and "vvolwrap" not in html, "音量滑杆应该删掉"
    assert 'class="vdur"' in voice[0]["h"] and "2.2&#8243;" in voice[0]["h"], \
        "语音时长要显示在气泡外面（灰色）"
    assert 'class="voiceline"' in voice[0]["h"], "语音气泡和时长要用横排容器"
    assert voice[0]["h"].index('class="bubble"') < voice[0]["h"].index('class="vdur"'), \
        "对方的时长要在气泡后面"
    assert "&#128266;" not in html and "🔊" not in html, "不该再有 🔊 图标"
    assert "media/voices/v_test.mp3" in voice[0]["h"], "语音文件名没写进播放器"
    assert 'style="width:' not in voice[0]["h"], "语音气泡长度不应再跟时长绑定"
    assert 'data-r=' not in voice[0]["h"] and 'data-w=' not in voice[0]["h"], \
        "语音宽度不再按比例缩放"
    assert ".voice{display:flex" in html, "播放按钮和进度条要并排（flex）"
    # 语音回复要显示引用内容（引用只有 svrid，由 ref_lookup 补出来）
    voice_ref = [r for r in recs if "被引用的那句原文" in r["h"]]
    assert voice_ref, "语音回复要显示被引用的内容"
    assert 'class="quote"' in voice_ref[0]["h"] and 'class="voice"' in voice_ref[0]["h"]
    # 语音转文字 + 引用同时存在：转写紧挨语音，引用在转写下面
    both = [r for r in recs if 'class="tr"' in r["h"] and 'class="quote"' in r["h"]]
    assert both, "测试数据里要有“语音转文字 + 引用”并存的消息"
    bh = both[0]["h"]
    assert bh.index('class="tr"') < bh.index('class="quote"'), bh
    assert bh.index('class="voice"') < bh.index('class="tr"'), bh

    # 合并转发：折叠卡片 + 内嵌 JSON（前 5 行由页面脚本生成）
    fwd = [r for r in recs if 'class="fwd"' in r["h"]]
    assert fwd, "转发的聊天记录要渲染成折叠卡片"
    fh = fwd[0]["h"]
    assert 'class="fwd-json"' in fh and "第1条内容" in fh, "转发内容要内嵌给弹窗"
    assert 'class="fwd-more"' in fh, "要有“共 n 条”提示"
    assert "点击查看全部" not in fh, "转发卡片下方不要再显示“· 点击查看全部”"
    assert fh.count('<div class="fwd-li">') == 0, "前 5 行由脚本生成，不要重复写死"
    # 嵌套转发：外层卡片里内层记录也要是一个转发框（带 rec），而不是拍平的重复文本
    nested_fwd = [r for r in recs if '"rec"' in r["h"] and 'class="fwd"' in r["h"]]
    assert nested_fwd, "嵌套的转发记录要保留 rec 结构"
    nfh = nested_fwd[0]["h"]
    assert '"t": "内层转发"' in nfh, nfh[:800]
    assert "这句是拍平的" not in nfh, "嵌套转发里被拍平的 datadesc 不应该再出现"
    assert 'count="2"' not in nfh and "内层第一条" in nfh, nfh[:800]

    revoke = [r for r in recs if 'class="sys"' in r["h"]]
    assert revoke and "recalled a message" in revoke[0]["h"], "撤回提示没渲染出来"
    assert "</script>" not in m.group(1).replace("<\\/script>", ""), "HTML 里的 </script> 必须被转义"

    # “按天拆分”的日期列表页已经删除，底层按天数据文件仍然存在。
    assert not hasattr(wxcore, "build_chat_index_html"), "工作日历列表页应该删除"
    days = [
        {"key": "20261105", "file": "20261105.html", "label": "2026年11月5日 星期四",
         "count": 12, "first_time": "09:00", "last_time": "23:00", "preview": "你好"},
        {"key": "20261106", "file": "20261106.html", "label": "2026年11月6日 星期五",
         "count": 3, "first_time": "10:00", "last_time": "11:00", "preview": "在吗"},
    ]

    # 连续模式的外壳 / 数据文件
    shell = wxcore.continuous_head(session, 7, "2026-11-09 23:00:00", "20261105", "20261106",
                                   defaults=defaults, days_count=2)
    assert '"mode": "continuous"' in shell, "连续模式 meta 不对"
    assert 'id="qFrom"' in shell and 'id="qTo"' in shell, "连续模式要有日期范围搜索"
    assert 'id="sentinel"' in shell and 'id="topSentinel"' in shell, "连续模式要有上下哨兵"
    assert 'src="days.js"' in shell, "连续模式要加载 days.js"
    assert 'id="daySel"' not in shell, "连续模式不再有日期列表下拉"
    assert 'id="tq"' in shell and 'id="jump"' in shell, "保留日期时间跳转"
    day_js = wxcore.day_data_head("20261105") + '{"t":1}' + wxcore.DAY_DATA_FOOT
    assert day_js.startswith('window.WX_DAY("20261105", [') and day_js.rstrip().endswith("]);")
    assert 'window.WX_DAYS = ' in wxcore.build_days_js(days)
    assert 'window.WX_SEARCH = ' in wxcore.build_search_js([{"d": "20261105", "t": ["你好"]}])

    # --- 2) 真跑 JS ---
    node = find_node()
    if not node:
        print("没有 node，跳过 JS 运行验证")
        print("HTML OK")
        return 0
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    check_js_syntax(node, blocks)
    print("JS 语法 OK（%d 段）" % len(blocks))

    work = tempfile.mkdtemp(prefix="wrg_html_test_")
    try:
        chat_js = extract_js(html, "function buildFwd(card)")
        settings_js = extract_js(html, "wx_html_prefs_v1")
        emoji_js = extract_js(html, "WX_APPLY_EMOJI")
        assert chat_js and settings_js and emoji_js, "没找到页面脚本"
        runner = os.path.join(work, "run.js")
        payload = (
            "var DATA = " + json.dumps(recs, ensure_ascii=False) + ";\n"
            "var META = " + json.dumps({"mode": "single", "day": "", "total": len(recs)}) + ";\n"
            "var DEFAULTS = " + json.dumps(defaults) + ";\n"
            + JS_STUBS + "\n"
            + "var TEXT_NODES = [{nodeValue: 'x [Wilt] y'}];\n"
            + "var NodeFilter = {SHOW_TEXT: 4};\n"
            + "document.createTreeWalker = function () { var i = -1; return {nextNode: function () {"
            + " i++; return i < TEXT_NODES.length ? TEXT_NODES[i] : null; }}; };\n"
            + emoji_js + "\n" + settings_js + "\n"
            + "window.WX_APPLY_EMOJI(document.body);\n"
            + chat_js + "\n" + JS_CHECKS
            + "\nout.emojiText = TEXT_NODES[0].nodeValue;\n"
        )
        payload = payload.replace("console.log(JSON.stringify(out));",
                                  "out.emojiText = TEXT_NODES[0].nodeValue;"
                                  "console.log(JSON.stringify(out));")
        with open(runner, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
        r = subprocess.run([node, runner], capture_output=True, text=True, encoding="utf-8",
                           timeout=120)
        print("node rc:", r.returncode, (r.stderr or "")[:800])
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout.strip().splitlines()[-1])
        print("JS 运行结果:", out)
        assert out["rendered"] >= len(recs), ("应该渲染全部消息", out)
        assert out["days"] == 2, out
        assert "匹配 " in out["searchHit"], out
        assert out["cleared"].startswith("共 "), out
        assert out["scrolls"] >= 1, out                     # 时间跳转瞬时滚到目标并高亮
        assert out["chatWidth"] == "880px", out             # 设置了 CSS 变量
        assert out["chatWidth2"] == "1000px", out           # 拖滑杆即时生效
        assert out["bubble"] == "50%", out
        assert out["gap"] is True, out                      # 时间显示方式可以切换
        assert '"chat":1000' in (out["saved"] or ""), out    # 设为默认值写进 localStorage
        assert '"time":"gap"' in (out["saved"] or ""), out   # 时间显示方式也一起存
        assert '"fmt":"%H:%M:%S %Y-%m-%d %a"' in (out["saved"] or ""), out  # 时间格式也存
        assert out["hidesRevoked"] and out["revokedRows"] == 1 and out["showsRevoked"], out
        assert '"revoked":true' in out["saved"], out
        assert out.get("hideTr") is True, out                # 语音转文字可以关掉
        assert out.get("hlayout") == "h", out                # 悬浮列表可以横排
        assert out.get("htrigger") == "click", out           # 悬浮列表可以改成点击显示
        assert out.get("selfc") == "#123456", out            # 气泡颜色即时生效
        assert '"hlayout":"h"' in (out["saved"] or ""), out
        assert '"htrigger":"click"' in (out["saved"] or ""), out
        assert '"selfc":"#123456"' in (out["saved"] or ""), out
        # 默认时间格式 23:57:34 2026-07-08 Wed；换个编码也能格式化
        assert re.fullmatch(r"\d{2}:\d{2}:\d{2} \d{4}-\d{2}-\d{2} [A-Z][a-z]{2}",
                            out.get("timeDefault") or ""), out
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}",
                            out.get("timeAlt") or ""), out
        # 悬浮菜单选项：默认两个，取消勾选后只剩一个，且写进 localStorage
        assert out.get("hover") == "quote,detail", out
        assert out.get("hoverAfter") == "quote", out
        assert '"quote"' in (out.get("hoverStore") or ""), out
        assert "🥀" in out.get("emojiText", ""), out         # [Wilt] → 🥀

        # ---- 连续模式：按天加载 + 全部记录搜索 + 精准跳转 ----
        day1 = [r for r in recs if r.get("dk") == "20261105"]
        day2 = [r for r in recs if r.get("dk") == "20261106"]
        assert day1 and day2, "测试数据要跨两天"
        cont_shell = wxcore.continuous_head(session, len(recs), "2026-11-09 23:00:00",
                                            "20261105", "20261106", defaults=defaults,
                                            days_count=2)
        cont_chat_js = extract_js(cont_shell, "function buildFwd(card)")
        cont_settings_js = extract_js(cont_shell, "wx_html_prefs_v1")
        cont_emoji_js = extract_js(cont_shell, "WX_APPLY_EMOJI")
        runner2 = os.path.join(work, "run_cont.js")
        payload2 = (
            "var DAY1 = " + json.dumps(day1, ensure_ascii=False) + ";\n"
            "var DAY2 = " + json.dumps(day2, ensure_ascii=False) + ";\n"
            "var DATA = [];\n"
            + CONT_STUBS + "\n" + JS_STUBS + "\n" + CONT_POST + "\n"
            + "var TEXT_NODES = [];\nvar NodeFilter = {SHOW_TEXT: 4};\n"
            + "document.createTreeWalker = function () { return {nextNode: function () { return null; }}; };\n"
            + cont_emoji_js + "\n" + cont_settings_js + "\n" + cont_chat_js + "\n"
            + CONT_CHECKS)
        with open(runner2, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload2)
        r2 = subprocess.run([node, runner2], capture_output=True, text=True, encoding="utf-8",
                            timeout=120)
        print("node(continuous) rc:", r2.returncode, (r2.stderr or "")[:600])
        assert r2.returncode == 0, r2.stderr
        out2 = json.loads(r2.stdout.strip().splitlines()[-1])
        print("连续模式结果:", out2)
        assert out2["daysRendered"] >= 2, out2            # 日期分隔线 + 消息
        assert out2.get("instantOpen") is True, out2      # 点搜索框立刻显示结果框
        assert out2.get("clearedRange") is True, out2     # 叉同时清空关键词和日期
        assert "匹配 1 条" in out2["searchHit"], out2      # 只搜指定日期范围
        assert out2["resultsOn"] is True and out2["resultCount"] == 1, out2
        assert out2["resultsClosed"] is True, out2        # 点结果后关闭悬浮面板
        assert out2["resultsReopen"] is True, out2        # 再点搜索框可重新显示
        assert out2["scrolls"] >= 1, out2                 # 点搜索结果能滚过去
        assert out2["highlighted"] >= 1, out2             # 瞬时跳转后高亮
        assert out2["scrolls2"] >= 2, out2                # 跨天引用也能跳

        print("HTML OK")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

