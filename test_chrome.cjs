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
    {status_code:0,data:{ids:'1_a', group_list:[{id:'1_a',name:'A&x=7',attrs:'{"question":"市盈率<15","other":1}'}]}},
    {status_code:0,data:{codes:[{market:33,code:'002'}]}}]
  const out=await collect(async (url,opts)=>{
    calls.push(url)
    assert.equal(opts.method,'GET')
    assert.equal(opts.redirect,'error')
    // 选股接口不带登录会话
    assert.equal(opts.credentials,url.includes('dynamicplate')?'omit':'include')
    return {ok:true,json:async()=>replies.shift()}
  })
  assert.deepEqual(calls.map(s=>new URL(s).hostname),['t.10jqka.com.cn','ugc.10jqka.com.cn','apigate.10jqka.com.cn'])
  assert.equal(new URL(calls[2]).searchParams.get('query'),'市盈率<15')
  assert.equal(out.groups.data.group_list[0].question,'市盈率<15')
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
  assert.equal(manifest.action.default_popup,'popup.html')
  assert.match(require('node:fs').readFileSync('chrome/popup.html','utf8'), /src="worker.js"/)
})
test('模拟扩展点击与真实 Python 接收端联调', {timeout:10000},async t=>{
  const child=spawn(process.env.PYTHON||'python3',['-B','ths.py','--chrome-auto','--details'])
  t.after(()=>{if (child.exitCode===null) child.kill()})
  const end=once(child,'close')
  let output=''
  child.stdout.on('data',buf=>{output+=buf})
  const [line]=await once(child.stdout,'data')
  const url=line.toString().match(/http:\/\/127\.0\.0\.1:\d+\/ths-readonly/)[0]
  const page=await fetch(url)
  const html=await page.text()
  assert.match(html,/同花顺 · 本机只读接收/)
  const pairing=line.toString().match(/配对码：([a-f0-9]{32})/)[1]
  assert.ok(!html.includes(pairing))
  const proof=html.match(/name="pairing" content="([a-f0-9]{64})"/)[1]
  const plain=await fetch(url,{method:'POST',headers:{Origin:new URL(url).origin},body:'data=%7B%7D'})
  assert.equal(plain.status,400)
  const invalid=await fetch(url,{method:'POST',headers:{Origin:new URL(url).origin},body:new Uint8Array(48)})
  assert.equal(invalid.status,400)
  const bad=await fetch(url,{method:'POST',headers:{Origin:'https://example.org'},body:'data=%7B%7D'})
  assert.equal(bad.status,400)
  const docs={scripting:{executeScript:async({target,args,func})=>{
    if(!args) return [{result:proof,documentId:'test-document'}]
    assert.deepEqual(target.documentIds,['test-document'])
    const vm=require('node:vm')
    const send=vm.runInNewContext('('+func.toString()+')',{
      location:{href:url},document:{body:{}},URLSearchParams,
      fetch:(dest,opts)=>{
        assert.ok(!Buffer.from(opts.body).includes('000001'))
        return fetch(dest,{...opts,headers:{Origin:new URL(url).origin}})
      }
    })
    return [{result:await send(...args)}]
  }}}
  const replies=[{errorCode:0,result:[{code:'000001',marketid:33}]},
    {status_code:0,data:{ids:'0_a,1_b',group_list:[
      {id:'0_a',name:'示例组',content:'000001|,33|',num:1},
      {id:'1_b',name:'动态示例'}]}},
    {status_code:0,data:{codes:[{code:'ABC',market:'17'}]}}]
  await assert.rejects(run({url,id:1},docs,()=>assert.fail('禁止查询'),'0'.repeat(32)),/pairing/)
  await run({url,id:1},docs,async()=>({ok:true,json:async()=>replies.shift()}),pairing)
  assert.equal((await end)[0],0)
  assert.match(output,/返回 2 个分组/)
  assert.match(output,/示例组.*000001/)
  assert.match(output,/动态示例.*ABC/)
})

test('动态组失败时保留其余数据，由命令行标记不完整',async()=>{
  const replies=[{errorCode:0,result:[]},
    {status_code:0,data:{ids:'1_a,1_b',group_list:[{id:'1_a',name:'甲'},{id:'1_b',name:'乙'}]}}]
  const out=await collect(async url=>{
    if(!url.includes('dynamicplate')) return {ok:true,json:async()=>replies.shift()}
    if(new URL(url).searchParams.get('query')==='甲') return {ok:false}
    return {ok:true,json:async()=>({status_code:0,data:{codes:[{code:'1',market:33}]}})}
  })
  assert.deepEqual(Object.keys(out.dynamic),['乙'])
  assert.equal(out.groups.data.group_list.length,2)
})
test('动态组条件被拒绝时不当作空组',async()=>{
  const replies=[{errorCode:0,result:[]},{status_code:0,data:{group_list:[{id:'1_a',name:'甲'}]}},
    {status_code:-100,data:{codes:[]}}]
  const out=await collect(async()=>({ok:true,json:async()=>replies.shift()}))
  assert.deepEqual(Object.keys(out.dynamic),[])
})
test('配对码输入框接受首尾带空格的粘贴',()=>{
  const html=require('node:fs').readFileSync('chrome/popup.html','utf8')
  const input=html.match(/<input[^>]*>/)[0]
  assert.doesNotMatch(input,/maxlength/)
  const pattern=new RegExp('^(?:'+input.match(/pattern="([^"]+)"/)[1]+')$','v')
  const code='0a'.repeat(16)
  for(const text of [code,` ${code}`,`${code} `]) assert.ok(pattern.test(text))
  for(const text of [code.slice(1),code+'0','g'.repeat(32)]) assert.ok(!pattern.test(text))
})
test('弹窗提交后清空配对码并给出可读提示',async()=>{
  const vm=require('node:vm')
  const source=require('node:fs').readFileSync('chrome/worker.js','utf8')
  const code='0'.repeat(32)
  const local='http://127.0.0.1:56789/ths-readonly'
  const cases=[
    ['https://example.com/',[],/请打开终端显示的本机地址/],
    [local,[{result:'f'.repeat(64),documentId:'d'}],/配对失败，未查询自选/],
    [local,null,/读取失败/]
  ]
  for(const [url,doc,expected] of cases){
    const nodes={button:{},output:{},input:{value:` ${code} `},
      form:{addEventListener:(name,fn)=>{assert.equal(name,'submit');nodes.submit=fn}}}
    vm.runInNewContext(source,{
      document:{querySelector:name=>nodes[name]},crypto,TextEncoder,Uint8Array,
      fetch:()=>assert.fail('配对成功前禁止查询'),
      chrome:{tabs:{query:async()=>[{id:1,url}]},
        scripting:{executeScript:async()=>{if(!doc) throw Error('denied');return doc}}}
    })
    const done=nodes.submit({preventDefault(){}})
    assert.equal(nodes.input.value,'')
    assert.equal(nodes.button.disabled,true)
    await done
    assert.equal(nodes.button.disabled,false)
    assert.match(nodes.output.textContent,expected)
  }
})
