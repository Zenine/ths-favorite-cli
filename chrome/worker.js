// SPDX-License-Identifier: GPL-3.0-or-later
'use strict';

function isLocal(url) {
  return /^http:\/\/127\.0\.0\.1:[0-9]{4,5}\/ths-readonly$/.test(url);
}

// 动态组的原始选股条件在 attrs 的 question 中，其余属性不回传。
function condition(attrs) {
  try {
    const value = (typeof attrs === 'string' ? JSON.parse(attrs) : attrs)?.question;
    return typeof value === 'string' ? value.trim() : '';
  } catch {
    return '';
  }
}

async function collect(request) {
  async function get(url, credentials = 'include') {
    const response = await request(url, {
      method: 'GET', credentials, redirect: 'error', cache: 'no-store',
      referrerPolicy: 'no-referrer', signal: AbortSignal.timeout(15000)
    });
    if (!response.ok) throw Error('query');
    return response.json();
  }

  const stock = await get('https://t.10jqka.com.cn/newcircle/group/getSelfStockWithMarket/');
  if (stock.errorCode !== 0 || !Array.isArray(stock.result)) throw Error('stocks');
  const raw = await get('https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/group/v1/query?from=sjcg_gphone&types=0%2C1');
  if (raw.status_code !== 0 || !Array.isArray(raw.data?.group_list)) throw Error('groups');
  const rows = raw.data.group_list.map(({id, name, content, num, attrs}) =>
    ({id, name, content, num, question: condition(attrs)}));
  const dynamic = Object.create(null);
  for (const row of rows) {
    if (!String(row.id).startsWith('1_')) continue;
    const params = new URLSearchParams({query: row.question || row.name, num: '1000'});
    try {
      const plate = await get('https://apigate.10jqka.com.cn/d/platform/dynamicplate/stocks/self/v2/select?' + params, 'omit');
      if (plate.status_code !== 0) throw Error('plate');
      dynamic[row.name] = {data: {codes: plate.data.codes.map(({market, code}) => ({market, code}))}};
    } catch {
      // 缺失的动态分组由命令行标记为不完整。
    }
  }
  return {
    stocks: {errorCode: 0, result: stock.result.map(({code, marketid}) => ({code, marketid}))},
    groups: {status_code: 0, data: {ids: raw.data.ids, group_list: rows}},
    dynamic
  };
}

async function run(tab, api, request, code) {
  if (!isLocal(tab.url)) return false;
  const [doc] = await api.scripting.executeScript({
    target: {tabId: tab.id},
    func: () => document.title === '同花顺 · 本机只读接收' && window.top === window &&
      document.querySelector('meta[name="pairing"]')?.content
  });
  if (!doc?.result || !doc.documentId) return false;
  if (!/^[0-9a-f]{32}$/.test(code)) throw Error('pairing');
  const secret = Uint8Array.from(code.match(/../g), x => parseInt(x, 16));
  const endpoint = new TextEncoder().encode(tab.url);
  const digest = await crypto.subtle.digest('SHA-256', new Uint8Array([...secret, ...endpoint]));
  const proof = Array.from(new Uint8Array(digest), v => v.toString(16).padStart(2, '0')).join('');
  if (proof !== doc.result) throw Error('pairing');

  const key = await crypto.subtle.importKey('raw', secret, 'AES-GCM', false, ['encrypt']);
  const packet = await collect(request);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const sealed = await crypto.subtle.encrypt(
    {name: 'AES-GCM', iv, additionalData: endpoint}, key,
    new TextEncoder().encode(JSON.stringify(packet))
  );
  if (sealed.byteLength + iv.length > 4000000) throw Error('size');
  const body = new Uint8Array(iv.length + sealed.byteLength);
  body.set(iv);
  body.set(new Uint8Array(sealed), iv.length);
  const [done] = await api.scripting.executeScript({
    target: {tabId: tab.id, documentIds: [doc.documentId]},
    args: [tab.url, Array.from(body)],
    func: async (expected, bytes) => {
      if (location.href !== expected) return false;
      const res = await fetch(expected, {
        method: 'POST', mode: 'same-origin', credentials: 'omit', redirect: 'error',
        body: new Uint8Array(bytes)
      });
      if (res.ok) document.body.textContent = '已交给本机工具，请在终端查看读取结果。';
      return res.ok;
    }
  });
  if (!done?.result) throw Error('local');
  return true;
}

if (typeof chrome !== 'undefined') {
  document.querySelector('form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = document.querySelector('button');
    const status = document.querySelector('output');
    const input = document.querySelector('input');
    const code = input.value.trim();
    input.value = '';
    button.disabled = true;
    status.textContent = '正在核对接收页，请保持弹窗打开。';
    try {
      const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
      const ok = await run(tab, chrome, fetch, code);
      status.textContent = ok ? '已发送，请查看终端。' : '请打开终端显示的本机地址。';
    } catch (err) {
      status.textContent = err.message === 'pairing' ? '配对失败，未查询自选。' : '读取失败，请检查登录状态和终端。';
    } finally {
      button.disabled = false;
    }
  });
}
if (typeof module !== 'undefined') module.exports = {collect, isLocal, run};
