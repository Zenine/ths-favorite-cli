const test = require('node:test')
const assert = require('node:assert/strict')
const {collect, isLocal} = require('./chrome/worker.js')
test('只允许本机专用入口', () => {
  assert.ok(isLocal('http://127.0.0.1:12345/ths-readonly'))
  for(const url of ['http://127.0.0.1.evil:12345/ths-readonly','https://evil.test',
    'http://127.0.0.1:12345/', 'http://127.0.0.1:12345/ths-readonly?url=test'])
    assert.ok(!isLocal(url))
})
test('只读请求、固定地址、动态组名编码和字段过滤',async () => {
  const calls=[]
  const replies=[{errorCode:0,result:[{code:'001',marketid:17,extra:123}]},
    {status_code:0,data:{ids:'1_a', group_list:[{id:'1_a',name:'A&x=7',attrs:'ignore'}]}},
    {data:{codes:[{market:33,code:'002'}]}}]
  const out=await collect(async (url,opts)=>{
    calls.push(url)
    assert.equal(opts.method,'GET')
    assert.equal(opts.redirect,'error')
    assert.equal(opts.credentials,'include')
    return {ok:true,json:async()=>replies.shift()}
  })
  assert.deepEqual(calls.map(s=>new URL(s).hostname),['t.10jqka.com.cn','ugc.10jqka.com.cn','apigate.10jqka.com.cn'])
  assert.equal(new URL(calls[2]).searchParams.get('query'),'A&x=7')
  assert.equal(out.stocks.result[0].extra,undefined)
  assert.equal(out.groups.data.group_list[0].attrs,undefined)
  assert.equal(out.dynamic['A&x=7'].data.codes[0].code,'002')
})
test('拒绝登录错误和重定向',async()=>{
  await assert.rejects(collect(async()=>({ok:false})))
  await assert.rejects(collect(async()=>({ok:true,json:async()=>({errorCode:401})})))
})
const {run}=require('./chrome/worker.js')
const {spawn}=require('node:child_process')
const {once}=require('node:events')
test('扩展不接受非本机网页或未知文档', async()=>{
  const fail=()=>assert.fail('禁止请求')
  await run({id:2,url:'https://example.com'}, {}, fail)
  await run({id:2,url:'http://127.0.0.1:56789/ths-readonly'},
    {scripting:{executeScript:async()=>[{result:false}]}}, fail)
})
test('仅允许指定域和必要权限',()=>{
  const manifest=require('./chrome/manifest.json')
  assert.deepEqual(manifest.permissions,['activeTab','scripting'])
  assert.deepEqual(manifest.host_permissions,['https://t.10jqka.com.cn/*',
    'https://ugc.10jqka.com.cn/*','https://apigate.10jqka.com.cn/*'])
  assert.equal(manifest.content_scripts,undefined)
})
test('模拟扩展点击与真实 Python 接收端联调', {timeout:10000},async t=>{
  const child=spawn('python3',['-B','ths.py','--chrome-auto','--details'])
  t.after(()=>{if (child.exitCode===null) child.kill()})
  const end=once(child,'close')
  let output=''
  child.stdout.on('data',buf=>{output+=buf})
  const [line]=await once(child.stdout,'data')
  const url=line.toString().match(/http:\/\/127\.0\.0\.1:\d+\/ths-readonly/)[0]
  const page=await fetch(url)
  assert.match(await page.text(),/同花顺 · 本机只读接收/)
  const bad=await fetch(url,{method:'POST',headers:{Origin:'https://example.org'},body:'data=%7B%7D'})
  assert.equal(bad.status,400)
  const docs={scripting:{executeScript:async({target,args,func})=>{
    if(!args) return [{result:true,documentId:'test-document'}]
    assert.deepEqual(target.documentIds,['test-document'])
    const vm=require('node:vm')
    const send=vm.runInNewContext('('+func.toString()+')',{
      location:{href:url},document:{body:{}},URLSearchParams,
      fetch:(dest,opts)=>fetch(dest,{...opts,headers:{Origin:new URL(url).origin}})
    })
    return [{result:await send(...args)}]
  }}}
  const replies=[{errorCode:0,result:[{code:'000001',marketid:33}]},
    {status_code:0,data:{ids:'0_a,1_b',group_list:[
      {id:'0_a',name:'示例组',content:'000001|,33|',num:1},
      {id:'1_b',name:'动态示例'}]}},
    {data:{codes:[{code:'ABC',market:'17'}]}}]
  await run({url,id:1},docs,async()=>({ok:true,json:async()=>replies.shift()}))
  assert.equal((await end)[0],0)
  assert.match(output,/返回 2 个分组/)
  assert.match(output,/示例组.*000001/)
  assert.match(output,/动态示例.*ABC/)
})
