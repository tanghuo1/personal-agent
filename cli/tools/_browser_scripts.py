"""受控浏览器注入的 JS 脚本模板（``_browser_policy`` 拆分，满足 F9 单文件行数上限）。"""
from __future__ import annotations

from .invisible_chars import js_invisible_char_class

_JS_PAGE_INFO = r"""
(() => {
  const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
  let text = '';
  try {
    text = clean(document.body ? document.body.innerText : document.documentElement.innerText);
  } catch (error) {
    text = '';
  }
  return {
    title: String(document.title || ''),
    url: String(location.href || ''),
    text: text,
    ready: String(document.readyState || ''),
  };
})()
"""

_JS_PAGE_TEXT = r"""
(() => {
  let visible = '';
  let markup = '';
  try { visible = document.body ? document.body.innerText : ''; } catch (error) { visible = ''; }
  try { markup = document.documentElement ? document.documentElement.innerHTML : ''; } catch (error) { markup = ''; }
  return (String(visible) + ' ' + String(markup)).toLowerCase().slice(0, 400000);
})()
"""

_JS_CLICK = r"""
(() => {
  const selector = %s;
  let element;
  try { element = document.querySelector(selector); }
  catch (error) { return {ok: false, reason: 'invalid_selector', detail: String(error)}; }
  if (!element) { return {ok: false, reason: 'not_found'}; }
  if (typeof element.click !== 'function') { return {ok: false, reason: 'not_clickable'}; }
  try { element.scrollIntoView({block: 'center', inline: 'center'}); } catch (error) {}
  // 异步触发：点击可能立即销毁执行上下文（表单导航），先让 CDP 拿到返回值。
  setTimeout(() => { try { element.click(); } catch (error) {} }, 0);
  return {ok: true, tag: String(element.tagName || '').toLowerCase()};
})()
"""

