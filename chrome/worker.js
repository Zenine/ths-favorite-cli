// SPDX-License-Identifier: GPL-3.0-or-later
'use strict';

function isLocal(url) {
  return /^http:\/\/127\.0\.0\.1:[0-9]{4,5}\/ths-readonly$/.test(url);
}

async function collect(request) {
  async function get(url) {
    const response = await request(url, {
      method: 'GET', credentials: 'include', redirect: 'error', cache: 'no-store',
      referrerPolicy: 'no-referrer', signal: AbortSignal.timeout(15000)
    });
    if (!response.ok) throw Error('query');
    return response.json();
  }

  const stock = await get('https://t.10jqka.com.cn/newcircle/group/getSelfStockWithMarket/');
  if (stock.errorCode !== 0 || !Array.isArray(stock.result)) throw Error('stocks');
  const raw = await get('https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/group/v1/query?from=sjcg_gphone&types=0%2C1');
  if (raw.status_code !== 0 || !Array.isArray(raw.data?.group_list)) throw Error('groups');
  const rows = raw.data.group_list.map(({id, name, content, num}) => ({id, name, content, num}));
  const dynamic = Object.create(null);
  for (const row of rows) {
    if (!String(row.id).startsWith('1_')) continue;
    const params = new URLSearchParams({query: row.name, num: '1000'});
    try {
      const plate = await get('https://apigate.10jqka.com.cn/d/platform/dynamicplate/stocks/self/v2/select?' + params);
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

async function run(tab, api, request) {
  if (!isLocal(tab.url)) return;
  const [doc] = await api.scripting.executeScript({
    target: {tabId: tab.id},
    func: () => document.title === '同花顺 · 本机只读接收' && window.top === window
  });
  if (!doc?.result || !doc.documentId) return;
  const packet = await collect(request);
  const [done] = await api.scripting.executeScript({
    target: {tabId: tab.id, documentIds: [doc.documentId]},
    args: [tab.url, packet],
    func: async (expected, data) => {
      if (location.href !== expected) return false;
      const res = await fetch(expected, {
        method: 'POST', mode: 'same-origin', credentials: 'omit', redirect: 'error',
        body: new URLSearchParams({data: JSON.stringify(data)})
      });
      if (res.ok) document.body.textContent = '已交给本机工具，请在终端查看读取结果。';
      return res.ok;
    }
  });
  if (!done?.result) throw Error('local');
}

if (typeof chrome !== 'undefined') {
  chrome.action.onClicked.addListener(async tab => {
    const badge = text => chrome.action.setBadgeText({tabId: tab.id, text});
    try {
      if (!isLocal(tab.url)) return await badge('本机');
      await badge('…');
      await run(tab, chrome, fetch);
      await badge('');
    } catch {
      await badge('失败');
    }
  });
}
if (typeof module !== 'undefined') module.exports = {collect, isLocal, run};
