/* Offline DOM/MT5 mocks only. These tests never contact a running terminal. */
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');

const html=fs.readFileSync(path.join(__dirname,'..','index.html'),'utf8');
const inline=html.match(/<script>([\s\S]*?)<\/script>/)[1];
const source=inline.slice(0,inline.lastIndexOf('(async()=>{'));
const ID='a'.repeat(64),OTHER='b'.repeat(64);
function deferred(){let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}}
function harness(seed={}){
  const elements=new Map(),storage=new Map(Object.entries(seed)),requests=[],chartData=[];
  let chartClick,fetcher=async()=>{throw Error('Unexpected mock request')},now=100000,uuid=0;
  function element(id){if(!elements.has(id))elements.set(id,{id,_value:'',get value(){return this._value},set value(v){this._value=String(v)},textContent:'',innerHTML:'',hidden:false,disabled:false,checked:true,style:{},dataset:{},events:{},className:'',tagName:'DIV',
    classList:{toggle(){},add(){},remove(){}},addEventListener(type,fn){this.events[type]=fn},contains(){return false},getBoundingClientRect(){return {left:0,top:0,width:800}},click(){this.onclick?.()}});return elements.get(id)}
  element('o-kind').value='market';element('o-vol').value='0.01';
  const candle={setData(data){chartData.push(data)},applyOptions(){},update(){},createPriceLine(){return {applyOptions(){}}},removePriceLine(){},coordinateToPrice(y){return y},priceToCoordinate(y){return y}};
  const chart={addCandlestickSeries(){return candle},timeScale(){return {scrollToRealTime(){}}},priceScale(){return {width(){return 0}}},applyOptions(){},subscribeClick(fn){chartClick=fn}};
  class Clock extends Date{static now(){return now}}
  const context=vm.createContext({Date:Clock,AbortController,console,JSON,Math,Number,String,Array,Object,RegExp,Error,Promise,encodeURIComponent,
    crypto:{randomUUID(){return `00000000-0000-4000-8000-${String(++uuid).padStart(12,'0')}`}},
    localStorage:{getItem(k){return storage.get(k)??null},setItem(k,v){storage.set(k,v)},removeItem(k){storage.delete(k)}},
    document:{getElementById:element,querySelectorAll(){return []},querySelector(){return null},addEventListener(){},activeElement:null,hidden:false},
    window:{addEventListener(){}},LightweightCharts:{createChart(){return chart},CrosshairMode:{Normal:0}},
    setTimeout(){return 1},clearTimeout(){},setInterval(){},confirm(){return true},
    async fetch(url,opt={}){requests.push({url,opt});return fetcher(url,opt)}});
  vm.runInContext(source,context,{filename:'index.html'});
  const run=code=>vm.runInContext(code,context);
  function ready(){run(`Object.assign(st,{sym:'EURUSD',acct:{identity:'${ID}',type:'demo',balance:1000},status:{connected:true,trading_ready:true,capabilities:{market:true,pending:true,modify:true,close:true,delete:true,risk_sizing:true,magic:false},execution:{pending:[],blocked:false}},statusAt:Date.now(),quoteAt:Date.now(),openAt:Date.now(),open:{account_identity:'${ID}',positions:[],orders:[]},quote:{symbol:'EURUSD',bid:100,ask:102,quote_fresh:true},spec:{symbol:'EURUSD',point:1,digits:2},size:'fixed'})`)}
  return {run,element,requests,storage,chartData,click:p=>chartClick(p),ready,setNow:v=>{now=v},fetch(fn){fetcher=fn},response(data,status=200){if(data&&typeof data==='object'&&!Array.isArray(data)&&!data.account_identity)data={account_identity:ID,...data};return {ok:status<400,status,json:async()=>data}}};
}