_JS_CLICK_INSPECT_TEMPLATE = r"""
(() => {
  const selector = %s;
  let element;
  try { element = document.querySelector(selector); }
  catch (error) { return {ok: false, reason: 'invalid_selector', detail: String(error)}; }
  if (!element) { return {ok: false, reason: 'not_found'}; }
  const tag = String(element.tagName || '').toLowerCase();
  const isButton = tag === 'button' || tag === 'input';
  const type = isButton ? String(element.type || '').toLowerCase() : '';
  const attr = (name) => (typeof element.getAttribute === 'function' ? element.getAttribute(name) : '');
  const stripZeroWidth = (value) => String(value || '')
    .replace(/__INVISIBLE_CHAR_CLASS__/gu, '');
  // A7：匹配前先做 NFKC 规范化，全角写法（如 Ｓｅｎｄ）还原成半角再判断。
  // 第五轮 A7：去掉零宽/Cf/变体选择符，并去掉两个中文字符之间的空白。
  // 第六轮 A7：两个中文字符之间的「·」「•」「・」与空白一样去掉。
  // 第七轮 A6：不可见字符表统一由 tools.invisible_chars 生成（Cf + 组合符/变体选择符/填充符）。
  // 第八轮 A1：去不可见字符之前不做截断（修 c49a356 先截 2000 字导致的绕过回归）；
  // 原文超过 200000 字 fail closed，直接判需要人工确认、不再规范化。
  const MAX_FIELD_SOURCE_CHARS = 200000;
  let fieldTooLong = false;
  const normalizeField = (value) => {
    const raw = value === undefined || value === null ? '' : String(value);
    if (raw.length > MAX_FIELD_SOURCE_CHARS) {
      fieldTooLong = true;
      return '';
    }
    const stripped = stripZeroWidth(raw);
    const normalized = typeof stripped.normalize === 'function' ? stripped.normalize('NFKC') : stripped;
    const compacted = normalized.replace(
      /([\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF])[\s\u00B7\u2022\u30FB]+(?=[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF])/g,
      '$1'
    );
    return compacted.replace(/\s+/g, ' ').trim().slice(0, 2000);
  };
  // 第七轮 A7：aria-labelledby 指向元素的文字（空格分隔的多个 id 依次拼接）。
  const collectLabelledByText = () => {
    try {
      const rawIds = String(attr('aria-labelledby') || '').trim();
      if (!rawIds || typeof document.getElementById !== 'function') return '';
      const parts = [];
      for (const id of rawIds.split(/\s+/)) {
        if (!id) continue;
        const ref = document.getElementById(id);
        if (!ref) continue;
        const value = typeof ref.innerText === 'string' && ref.innerText !== ''
          ? ref.innerText
          : (typeof ref.textContent === 'string' ? ref.textContent : '');
        if (value) parts.push(value);
      }
      return parts.join(' ');
    } catch (error) { return ''; }
  };
  // 第七轮 A7：元素与其子元素（最多 200 个节点）的 ::before/::after content 字符串
  // （只取引号里的部分，多段拼接，如 "删" "除"）。
  const collectPseudoContent = (root) => {
    if (typeof getComputedStyle !== 'function') return '';
    const pieces = [];
    const queue = [root];
    let index = 0;
    while (index < queue.length && index < 200) {
      const node = queue[index];
      index += 1;
      if (!node) continue;
      const nodeType = node.nodeType;
      if (nodeType === undefined || nodeType === 1) {
        for (const pseudo of ['::before', '::after']) {
          try {
            const style = getComputedStyle(node, pseudo);
            const content = style && typeof style.content === 'string' ? style.content : '';
            if (!content || content === 'none' || content === 'normal') continue;
            const pattern = /"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'/g;
            let found;
            while ((found = pattern.exec(content)) !== null) {
              const piece = found[1] !== undefined ? found[1] : found[2];
              if (piece) pieces.push(piece);
            }
          } catch (error) {}
        }
      }
      try {
        const children = node.childNodes;
        if (children && typeof children.length === 'number') {
          for (let i = 0; i < children.length && queue.length < 200; i += 1) {
            queue.push(children[i]);
          }
        }
      } catch (error) {}
    }
    return pieces.join('');
  };
  // 第七轮 A7：跳过计算样式 font-size 为 0 的子元素与 <rt>、<rp> 后得到的文字。
  const collectVisibleText = (root) => {
    const parts = [];
    const walk = (node) => {
      if (!node) return;
      const nodeType = node.nodeType;
      if (nodeType === 3 || (nodeType === undefined && typeof node.tagName !== 'string')) {
        const value = typeof node.nodeValue === 'string' && node.nodeValue !== ''
          ? node.nodeValue
          : (typeof node.textContent === 'string' ? node.textContent : '');
        if (value) parts.push(value);
        return;
      }
      const nodeTag = String(node.tagName || '').toLowerCase();
      if (nodeTag === 'rt' || nodeTag === 'rp') return;
      if (node !== root && typeof getComputedStyle === 'function') {
        try {
          const style = getComputedStyle(node);
          const fontSize = style && style.fontSize !== undefined ? String(style.fontSize) : '';
          if (fontSize && parseFloat(fontSize) === 0) return;
        } catch (error) {}
      }
      let children = null;
      try { children = node.childNodes; } catch (error) { children = null; }
      if (children && typeof children.length === 'number') {
        for (let i = 0; i < children.length; i += 1) walk(children[i]);
        return;
      }
      const fallback = typeof node.textContent === 'string' ? node.textContent : '';
      if (fallback) parts.push(fallback);
    };
    try { walk(root); } catch (error) { return ''; }
    return parts.join('');
  };
  // 第八轮 A1：跳过视觉上看不见的子元素后的文字
  // （font-size < 1px、opacity 0、visibility hidden、display none、颜色 alpha 0）。
  const isVisuallyHidden = (node) => {
    if (typeof getComputedStyle !== 'function') return false;
    try {
      const style = getComputedStyle(node);
      if (!style) return false;
      if (style.fontSize !== undefined && style.fontSize !== '' && parseFloat(style.fontSize) < 1) return true;
      if (style.opacity !== undefined && style.opacity !== '' && parseFloat(style.opacity) === 0) return true;
      const visibility = style.visibility !== undefined ? String(style.visibility) : '';
      if (visibility === 'hidden' || visibility === 'collapse') return true;
      if (String(style.display || '') === 'none') return true;
      const color = String(style.color || '');
      const alphaMatch = /rgba?\([^,]+,[^,]+,[^,]+,\s*([0-9.]+)\s*\)/i.exec(color);
      if (alphaMatch && parseFloat(alphaMatch[1]) === 0) return true;
      if (/^color\([^)]*\/\s*0\s*\)/i.test(color)) return true;
    } catch (error) {}
    return false;
  };
  const collectNonVisualFilteredText = (root) => {
    const parts = [];
    let visited = 0;
    const walk = (node) => {
      if (!node || visited >= 200) return;
      visited += 1;
      const nodeType = node.nodeType;
      if (nodeType === 3 || (nodeType === undefined && typeof node.tagName !== 'string')) {
        const value = typeof node.nodeValue === 'string' && node.nodeValue !== ''
          ? node.nodeValue
          : (typeof node.textContent === 'string' ? node.textContent : '');
        if (value) parts.push(value);
        return;
      }
      const nodeTag = String(node.tagName || '').toLowerCase();
      if (nodeTag === 'rt' || nodeTag === 'rp') return;
      if (node !== root && isVisuallyHidden(node)) return;
      let children = null;
      try { children = node.childNodes; } catch (error) { children = null; }
      if (children && typeof children.length === 'number') {
        for (let i = 0; i < children.length; i += 1) walk(children[i]);
        return;
      }
      const fallback = typeof node.textContent === 'string' ? node.textContent : '';
      if (fallback) parts.push(fallback);
    };
    try { walk(root); } catch (error) { return ''; }
    return parts.join('');
  };
  // 第八轮 A1：元素自身及子元素（最多 200 个节点）里最多 20 个 <img> 的 alt。
  const collectImgAltText = (root) => {
    const alts = [];
    const queue = [root];
    let index = 0;
    while (index < queue.length && index < 200 && alts.length < 20) {
      const node = queue[index];
      index += 1;
      if (!node) continue;
      try {
        const nodeTag = String(node.tagName || '').toLowerCase();
        if (nodeTag === 'img') {
          const alt = node.getAttribute('alt');
          if (typeof alt === 'string' && alt) alts.push(alt);
          if (alts.length >= 20) break;
        }
        const children = node.childNodes;
        if (children && typeof children.length === 'number') {
          for (let i = 0; i < children.length && queue.length < 200; i += 1) {
            queue.push(children[i]);
          }
        }
      } catch (error) {}
    }
    return alts.join(' ');
  };
  // 第八轮 A1：open shadow root 的 textContent（没有 innerText；含 <style> 文本偏严可接受）。
  const collectShadowText = (root) => {
    try {
      const shadow = root && root.shadowRoot;
      if (!shadow) return '';
      const value = shadow.textContent;
      return typeof value === 'string' ? value : '';
    } catch (error) { return ''; }
  };
  const textFields = [
    element.innerText, element.textContent, element.value, attr('aria-label'), attr('title'),
    collectLabelledByText(), collectPseudoContent(element), collectVisibleText(element),
    collectNonVisualFilteredText(element), collectImgAltText(element), collectShadowText(element)
  ].map((part) => normalizeField(part)).filter((part) => part !== '');
  // 第六轮 A7：五个原有字段各自匹配（各截 2000 字），任一命中即拦，不再拼接后截断；
  // 第七轮 A7：新增 aria-labelledby、伪元素 content、跳过 font-size:0/<rt>/<rp> 的文字三个字段；
  // 第八轮 A1：新增视觉不可见过滤文字、img alt、open shadow textContent 三个字段，超长 fail closed。
  const matchesSubmitLike = (value) => {
    const text = value;
    const submitLike = /(提交|支付|付款|下单|下單|购买|購買|结账|結賬|結帳|结算|立即支付|去支付|确认支付|確認支付|确认下单|確認下單|发送|發送|确认|確認|保存|儲存|确定|確定|发布|發布|發佈|删除|刪除|转账|轉賬|轉帳|submit|\bsend\b|\bconfirm\b|\bsave\b|\bdelete\b|\bpublish\b|\btransfer\b|\bpay\b|purchase|\bbuy\b|\border\b|checkout|place order)/i.test(text);
    return submitLike;
  };
  const matchedField = textFields.find((value) => matchesSubmitLike(value));
  const text = matchedField !== undefined ? matchedField : (textFields[0] || '');
  const submitLike = matchedField !== undefined;
  const isSubmit = isButton && (type === 'submit' || type === 'image');
  let form = null;
  try {
    form = element.form || (typeof element.closest === 'function' ? element.closest('form') : null);
  } catch (error) { form = null; }
  const paymentPattern = /(card|cc-num|cvv|cvc|csc|expir|credit|银行卡|信用卡|卡号|有效期|支付密码|支付|payment)/i;
  let formHasPaymentFields = false;
  if (form && typeof form.querySelectorAll === 'function') {
    const fields = form.querySelectorAll('input, select, textarea');
    for (const field of fields) {
      if (field === element) continue;
      const blob = [
        field.getAttribute('name'), field.getAttribute('id'), field.getAttribute('placeholder'),
        field.getAttribute('autocomplete'), field.getAttribute('aria-label'), field.getAttribute('type')
      ].filter(Boolean).join(' ');
      if (paymentPattern.test(blob)) { formHasPaymentFields = true; break; }
    }
  }
  const needsHuman = Boolean(fieldTooLong || submitLike || (isSubmit && (formHasPaymentFields || !text)));
  const reason = needsHuman
    ? (fieldTooLong ? 'field_too_long' : (submitLike ? 'submit_like_text' : 'submit_with_payment_fields'))
    : '';
  return {
    ok: true,
    tag: tag,
    type: type,
    text: text,
    isSubmit: Boolean(isSubmit),
    formHasPaymentFields: Boolean(formHasPaymentFields),
    needsHuman: needsHuman,
    reason: reason
  };
})()
"""
# 模板仍只保留一个 %s（供 % json.dumps(selector) 填充），不可见字符类在此一次性嵌入。
_JS_CLICK_INSPECT = _JS_CLICK_INSPECT_TEMPLATE.replace(
    "__INVISIBLE_CHAR_CLASS__", js_invisible_char_class()
)

_JS_ELEMENT_TEXT = r"""
(() => {
  const selector = %s;
  let element;
  try { element = document.querySelector(selector); }
  catch (error) { return {ok: false, text: ''}; }
  if (!element) { return {ok: false, text: ''}; }
  const text = String(
    element.innerText || element.textContent || element.value ||
    element.getAttribute('aria-label') || element.getAttribute('title') || ''
  ).replace(/\s+/g, ' ').trim().slice(0, 200);
  return {ok: true, text: text};
})()
"""

_JS_FILL = r"""
(() => {
  const selector = %s;
  const text = %s;
  const allowPassword = %s;
  let element;
  try { element = document.querySelector(selector); }
  catch (error) { return {ok: false, reason: 'invalid_selector', detail: String(error)}; }
  if (!element) { return {ok: false, reason: 'not_found'}; }
  const tag = String(element.tagName || '').toLowerCase();
  const isTextarea = tag === 'textarea';
  const isInput = tag === 'input';
  if (!isInput && !isTextarea) { return {ok: false, reason: 'not_text_input'}; }
  const inputType = isInput ? String(element.type || '').toLowerCase() : '';
  if (inputType === 'password' && !allowPassword) { return {ok: false, reason: 'password_field'}; }
  if (isInput && inputType !== 'password' && !%s.includes(inputType)) { return {ok: false, reason: 'not_text_input'}; }
  if (element.disabled || element.readOnly) { return {ok: false, reason: 'not_editable'}; }
  try { element.focus(); } catch (error) {}
  const prototype = isTextarea ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(prototype, 'value').set;
  setter.call(element, text);
  element.dispatchEvent(new Event('input', {bubbles: true}));
  element.dispatchEvent(new Event('change', {bubbles: true}));
  return {ok: true, tag: tag, type: inputType};
})()
"""