test('inline application script compiles without network or new libraries',()=>{new vm.Script(inline);assert.match(html,/src="\/assets\/lightweight-charts.js"/)});
test('tickets preserve 64-bit decimal strings and reject unsafe numeric values',()=>{
  const h=harness();assert.equal(h.run('exactTicket("18446744073709551614")'),'18446744073709551614');
  assert.equal(h.run('exactTicket(9007199254740992)'), '');assert.equal(h.run('exactTicket(123)'), '123');
  assert.equal(h.run('exactTicket("1e6")'),'');
});
test('missing direction and profit remain unknown rather than SELL or zero',async()=>{
  const h=harness();h.ready();assert.equal(h.run('sideOf({type:"unknown"})'),'unknown');
  h.run('st.open.positions=[{ticket:"10",symbol:"EURUSD",type:"unknown",profit:null}];renderTab()');
  assert.match(h.element('tabbody').innerHTML,/>unknown<\/td>/);assert.doesNotMatch(h.element('tabbody').innerHTML,/>0\.00<\/td>/);
});
test('late quote from former symbol cannot overwrite selected symbol or spec',async()=>{
  const h=harness(),a=deferred(),b=deferred();h.ready();h.fetch(url=>url.endsWith('EURUSD')?a.promise:b.promise);
  const first=h.run('loadQuote()');h.run('st.sym="XAUUSD"');const second=h.run('loadQuote()');
  b.resolve(h.response({symbol:'XAUUSD',bid:2000,ask:2001,point:.01,digits:2,quote_fresh:true}));await second;
  a.resolve(h.response({symbol:'EURUSD',bid:1,ask:2,point:.00001,digits:5,quote_fresh:true}));await first;
  assert.equal(h.run('st.spec.symbol'),'XAUUSD');assert.equal(h.element('q-ask').textContent,'2001.00');
});
test('quote failure invalidates cached quote and account/quote age blocks trading',async()=>{
  const h=harness();h.ready();assert.equal(h.run('blockedReason()'),'');
  h.setNow(106001);assert.match(h.run('blockedReason()'),/ราคา/);
  h.setNow(113001);assert.match(h.run('blockedReason()'),/บัญชี/);
  h.fetch(async()=>{throw Error('offline')});await h.run('loadQuote()');assert.equal(h.run('st.quote'),null);
  assert.equal(h.element('q-ask').textContent,'-');assert.match(h.run('blockedReason()'),/บัญชี/);
});
test('chart points picker requires side and references ASK for buy, BID for sell',()=>{
  const h=harness();h.ready();h.run('st.mode="points";st.pick="o-sl"');h.click({point:{y:92}});
  assert.equal(h.element('o-sl').value,'');assert.match(h.element('o-msg').textContent,/เลือกฝั่ง/);
  h.run('st.draftSide="buy"');h.click({point:{y:92}});assert.equal(h.element('o-sl').value,'10');
  h.run('st.draftSide="sell";st.pick="o-sl"');h.click({point:{y:110}});assert.equal(h.element('o-sl').value,'10');
  h.run('st.pick="o-sl"');h.click({point:{y:90}});assert.equal(h.run('st.pick'),'o-sl');assert.match(h.element('o-msg').textContent,/ผิดด้าน/);
});
test('late risk preview cannot replace preview for changed SL or side',async()=>{
  const h=harness(),a=deferred(),b=deferred();h.ready();h.run('st.size="pct";st.draftSide="buy"');h.element('o-risk').value='1';h.element('o-sl').value='90';
  let calls=0;h.fetch(()=>++calls===1?a.promise:b.promise);
  const first=h.run('updateSize()');h.element('o-sl').value='80';const second=h.run('updateSize()');
  b.resolve(h.response({volume:.02,loss_at_sl:10,currency:'USD',risk_money:10,rate:1}));await second;
  a.resolve(h.response({volume:9,loss_at_sl:10,currency:'USD',risk_money:10,rate:1}));await first;
  assert.equal(h.run('st.sized.buy.volume'),.02);assert.doesNotMatch(h.element('risk-out').innerHTML,/>9 lot/);
  h.run('st.quote.ask=103');assert.equal(h.run('sizing("buy",levels("buy"))'),null);
});
test('initial empty chart retries automatically with bounded backoff then permits manual retry',async()=>{
  const h=harness();h.ready();h.fetch(async()=>h.response({bars:[]}));
  await h.run('loadChart(true)');assert.equal(h.requests.length,1);
  await h.run('loadChart(false)');assert.equal(h.requests.length,1);
  for(let i=0;i<4;i++){h.setNow(200000+i*100000);await h.run('loadChart(false)')}
  assert.equal(h.requests.length,5);h.setNow(999999);await h.run('loadChart(false)');assert.equal(h.requests.length,5);
  h.fetch(async()=>h.response({bars:[{time:123,open:1,high:2,low:1,close:2}]}));await h.run('loadChart(true)');assert.equal(h.run('st.lastBar'),123);assert.equal(h.run('st.chartFailures'),0);
});
test('one in-flight intent is persisted before POST, blocks duplicate click, and timeout only reconciles by GET',async()=>{
  const h=harness(),pending=deferred();h.ready();
  h.fetch((url,opt)=>{if(opt.method==='POST'){assert.ok(h.storage.get('mcp-terminal.pending-intent.v1'));return pending.promise}return Promise.reject(Error('read unavailable'))});
  const first=h.run(`submitMutation('/api/order/market',{symbol:'EURUSD',side:'buy',volume:.01},'${ID}')`);
  await h.run(`submitMutation('/api/order/market',{symbol:'EURUSD',side:'buy',volume:.01},'${ID}')`);
  assert.equal(h.requests.filter(r=>r.opt.method==='POST').length,1);
  const id=h.run('st.intent.request_id');pending.reject(Error('response timeout'));await first;
  assert.equal(h.run('st.intent.request_id'),id);
  h.fetch(async(url,opt)=>{assert.notEqual(opt.method,'POST');return h.response({request_id:id,execution_state:'filled',verified:true,ticket:'18446744073709551614'})});
  await h.run('refreshExecution()');assert.equal(h.run('st.intent'),null);assert.match(h.element('o-msg').textContent,/18446744073709551614/);
  assert.equal(h.requests.filter(r=>r.opt.method==='POST').length,1);
});
test('reloading uncertain intent preserves request id and reconciles without POST',async()=>{
  const id='ui-original-request',h=harness({'mcp-terminal.pending-intent.v1':JSON.stringify({request_id:id,expected_account:ID,path:'/api/order/market'})});h.ready();
  assert.equal(h.run('st.intent.request_id'),id);h.fetch(async(url,opt)=>{assert.equal(url,'/api/execution/'+id);assert.notEqual(opt.method,'POST');return h.response({request_id:id,execution_state:'submitting',verified:false})});
  await h.run('refreshExecution()');assert.equal(h.run('st.intent.request_id'),id);assert.match(h.element('o-msg').textContent,/ห้ามส่งซ้ำ/);
});
test('accepted or unverified receipt never claims fill or unlocks intent',()=>{
  const h=harness();h.ready();h.run(`persistIntent({request_id:'ui-one-intent',expected_account:'${ID}'})`);
  for(const state of ['accepted','submitting','unknown','placed','partial']){h.run(`applyReceipt({request_id:'ui-one-intent',execution_state:'${state}',verified:false,ok:true})`);assert.notEqual(h.run('st.intent'),null);assert.match(h.element('o-msg').textContent,/ยังไม่ยืนยัน/)}
  h.run("applyReceipt({request_id:'ui-other-intent',execution_state:'filled',verified:true})");assert.notEqual(h.run('st.intent'),null);
});
test('explicit pre-dispatch rejection resolves intent; generic HTTP error does not',async()=>{
  const h=harness();h.ready();h.fetch(async(url,opt)=>{
    if(opt.method==='POST'){const body=JSON.parse(opt.body);return h.response({detail:{request_id:body.request_id,dispatched:false,execution_state:'rejected',verified:true}},422)}
    throw Error('read unavailable');
  });await h.run(`submitMutation('/api/order/market',{symbol:'EURUSD',side:'buy'},'${ID}')`);assert.equal(h.run('st.intent'),null);
  const g=harness();g.ready();g.fetch(async()=>g.response({detail:'rejected by proxy'},403));await g.run(`submitMutation('/api/order/market',{symbol:'EURUSD',side:'buy'},'${ID}')`);assert.ok(g.run('st.intent'));
});
test('account change after confirmation prevents dispatch and stale open response is discarded',async()=>{
  const h=harness(),read=deferred();h.ready();await h.run(`submitMutation('/api/order/market',{symbol:'EURUSD'},'${OTHER}')`);assert.equal(h.requests.length,0);
  h.fetch(()=>read.promise);const promise=h.run('refreshOpen()');h.run(`st.acct.identity='${OTHER}';st.accountRevision++`);
  read.resolve(h.response({account_identity:ID,positions:[{ticket:'5'}],orders:[]}));await promise;assert.equal(h.run('st.open.positions.length'),0);
});
test('late history response cannot overwrite current positions tab',async()=>{
  const h=harness(),read=deferred();h.ready();h.fetch(()=>read.promise);h.run('st.tab="hist"');const promise=h.run('renderTab(true)');
  h.run('st.tab="pos";renderTab()');read.resolve(h.response({positions:[{ticket:'9',symbol:'OLD',profit:1}]}));await promise;
  assert.doesNotMatch(h.element('tabbody').innerHTML,/OLD/);
});
test('cross-account quote and execution evidence stay blocked',async()=>{
  const h=harness();h.ready();h.fetch(async()=>h.response({account_identity:OTHER,symbol:'EURUSD',bid:100,ask:102,quote_fresh:true}));
  await h.run('loadQuote()');assert.equal(h.run('st.quote'),null);assert.match(h.element('q-spread').textContent,/บัญชี/);
  h.run(`persistIntent({request_id:'ui-original-intent',expected_account:'${ID}'})`);
  h.run(`applyReceipt({request_id:'ui-original-intent',account_identity:'${OTHER}',execution_state:'filled',verified:true})`);
  assert.ok(h.run('st.intent'));assert.match(h.element('o-msg').textContent,/ไม่ตรงกับบัญชี/);
});
test('unavailable durable browser storage prevents dispatch',async()=>{
  const h=harness();h.ready();h.run('localStorage.setItem=()=>{throw Error("storage full")}');
  await h.run(`submitMutation('/api/order/market',{symbol:'EURUSD'},'${ID}')`);
  assert.equal(h.requests.length,0);assert.match(h.element('o-msg').textContent,/storage full/);
});
test('top-level validation error needs matching request id and explicit no-dispatch evidence',async()=>{
  const h=harness();h.ready();h.fetch(async(url,opt)=>{
    if(opt.method==='POST'){const {request_id}=JSON.parse(opt.body);return h.response({detail:'bad volume',request_id,execution_state:'rejected',verified:true,dispatched:false},422)}
    throw Error('offline');
  });await h.run(`submitMutation('/api/order/market',{symbol:'EURUSD'},'${ID}')`);assert.equal(h.run('st.intent'),null);
});
test('history displays unknown costs as unknown and net only when evidenced',async()=>{
  const h=harness();h.ready();h.run('st.tab="hist"');h.fetch(async()=>h.response({positions:[{symbol:'EURUSD',ticket:'9',profit:5,commission:null,swap:null,fee:null,net_profit:999,net_profit_verified:false}]}));
  await h.run('renderTab(true)');assert.match(h.element('tabbody').innerHTML,/<th>Commission<\/th>/);assert.doesNotMatch(h.element('tabbody').innerHTML,/999/);assert.match(h.element('tabbody').innerHTML,/<td>-<\/td><td>-<\/td><td>-<\/td><td>-<\/td>/);
});
test('concurrent-tab blocked intent adopts only the original undispatched blocker and reconciles GET',async()=>{
  const h=harness();h.ready();h.fetch(async(url,opt)=>{
    if(opt.method==='POST'){const {request_id}=JSON.parse(opt.body);return h.response({request_id,execution_state:'unknown',verified:false,dispatched:false,blocking_request_id:'ui-original-tab'},409)}
    throw Error('read unavailable');
  });await h.run(`submitMutation('/api/order/market',{symbol:'EURUSD'},'${ID}')`);
  assert.equal(h.run('st.intent.request_id'),'ui-original-tab');
  h.fetch(async(url,opt)=>{assert.equal(url,'/api/execution/ui-original-tab');assert.notEqual(opt.method,'POST');return h.response({request_id:'ui-original-tab',verified:true,execution_state:'completed'})});
  await h.run('refreshExecution()');assert.equal(h.run('st.intent'),null);assert.equal(h.requests.filter(x=>x.opt.method==='POST').length,1);
});
