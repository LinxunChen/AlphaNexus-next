'use strict';
async function startFactorLibrary(){
const scope = new URLSearchParams(location.search).get('scope') === 'baseline' ? 'baseline' : 'daily';
const archive = scope === 'baseline';
const response=await fetch('/api/factor-library?view=catalog&scope='+scope);
if(!response.ok)throw new Error('无法读取目录');
const payload=await response.json();
if(!payload.version){document.querySelector('.date').textContent='无已发布版本';document.getElementById('app').textContent='该时点尚无已发布目录。';return;}
const dateLine = document.querySelector('.date');
const period = archive ? '12 月 4 日历史盘点' : payload.production.period;
const versions = document.createElement('details');
const periodLabel = document.createElement('summary');
periodLabel.textContent = period;
versions.append(periodLabel, archive ? '盘点目录 '+payload.version :
 'L1 目录 '+payload.version+' · 评分时目录 '+payload.production.versions.join('、'));
const switchView = document.createElement('a');
switchView.href = archive ? '/factor-library' : '/factor-library?scope=baseline';
switchView.textContent = archive ? '最近交易日' : '历史盘点';
dateLine.replaceChildren(versions, document.createTextNode(' · '), switchView);
const {levels,groups,market}=payload, app=document.getElementById('app'), keys=['L1','L2','L3'];
const titles={L1:'研究展示层',L2:'评分层',L3:'线上生产层'};
const facts={L1:'本版盘点的研究与展示字段。同一标的的同名字段可展开查看历史版本和样本。',L2:'同一标的内相同的读数只数一次，按注明的来源、窗口和时间用于评分。',L3:archive?'12 月 4 日两类评分的实取字段。':'各市场最近收盘交易日，量化原分和 AI 原始回复对应的实取字段。'};
const rid=Object.fromEntries(keys.flatMap(l=>levels[l].map(i=>[l+'|'+i.id,i])));
const qualify=(i,u)=>payload.qualified_uses?.[i.id]?.[u]===true;
function useGate(item, use) {
 return payload.qualification_states?.[item.id]?.[use] || (qualify(item,use) ? '已达 L2' : '待补 L2 证据');
}
function gateText(item) {
 const states = item.uses.map(use => useGate(item,use));
 return ['资格外实用','资格证据不足','待补 L2 证据'].find(state => states.includes(state)) || '已达 L2';
}
const gIndex=new Map(groups.map(g=>[g.id,g]));
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const txt=(v,f='')=>Array.isArray(v)?v.filter(Boolean).join('、'):(typeof v==='object'?(v?Object.values(v).map(x=>txt(x)).filter(Boolean).join(' · '):f):String(v??f));
const arr=v=>Array.isArray(v)?v:v?[v]:[], unique=v=>[...new Set(v.filter(Boolean))], ters=(s,n)=>s.length>n?s.slice(0,n)+'…':s;
const clean=s=>String(s??'').replaceAll('映射','登记').replaceAll('路由','评分版本');
const fmt=s=>esc(clean(txt(s)));const idList=i=>arr(i.fields).map(String);
const path=(screen,opts={})=>{const p=new URLSearchParams();for(const [k,v] of Object.entries(opts))if(v!==undefined&&v!==null&&v!==''&&v!=='全部')p.set(k,v);return '#'+screen+(p.size?'?'+p:'')};
const link=(url,name,cls='')=>'<a class="'+esc(cls)+'" href="'+esc(url)+'">'+esc(name)+'</a>';
const badge=l=>'<span class="level '+l.toLowerCase()+'">'+l+'</span>';
const pills=list=>list.map(a=>'<span class="token">'+fmt(a)+'</span>').join(' ');
const ui={screen:'',p:{}};let lastScreen='',delay;
function read(){const [base,params='']=location.hash.slice(1).split('?');return {screen:base||'home',p:Object.fromEntries(new URLSearchParams(params))}}
function go(screen,p={},replace=false,focus=false){const h=path(screen,p);if(replace){history.replaceState(null,'',h);render(false,focus)}else if(location.hash===h)render();else {history.pushState(null,'',h);render()}}
function namedSelect(id,label,data,selected){
 return '<label>'+label+' <select class="filtersmall" id="'+id+'"><option value="">全部</option>'+data.map(s=>'<option '+(s===selected?'selected ':'')+'value="'+esc(s)+'">'+fmt(s)+'</option>').join('')+'</select></label>';
}
const cleanParams=(p,qs)=>Object.fromEntries(Object.entries(p).filter(([key])=>qs.includes(key)));
const listParams=p=>cleanParams(p,['l','q','asset','cat','src','page','g','use','gate','state','t','sub']);
const fieldLink=(l,i,p={})=>path('field',{...listParams(p),l,id:i.id});
function associations(i){return (payload.links?.[i.id]||[]).map(id=>gIndex.get(id)).filter(Boolean)}
function paginate(rows,p,size=16){const pages=Math.max(1,Math.ceil(rows.length/size)),n=Math.min(pages,Math.max(1,parseInt(p)||1));return {items:rows.slice((n-1)*size,n*size),n,pages}}
function pager(res,len){return '<div class="pager"><span>共 '+len.toLocaleString('en-US')+' 项</span><div><button class="button" id="prev" '+(res.n<=1?'disabled':'')+'>上一页</button><span>'+res.n+' / '+res.pages+'</span><button class="button" id="next" '+(res.n>=res.pages?'disabled':'')+'>下一页</button></div></div>'}
function navPage(n){const p=ui.p;go(ui.screen,{...p,page:n})}
const indexes={};
function dt(k,v){return v?'<dt>'+esc(k)+'</dt><dd>'+fmt(v)+'</dd>':''}
function sourceList(p){
 const cards=groups.filter(g=>(!p.kind||g.kind===p.kind)&&(!p.q||[g.title,g.kind,g.asset,g.definition,...arr(g.sources).map(s=>s.name)].join(' ').toLowerCase().includes(p.q.toLowerCase())));
 return '<section class="panel"><div class="panhead"><div><h2>来源对照</h2><p class="lead">同一特征可以有多个取数渠道。逐组查看它们是否量的是同一个数，以及什么情况下可以换用。</p></div><span class="pill">已核 '+groups.length+' 组</span></div><div class="tools"><label>查找 <input type="search" id="q" placeholder="指标或数据来源" value="'+esc(p.q||'')+'"></label>'+namedSelect('kind','关系',unique(groups.map(g=>g.kind)),p.kind)+'<button class="button toolbarEnd" id="reset">重置</button></div><div class="grid block">'+cards.map(g=>'<a class="panel srccard" href="'+esc(path('group',{id:g.id}))+'"><h4>'+fmt(g.title)+'</h4><span class="small">'+fmt(arr(g.sources).map(s=>s.name))+'</span><span class="action">'+fmt(g.kind)+' →</span></a>').join('')+(!cards.length?'<div class="empty">没有符合条件的来源对照。</div>':'')+'</div><div class="barfoot">'+link('#registry','查看全部 '+payload.registry.length+' 项来源用途登记 →')+'　　'+link('#pairs','查看 11 月归档的 38 项字段对照 →')+'</div></section>';
}
function groupView(p){
 const g=gIndex.get(p.id);if(!g)return fail();const b=/^#field\?/.test(p.back||'')?p.back:'#sources';
 const counts=keys.map(l=>[l,levels[l].filter(i=>associations(i).some(z=>z.id===g.id)).length]).filter(x=>x[1]);
 return '<div class="stack"><section class="panel"><div class="block">'+link(b,b==='#sources'?'← 全部来源对照':'← 返回特征','back')+'<div class="chips"><span class="rel">'+fmt(g.kind)+'</span><span class="small">'+fmt(g.asset)+'</span></div><h2 style="margin-top:8px">'+fmt(g.title)+'</h2><p class="lead">'+fmt(g.definition)+'</p></div><div class="tablewrap"><table><colgroup><col style="width:24%"><col style="width:24%"><col></colgroup><thead><tr><th>数据来源</th><th>来源角色</th><th>口径与限制</th></tr></thead><tbody>'+arr(g.sources).map(s=>'<tr><td><b>'+fmt(s.name)+'</b></td><td>'+fmt(s.role)+'</td><td>'+fmt(s.scope)+'</td></tr>').join('')+'</tbody></table></div><div class="block"><h3>什么时候可以换用</h3><div class="aside-note">'+fmt(g.policy)+'</div><dl class="defs">'+dt('核对依据',g.checks)+dt('资料日期',g.asOf||g.date||payload.basis)+'</dl></div></section><section class="panel"><div class="block"><h3>涉及哪些特征</h3><div id="related" class="chips">'+(counts.length?counts.map(([l,n])=>link(path('list',{l,g:g.id}),l+' '+titles[l]+' · '+n+' 项 →')).join(''):'<span class="small">本组描述供数能力或来源边界，当前目录没有可直接对应的字段。</span>')+'</div></div><details class="fold"><summary>查看项目依据</summary><ul class="nodot ref">'+arr(g.evidence).map(e=>'<li>'+fmt(e)+'</li>').join('')+'</ul></details></section></div>';
}
function fail(){return '<div class="panel block"><h3>没有找到这条记录</h3>'+link('#home','返回三层总览','action')+'</div>'}
function render(scroll=true,focus=false){
 const {screen,p}=read();ui.screen=screen;ui.p=p;let out;
 if(screen==='field'){
   const selected=rid[p.l+'|'+p.id];
   if(selected && !selected.variants){
     const hash=location.hash;
     app.textContent='正在读取字段版本…';
     fetch('/api/factor-library?'+new URLSearchParams({view:'field',tier:p.l,id:p.id,version:payload.version,scope,projection:payload.projection_id}))
       .then(r=>{if(!r.ok)throw new Error();return r.json()})
       .then(record=>{selected.variants=record.variants;if(location.hash===hash)render()})
       .catch(()=>{if(location.hash===hash)app.textContent='字段版本读取失败，请刷新后重试。'});
     return;
   }
 }
 if(screen==='home')out=overview();else if(screen==='taxonomy')out=taxonomyView(p);else if(screen==='list')out=listview(p);else if(screen==='field')out=fieldview(p);else if(screen==='sources')out=sourceList(p);else if(screen==='group')out=groupView(p);else if(screen==='market')out=marketView(p);else if(screen==='pairs')out=historyView(p);else if(screen==='registry')out=registryView(p);else out=fail();
 app.innerHTML=out;const selected=screen==='group'||screen==='sources'||screen==='pairs'||screen==='registry'?'sources':screen==='market'?'market':screen==='taxonomy'?'taxonomy':'home';
 document.querySelectorAll('[data-tab]').forEach(a=>a.setAttribute('aria-current',String(a.dataset.tab===selected)));
 for(const k of ['asset','src','cat','kind','use','gate']){const el=document.getElementById(k);if(el)el.onchange=()=>go(screen,{...p,[k]:el.value,page:''})}
 const q=document.getElementById('q');if(q){q.oninput=()=>{clearTimeout(delay);const v=q.value;delay=setTimeout(()=>go(screen,{...p,q:v,page:''},true,true),120)};if(focus){q.focus();q.setSelectionRange(q.value.length,q.value.length)}}
 const reset=document.getElementById('reset');if(reset)reset.onclick=()=>go(screen,p.l?{l:p.l}:{});
 const pn=document.getElementById('prev'),nx=document.getElementById('next');
 if(pn||nx){const now=+(app.querySelector('.pager div span')?.textContent.split('/')[0]||1);if(pn)pn.onclick=()=>navPage(now-1);if(nx)nx.onclick=()=>navPage(now+1)}
 const dl=document.getElementById('download');if(dl)dl.onclick=()=>{const a=document.createElement('a'),u=URL.createObjectURL(new Blob([JSON.stringify({asOf:market.asOf,groups,registry:payload.registry,history:payload.history},null,2)],{type:'application/json'}));a.href=u;a.download='特征来源对照.json';a.click();setTimeout(()=>URL.revokeObjectURL(u),2000)};
 bindDetail(screen,p);
 if(scroll)window.scrollTo(0,0);lastScreen=screen;
}
window.addEventListener('hashchange',()=>{clearTimeout(delay);render()});
function marketView(p){
 const a=market.assets.find(z=>z.symbol===p.s)||market.assets[0];
 const marketLinks=a.ids.map((k,idx)=>{const i=levels.L2.find(v=>v.assets.includes(a.symbol)&&v.fields.includes(k));return i?link(fieldLink('L2',i),a.l2[idx]+' →'):'<span class="token">'+fmt(a.l2[idx])+'</span>'}).join('');
 const info=market.assets.map(v=>'<tr><td>'+link(path('market',{s:v.symbol}),v.symbol+'　'+v.name)+'</td><td>'+fmt(v.provider)+'</td><td>'+fmt(v.start)+' 至 '+fmt(v.end)+'</td><td>'+fmt(v.days)+'</td></tr>').join('');
 return '<div class="stack"><section class="panel"><div class="panhead"><div><h2>行情覆盖</h2><p class="lead">'+fmt(market.intro)+'</p></div></div><div class="tablewrap"><table><colgroup><col style="width:33%"><col style="width:15%"><col style="width:36%"><col></colgroup><thead><tr><th>标的</th><th>日线主来源</th><th>当前日线记录覆盖</th><th>记录天数</th></tr></thead><tbody>'+info+'</tbody></table></div><div class="barfoot">'+fmt(market.scope)+'</div></section><section class="panel"><div class="block"><h3>'+fmt(a.symbol)+'　'+fmt(a.name)+'</h3><dl class="defs">'+dt('上游原件',a.raw)+dt('项目日线',a.published)+dt('复权口径',a.adjustment)+dt('报价单位',a.unit)+dt('原研究中的行情',a.researchExtra)+'</dl><div class="subsection" style="padding:16px 0 6px"><h4>可用于评分的通用行情读数</h4></div><div class="chips">'+marketLinks+'</div><p class="small" style="margin-top:9px">该标的其他合格原值或模型特征可在 L2 目录继续查看。</p></div></section><section class="panel block"><h3>仪表盘可展示什么</h3><p class="lead">'+fmt(market.dashboard)+'</p><p class="small" style="margin-top:8px">'+fmt(market.amount)+'</p></section></div>';
}
function registryView(p){
 const search=(p.q||'').toLowerCase(),rows=payload.registry.filter(r=>(!p.kind||p.kind===r.usage)&&(!search||[r.binding,r.usage,r.semantic,r.source,r.configuredSource,r.version,r.status].join(' ').toLowerCase().includes(search)));
 const res=paginate(rows,p.page);
 return '<section class="panel"><div class="panhead"><div>'+link('#sources','← 来源对照','back')+'<h2>来源用途登记</h2><p class="lead">同一来源用于仪表盘、评分或账户时，各自登记用途与限制。</p></div><button class="button" id="download">下载来源清单</button></div><div class="tools"><label>查找 <input id="q" type="search" placeholder="来源、指标或字段" value="'+esc(p.q||'')+'"></label>'+namedSelect('kind','用途',unique(payload.registry.map(r=>r.usage)),p.kind)+'<button class="button" id="reset">重置</button></div><div class="tablewrap"><table><colgroup><col style="width:27%"><col style="width:19%"><col></colgroup><thead><tr><th>登记项 / 用途</th><th>最近发布来源</th><th>用途与版本</th></tr></thead><tbody>'+res.items.map(r=>'<tr><td>'+fmt(r.usage)+'<code class="sub">'+fmt(r.binding)+'</code></td><td>'+fmt(r.source)+'<span class="sub">'+fmt(r.status)+'</span></td><td>'+fmt(r.judgement)+'<details><summary>记录详情</summary><dl class="defs">'+dt('指标标识',r.semantic)+dt('来源版本',r.version)+dt('配置来源',r.configuredSource)+dt('记录覆盖',[r.start,r.end].filter(Boolean).join(' 至 '))+'</dl></details></td></tr>').join('')+'</tbody></table></div>'+(!rows.length?'<div class="empty">没有符合条件的来源登记。</div>':'')+pager(res,rows.length)+'</section>';
}
function historyView(p){
 const rows=payload.history.filter(r=>!p.asset||r.asset===p.asset);
 return '<section class="panel"><div class="panhead"><div>'+link('#sources','← 来源对照','back')+'<h2>展示字段与当时评分的对照</h2><p class="lead">2026 年 11 月 22 日归档。共用一份行情可以算出多个不同读数。换源或换模型后，需按新版本重新核对。</p></div></div><div class="tools">'+namedSelect('asset','标的',unique(payload.history.map(r=>r.asset)),p.asset)+'</div><div class="tablewrap"><table><colgroup><col style="width:12%"><col style="width:26%"><col style="width:19%"><col></colgroup><thead><tr><th>标的</th><th>展示字段 / 当时评分字段</th><th>关系</th><th>当时核对结果</th></tr></thead><tbody>'+rows.map(r=>'<tr><td>'+fmt(r.asset)+'</td><td>'+fmt(r.name)+'<code class="sub">'+fmt(r.quant)+'</code></td><td>'+fmt(r.kind)+'</td><td>'+fmt(r.finding)+'</td></tr>').join('')+'</tbody></table></div></section>';
}
const taxTopics=payload.taxonomy.topics;
const assignments=payload.taxonomy.assignments;
const rowBuckets=Object.fromEntries(keys.map(l=>[l,new Map(taxTopics.map(t=>[t.id,[]]))]));
for(const l of keys){
  for(const item of levels[l])rowBuckets[l].get(assignments[item.id][0]).push(item);
}
const localeCount=n=>n.toLocaleString('en-US');
const bucket=(l,t)=>rowBuckets[l].get(t);
const safeUrl=s=>esc(s);
const termLink=(screen,params,label,cls='')=>link(path(screen,params),label,cls);
const goCatalog=(l,t,sub='')=>path('list',{l,t,sub});
const sourceWait='原始数据源待核';
const rankExamples=['quote/close','adj_close','index_total','drawdown_history/value','rsi14/value','ma60/value','ndx_pe/value','h30269_dy/value','h30269_pb/value','DFII10/value','DGS2','BAMLH0A0HYM2/value','equivalent_b_shares','reported_operating_ytd_million','DEXCHUS/value','TIINGO_USDCNY_DAILY/value','ppi','a500_total','open','close','roe'];
function examplePriority(i){
  const natural=i.fields.reduce((r,f)=>{const idx=rankExamples.indexOf(f);return idx>=0?Math.min(r,idx):r},100);
  const named=/[\u3400-\u9fff]/.test(i.name);
  return natural<100?natural:200+(i.sources.includes(sourceWait)?50:0)+(named?0:80)+Math.min(50,i.name.length);
}
function representative(items,maximum=2){
 const sorted=items.slice().sort((a,b)=>examplePriority(a)-examplePriority(b)||a.name.localeCompare(b.name,'zh'));
 const picked=[],seenSub=new Set(),seenName=new Set();
 for(const i of sorted){const sub=assignments[i.id][1];if(!seenSub.has(sub)&&!seenName.has(i.name)){picked.push(i);seenName.add(i.name);seenSub.add(sub)}if(picked.length===maximum)return picked}
 for(const i of sorted){if(!seenName.has(i.name)){picked.push(i);seenName.add(i.name)}if(picked.length===maximum)break}
 return picked;
}
function sourceStats(items){
 const counts=new Map();
 for(const i of items)for(const s of i.sources)if(s!==sourceWait)counts.set(s,1+(counts.get(s)||0));
 return [...counts].sort((a,b)=>b[1]-a[1]||a[0].localeCompare(b[0],'zh')).map(([s])=>s);
}
const levelCopy={
 L1:['研究展示层','已登记字段','历史研究与展示登记，按字段注明的范围使用。'],
 L2:['评分层','合格特征','按指定来源、计算窗口和截止时间，可用于评分。'],
 L3:['线上生产层','已用特征',archive?'12 月 4 日两类评分的实取字段。':'最近交易日两类评分的实取字段。'],
};
const scoreUses=['量化评分','AI评分'];
function useStats(l){
 if(l!=='L3')return '';
 return '<div class="layer-use">'+scoreUses.map(u=>termLink('list',{l,use:u},u+' '+levels[l].filter(i=>i.uses.includes(u)).length)).join('<span>·</span>')+'</div>';
}
function topicRow(l,t){
 const items=bucket(l,t.id),examples=representative(items),sources=sourceStats(items);
 const sample=examples.map(i=>'<a class="sample" title="'+esc(i.name)+'" href="'+safeUrl(fieldLink(l,i,{t:t.id}))+'">'+fmt(i.name)+'</a>').join('<span aria-hidden="true">、</span>');
 const shownSources=sources.slice(0,2).join('、')+(sources.length>2?' 等':'');
 return '<div class="topic-row" data-topic="'+esc(t.id)+'"><a class="topic-name" href="'+safeUrl(goCatalog(l,t.id))+'">'+fmt(t.label)+'</a><span class="row-examples">'+sample+'</span><span class="row-sources" title="'+esc(sources.join('、'))+'">'+fmt(shownSources||'来源待核')+'</span><a class="row-count" aria-label="'+esc(t.label+' '+items.length+' 项')+'" href="'+safeUrl(goCatalog(l,t.id))+'">'+localeCount(items.length)+'</a></div>';
}
function levelCard(l){
 const [title,unit,desc]=levelCopy[l],topics=taxTopics.filter(t=>bucket(l,t.id).length),first=topics.slice(0,3),rest=topics.slice(3),n=levels[l].length;
 const countLink = '<a href="'+safeUrl(goCatalog(l))+'" aria-label="'+esc(l+' '+localeCount(n)+' 个特征')+'">'+localeCount(n)+'</a>';
 return '<section class="level-block '+l.toLowerCase()+'-block" data-level="'+l+'"><div class="level-intro"><div class="tierTitle">'+badge(l)+'<h2>'+title+'</h2></div><div class="layer-count"><b>'+countLink+'</b><span>'+unit+'</span></div><p>'+desc+'</p>'+useStats(l)+termLink('list',{l},'查看本层特征 →','layer-action')+'</div><div class="layer-topics">'+first.map(t=>topicRow(l,t)).join('')+(rest.length?'<details class="additional-topics"><summary><span class="when-closed">展开全部 '+topics.length+' 个分类</span><span class="when-open">收起分类</span></summary><div>'+rest.map(t=>topicRow(l,t)).join('')+'</div></details>':'')+'</div></section>';
}
function productionStatus() {
 const runs = payload.production.runs;
 const other = runs.filter(r => r.status !== '已出分');
 if (!other.length) return '<span>'+runs.length+' 笔已出分</span>';
 const first = other[0];
 const title = other.length === 1 ? first.asset+' '+first.use+' '+first.status : other.length+' 笔需查看';
 return '<details><summary>'+fmt(title)+'</summary>'+other.map(r =>
   '<div>'+fmt([r.asset,r.use,r.session,r.status,r.reason].filter(Boolean).join(' · '))+'</div>').join('')+'</details>';
}
function overview(){
 const common=levels.L3.filter(i=>scoreUses.every(u=>i.uses.includes(u))).length,need=levels.L3.filter(i=>gateText(i)==='待补 L2 证据').length;
 return '<section class="panel overview-v2"><div class="overview-labels"><span>因子库层级</span><div class="topic-cells"><span>一级分类</span><span>特征举例</span><span>本类已知来源</span><span>数量</span></div></div>'+keys.map(levelCard).join('')+'<div class="barfoot layer-foot"><span>两类评分共用 '+common+' 个特征，L3 已合并计数。</span>'+(archive ? termLink('list',{l:'L3',gate:'待补 L2 证据'},need+' 项历史用过、尚无对应 L2 →') : productionStatus()+['资格外实用','资格证据不足'].map(gate => {
 const count=levels.L3.filter(i=>i.uses.some(use=>useGate(i,use)===gate)).length;
 return count?termLink('list',{l:'L3',gate},count+' 项'+gate+' →'):'';
 }).join(''))+'</div></section><div class="under"><a href="#taxonomy" class="panel mini"><b>分类目录 →</b><span class="small">查看划分依据，以及每个具体类别在三层的数量。</span></a><a href="#market" class="panel mini"><b>行情覆盖 →</b><span class="small">查看六个标的的价格、复权和成交数据。</span></a><a href="#sources" class="panel mini"><b>来源对照 →</b><span class="small">查看数据商、核对证据和换用条件。</span></a></div>';
}
function countAnchor(l,t,child=''){
 const rows=bucket(l,t);const n=child?rows.filter(i=>assignments[i.id][1]===child).length:rows.length;
 return n?'<a class="count-link" data-n="'+n+'" href="'+safeUrl(goCatalog(l,t,child))+'">'+localeCount(n)+'</a>':'<span class="zero" aria-label="0 项">0</span>';
}
function taxonomyView(p){
 const topic=taxTopics.find(t=>t.id===p.t)||taxTopics[0];
 const uniqueRows=keys.flatMap(l=>bucket(l,topic.id));
 const menu=taxTopics.map(t=>'<a href="'+safeUrl(path('taxonomy',{t:t.id}))+'"'+(t.id===topic.id?' aria-current="page"':'')+'>'+fmt(t.label)+'<span aria-hidden="true">›</span></a>').join('');
 const rows=topic.children.map(c=>{
   const items=uniqueRows.filter(i=>assignments[i.id][1]===c.id),ex=representative(items,1)[0];
   return '<tr data-sub="'+esc(c.id)+'"><th scope="row">'+fmt(c.label)+'</th><td class="term-definition">'+fmt(c.definition)+(ex?'<a class="ref-example" href="'+safeUrl(fieldLink(ex.tier,ex,{t:topic.id,sub:c.id}))+'">例 · '+fmt(ex.name)+'</a>':'')+'</td>'+keys.map(l=>'<td class="numeric">'+countAnchor(l,topic.id,c.id)+'</td>').join('')+'</tr>';
 }).join('');
 return '<div class="tax-shell"><nav class="topic-nav" aria-label="一级分类"><h2>分类目录</h2><span class="nav-caption">一级分类</span>'+menu+'</nav><section class="panel taxonomy-entry"><div class="taxonomy-head"><div class="caption term-cap">一级分类<span>点数量查看特征</span></div><h2>'+fmt(topic.label)+'</h2><p class="lead">'+fmt(topic.definition)+'</p></div><div class="tablewrap"><table class="tax-table"><colgroup><col style="width:21%"><col style="width:46%"><col style="width:11%"><col style="width:11%"><col style="width:11%"></colgroup><thead><tr><th>二级分类</th><th>划分依据与实例</th>'+keys.map(l=>'<th class="numeric">'+l+'<small class="table-layer">'+levelCopy[l][0]+'</small></th>').join('')+'</tr></thead><tbody>'+rows+'</tbody><tfoot><tr><th>本类合计</th><td></td>'+keys.map(l=>'<td class="numeric">'+countAnchor(l,topic.id)+'</td>').join('')+'</tr></tfoot></table></div><details class="fold class-rules"><summary>怎么分类和计数</summary><ul><li>一级按特征衡量的内容，二级按具体指标归类。同一个指标的原值、变化和历史分位沿用同一分类，计算窗口和来源版本保留在特征明细。</li><li>每层的一条目录记录只归入一个二级分类。跨主题的组合以及定义待核的记录可单独查阅。数据源和评分用途可以有多个。</li><li>L1 按标的和字段名计数，可展开历史版本。L2 按限定用途核对资格。L3 按实际输入计数，共用输入只计一次。各层独立统计。</li></ul></details></section></div>';
}

const detailTopics = new Map(payload.taxonomy.topics.map(topic => [
  topic.id, { ...topic, childrenById: new Map(topic.children.map(child => [child.id, child])) }
]));
const detailClass = new Map(Object.entries(payload.taxonomy.assignments).map(([id, [topicId, childId]]) => {
  const topic = detailTopics.get(topicId);
  return [id, { topic, child: topic.childrenById.get(childId) }];
}));
const detailLayerIndex = {};
function detailFilterSelect(id, label, options, value, emptyLabel = '全部', disabled = false) {
  const allOptions = options.map(([id, label]) => '<option value="' + esc(id) + '"' +
    (value === id ? ' selected' : '') + '>' + fmt(label) + '</option>').join('');
  return '<label>' + fmt(label) + '<select id="' + esc(id) + '" ' + (disabled ? 'disabled' : '') +
    '><option value="">' + fmt(emptyLabel) + '</option>' + allOptions + '</select></label>';
}
function detailGetLayerIndex(layer) {
  if (detailLayerIndex[layer]) return detailLayerIndex[layer];
  const items = levels[layer], topics = new Map();
  items.forEach(item => {
    const {topic, child} = detailClass.get(item.id);
    if (!topics.has(topic.id)) topics.set(topic.id, new Set());
    topics.get(topic.id).add(child.id);
  });
  const values = key => unique(items.flatMap(item => arr(item[key]))).sort((a,b) => a.localeCompare(b, 'zh'));
  return detailLayerIndex[layer] = {topics, assets:values('assets'), sources:values('sources')};
}
function detailUseLabel(layer) {
  return layer === 'L2' ? '获准评分用途' : '实际评分用途';
}
function detailKnownUses(item) {
  return ['量化评分','AI评分'].filter(use => item.uses.includes(use));
}
const reviewStates = {eligible:'有条件可入', pending:'仍需补证', retire:'退出首版'};
function fieldReviews(item,use) {
  return (payload.field_reviews?.[item.id] || []).filter(note => !use || note.use === use);
}
function reviewMark(note) {
  return '<span class="review-mark review-'+esc(note.disposition)+'">'+esc(note.label)+'</span>';
}
function qualificationDetail(item) {
  if (!fieldReviews(item).length) return dt('评分资格',detailKnownUses(item).map(use => use+' · '+useGate(item,use)));
  const lines = detailKnownUses(item).map(use => {
    const status = esc(use+' · '+(qualify(item,use) ? '已达 L2' : 'L2 资格未签发'));
    const notes = fieldReviews(item,use);
    if (!notes.length) return '<div>'+status+'</div>';
    return notes.map(note => '<details class="det-review"><summary>'+status+'　'+reviewMark(note)+'</summary>'+
      '<dl class="defs">'+dt('评审日期',note.as_of)+dt('字段',note.field)+dt('评审的来源版本',note.source_version)+
      dt('评审依据',note.reason)+dt('适用条件',note.condition)+'</dl></details>').join('');
  });
  return '<dt>评分资格</dt><dd>'+lines.join('')+'</dd>';
}
function detailUse(item,layer) {
  const uses = detailKnownUses(item);
  if (layer === 'L1') return item.sources.every(s => s.includes('待核')) ? '历史研究登记；原始数据源待核' : '在各版本注明的范围内研究或展示';
  if (layer === 'L2' && !uses.length) return '尚未指定';
  return uses.join('、');
}
function detailState(item) {
  if (item.uses.includes('备用')) return '备用';
  return '已指定评分用途';
}
function detailAnchor(params, label) {
  return link(path('list',params),label);
}
function detailTaxFilters(params,layer,topic,child) {
  const index = detailGetLayerIndex(layer);
  const topics = Array.from(detailTopics.values()).filter(t => index.topics.has(t.id) || t.id === params.t);
  const children = topic ? topic.children.filter(c => index.topics.get(topic.id)?.has(c.id) || c.id === params.sub) : [];
  return detailFilterSelect('t','一级分类',topics.map(t => [t.id,index.topics.has(t.id) ? t.label : t.label+'（本层 0 项）']),params.t) +
    detailFilterSelect('sub','二级分类',children.map(c => [c.id,index.topics.get(topic.id)?.has(c.id) ? c.label : c.label+'（本层 0 项）']),child?.id,topic ? '全部' : '先选一级分类',!topic);
}
function detailLevelSwitch(layer,params) {
  return keys.filter(next => next !== layer).map(next => {
    const kept = cleanParams(params,['q','t','sub','asset','src','g']);
    return link(path('list',{...kept,l:next}),next + ' ' + titles[next]);
  }).join('');
}
function detailMatch(item,params,layer) {
  const {topic,child} = detailClass.get(item.id);
  if (params.t && params.t !== topic.id || params.sub && params.sub !== child.id) return false;
  if (params.cat && !params.t && !arr(item.category).includes(params.cat)) return false;
  if (params.asset && !arr(item.assets).includes(params.asset) || params.src && !arr(item.sources).includes(params.src)) return false;
  if (params.g && !associations(item).some(group => group.id === params.g)) return false;
  if (layer !== 'L1' && params.use && !item.uses.includes(params.use)) return false;
  if (layer === 'L2' && params.state && params.state !== detailState(item)) return false;
  if (layer === 'L3' && params.gate) {
    if (Object.hasOwn(reviewStates,params.gate)) {
      if (!fieldReviews(item,params.use).some(note => note.disposition === params.gate)) return false;
    } else {
      const uses = params.use ? [params.use] : item.uses;
      if (!uses.some(use => useGate(item,use) === params.gate)) return false;
    }
  }
  const q = (params.q || '').trim().toLocaleLowerCase();
  if (!q) return true;
  return [item.name, ...idList(item), ...arr(item.assets), ...arr(item.sources), topic.label, child.label,
    ...associations(item).map(group => group.title)].join(' ').toLocaleLowerCase().includes(q);
}
function detailRow(item,layer,params) {
  const {topic,child} = detailClass.get(item.id);
  const a = fieldLink(layer,item,params);
  const category = '<span class="topic-name">' + fmt(topic.label) + '</span><span class="sub">' + fmt(child.label) + '</span>';
  const source = fmt(item.sources) + (item.sourceNote ? '<span class="sub">部分版本来源待核</span>' : '');
  let usage = '';
  if (layer === 'L2') {
    usage = fmt(detailUse(item,layer));
    if (item.uses.includes('备用')) usage += '<span class="sub">状态 · 备用</span>';
  } else if (layer === 'L3') {
    usage = detailKnownUses(item).map(use => {
      const notes = fieldReviews(item,use);
      const tag = notes.length ? '<a href="'+esc(a)+'">'+notes.map(reviewMark).join(' ')+'</a>' :
        '<span class="'+(qualify(item,use) ? 'gate-ok' : 'gate-pending')+'">'+esc(useGate(item,use))+'</span>';
      return '<span class="score-use">'+esc(use)+' <small>'+tag+'</small></span>';
    }).join('');
  }
  return '<tr><td data-label="特征">' + link(a,item.name) + '<code class="sub">' +
    fmt(ters(idList(item).join(' · '),96)) + '</code></td><td data-label="所属标的">' + fmt(item.assets) +
    '</td><td data-label="特征分类">' + category + '</td><td data-label="数据来源">' + source + '</td>' +
    (layer === 'L1' ? '' : '<td data-label="' + detailUseLabel(layer) + '">' + usage + '</td>') + '</tr>';
}
function listview(p) {
  const l = keys.includes(p.l) ? p.l : 'L1', index = detailGetLayerIndex(l);
  const topic = detailTopics.get(p.t), child = topic?.childrenById.get(p.sub);
  const rows = levels[l].filter(item => detailMatch(item,p,l)), page = paginate(rows,p.page);
  const filters = [];
  if (p.g && gIndex.has(p.g)) filters.push('来源对照　' + link(path('group',{id:p.g}),gIndex.get(p.g).title));
  if (p.cat && !p.t) filters.push('旧版分类　' + fmt(p.cat) + '　' + link(path('list',{...p,cat:'',page:''}),'移除旧筛选'));
  const currentHeading = child?.label || topic?.label;
  const currentDefinition = child?.definition || topic?.definition;
  const breadcrumbs = '<div class="det-crumb">' + link('#home','三层总览') + '<span>›</span>' +
    (topic ? detailAnchor({l},l+' 特征目录') + '<span>›</span>' +
      (child ? detailAnchor({l,t:topic.id},topic.label) + '<span>›</span>' + fmt(child.label) : fmt(topic.label)) : fmt(l+' 特征目录')) + '</div>';
  const selected = '<div class="panhead det-heading"><div>' + breadcrumbs + '<h2>' + badge(l) + ' ' +
    fmt(currentHeading || titles[l]) + '</h2><p class="lead">' +
    fmt(currentDefinition || facts[l]) + '</p></div><div class="chips det-switch">' + detailLevelSwitch(l,p) + '</div></div>';
  const useFilter = l === 'L1' ? '' : namedSelect('use',detailUseLabel(l),['量化评分','AI评分'],p.use);
  const stateFilter = l === 'L2' ? namedSelect('state','使用状态',['已指定评分用途','备用'],p.state) :
    l === 'L3' ? detailFilterSelect('gate','评分资格',[['已达 L2','已达 L2'],...(archive ? [['待补 L2 证据','尚无对应 L2']] : [['资格外实用','资格外实用'],['资格证据不足','资格证据不足']]),
      ...(Object.keys(payload.field_reviews || {}).length ? Object.entries(reviewStates) : [])],p.gate) : '';
  const filterPanel = '<div class="detail-tools"><div class="tools det-primary">' + detailTaxFilters(p,l,topic,child) +
    '<label class="det-search">查找特征<input id="q" type="search" placeholder="名称、字段或来源" value="' + esc(p.q || '') + '"></label></div>' +
    '<div class="tools det-secondary">' + namedSelect('asset','所属标的',unique([...index.assets,p.asset]),p.asset) + namedSelect('src','数据来源',unique([...index.sources,p.src]),p.src) +
    useFilter + stateFilter + '<button class="button toolbarEnd" id="reset">重置</button></div></div>';
  const widths = l === 'L1' ? [35,15,23,27] : [28,13,21,20,18];
  const headers = ['特征','所属标的','特征分类','数据来源',...(l === 'L1' ? [] : [detailUseLabel(l)])];
  const table = '<div class="tablewrap detail-table"><table><colgroup>' +
    widths.map(w => '<col style="width:'+w+'%">').join('') + '</colgroup><thead><tr>' +
    headers.map(h => '<th scope="col">' + esc(h) + '</th>').join('') + '</tr></thead><tbody>' +
    page.items.map(item => detailRow(item,l,p)).join('') + '</tbody></table></div>';
  return '<section class="panel detail-list">' + selected +
    (filters.length ? '<div class="barfoot">'+filters.join('　')+'</div>' : '') + filterPanel +
    table + (rows.length ? '' : '<div class="empty">没有符合条件的特征，请调整筛选。</div>') + pager(page,rows.length) + '</section>';
}
function timingDetails(v) {
  const p = v.current_policy || v.availability_policy;
  const d = v.delivery || {};
  const schedule = v.publication_schedule;
  const lines = [];
  if (schedule) lines.push(dt('发布规律',schedule.basis));
  if (p) {
    const join = {same_session:'当日',asof:'最近已发布期次',lagged:'滞后 '+p.lag_sessions+' 个交易日'};
    const unit = p.age_unit === 'days' ? '个自然日' : '个交易日';
    const stale = p.calendar === 'US_TREASURY' ? '最近应到期次，休市沿用' : p.max_staleness == null ? '按来源日历核对' : '最多延用 '+p.max_staleness+' '+unit;
    lines.push(dt('现行取值规则',[p.calendar,p.timezone,join[p.join_method],stale,'北京时间 '+p.available_by.replace('+1','（次日）')+' 截止'].join(' · ')));
    lines.push(dt('窗口与依赖',[p.window,...arr(p.dependencies)].join(' · ')));
  }
  lines.push(dt('实际收件',v.received),dt('原件版本',v.revision));
  const names = {fresh:'已用最新一期', unchanged:'来源休市，沿用最近发布期', stale:'未用应取期次', unknown:'期次待核'};
  const clock = stamp => new Date(stamp).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai',hour12:false});
  const supplied = {received:'原件齐备',not_adopted:'已收到，评分未采用应取期次',missing:'缺应到原件',unverified:'原件待核'};
  const records = arr(d.recent).map(r => fmt([r.day, names[r.freshness],
    r.supply && (r.supply_basis === 'freeze' ? '冻结时' : '截至班次结束')+supplied[r.supply],
    r.supplied && '可用 '+r.supplied, r.supplied_at && '原件收到（北京时间）'+clock(r.supplied_at),
    r.expected && '应取 '+r.expected, '实取 '+(r.observed || '无凭证'),
    r.previous_expected && '窗口起点应取 '+r.previous_expected,
    r.previous_expected && '起点实取 '+(r.previous || '无证据'),
    r.received && r.received !== r.supplied_at && '采用版本收到（北京时间）'+clock(r.received), r.revision].filter(Boolean).join(' · ')));
  const windows = arr(d.windows).map(r => {
    const w = r.periods;
    const dates = w && d.period_checked ? '。新一期 '+w.fresh+'，休市沿用 '+w.unchanged+'，期次不符 '+w.stale+'，待核 '+w.unknown : '';
    return '近 '+r.window+' 日，适用 '+r.due+'，按时 '+r.on_time+'，迟到 '+r.late+'，未采用 '+r.omitted+'，未知 '+r.unknown+dates;
  });
  if (p) lines.push(dt('更新频率', [({session:'按来源交易日',daily:'每日',monthly:'每月',quarterly:'每季',filing:'按披露更新',event:'按事件更新'})[p.frequency] || p.frequency, p.period_rule].filter(Boolean).join(' · ')));
  if (d.period_checked && records.length) lines.push(dt('最近期次', [d.recent[0].day, names[d.recent[0].freshness],
    d.recent[0].expected && '应取 '+d.recent[0].expected, '实取 '+(d.recent[0].observed || '无凭证'), supplied[d.recent[0].supply]].filter(Boolean).join(' · ')));
  if (d.error || windows.length) lines.push('<dt>交付与版本记录</dt><dd><details><summary>查看适用交易日和收件凭证</summary>'+
    (d.error ? fmt(d.error) : windows.map(x=>fmt(x)).concat(records).join('<br>'))+'</details></dd>');
  return lines.some(Boolean) ? '<dt>时效核验</dt><dd><details><summary>查看时效与实际交付</summary><dl class="defs">'+lines.join('')+'</dl></details></dd>' : '';
}
function detailVariants(item) {
  const variants = arr(item.variants);
  return '<section class="panel"><div class="panhead"><h3>版本与使用记录</h3><span class="small">' +
    variants.length + ' 条</span></div>' + variants.map((v,index) =>
    '<details class="fold det-version"' + (variants.length === 1 ? ' open' : '') + '><summary>' +
    fmt(v.name || v.version || '记录 '+(index+1)) + (v.subject ? ' · '+fmt(v.subject) : '') + '</summary><dl class="defs">' +
    dt('版本',v.version) + dt('适用对象',v.subject) + dt('字段',v.field) + dt('定义与单位',[v.definition,v.unit].filter(Boolean).join(' · ')) +
    dt('原始来源',v.source) + dt('来源标识',v.source_id) +
    (v.l2_id ? '<dt>对应资格</dt><dd>'+link(path('field',{l:'L2',id:v.l2_id}),'查看 L2 特征')+'</dd>' : '') + dt('用途',v.role||v.use||v.uses) + dt('研究样本',v.study) + dt('适用范围',v.scope) +
    dt('取值时点',v.clock) + dt('观察日',v.observed||v.date||v.dataDate) + dt('评分目标交易日',v.asof) +
    dt('评分版本',v.model) + dt('当时目录版本',v.catalog_version) + dt('当次资格',v.catalog_version && v.check) +
    dt('原分或回复指纹',v.record_id) + dt('冻结快照指纹',v.snapshot_id) + dt('资格对应的取值时点',v.clock_rule) + dt('实际计算窗口',v.window) + dt('AI理由引用',v.citation) + dt('样本覆盖',[v.fromDate,v.toDate].filter(Boolean).join(' 至 ')) +
    timingDetails(v) + dt('使用限制',v.boundary) + dt('核查依据',v.ref) + '</dl></details>').join('') + '</section>';
}
function fieldview(p) {
  const l = p.l, item = rid[l+'|'+p.id];
  if (!item) return fail();
  const {topic,child} = detailClass.get(item.id), linked = associations(item);
  const back = path('list',listParams(p)), categoryParams = {l,t:topic.id};
  const classification = '<dt>特征分类</dt><dd class="det-class-path">'+detailAnchor(categoryParams,topic.label)+
    ' <span>›</span> '+detailAnchor({...categoryParams,sub:child.id},child.label)+'</dd>';
  const facts = classification + dt('所属标的',item.assets) + dt('字段',item.fields) +
    dt(l === 'L1' ? '使用范围' : detailUseLabel(l),detailUse(item,l)) +
    (l === 'L1' ? dt('评分用途','仅凭 L1 登记不能用于评分，须取得对应的 L2 用途资格。') : '') +
    (l === 'L2' && item.uses.includes('备用') ? dt('使用状态','备用，当前评分未用') : '') +
    (l === 'L3' ? qualificationDetail(item) : '') +
    dt(l === 'L3' ? '评分目标交易日' : '最新记录日期',item.dataDate);
  const lines = linked.map(group => '<div class="tbar det-group">'+link(path('group',{id:group.id,back:fieldLink(l,item,p)}),group.title+' →') +
    '<span class="rel">'+fmt(group.kind)+'</span></div>').join('');
  const note = linked.length ? '以下对照说明各渠道的适用范围。衍生特征换源后须按原公式复算。' : '本次盘点尚未登记可用于替代这项特征的其他来源。';
  return '<div class="stack detail-field"><section class="panel"><div class="block">' +
    link(back,'← '+l+' 特征目录','back') + '<div class="det-record-title">'+badge(l)+'<h2>'+fmt(item.name)+'</h2></div>' +
    '<p class="lead">'+fmt(item.summary)+'</p><dl class="defs">'+facts+'</dl>' +
    '</div></section><section class="panel"><div class="block"><h3>来源与替代条件</h3><dl class="defs">' +
    dt('记录中的来源',item.sources) + dt('来源说明',item.sourceNote) + '</dl><p class="caption det-note">'+note+'</p></div>'+
    lines+'</section>'+detailVariants(item)+'</div>';
}
function bindDetail(screen,p) {
  if (screen !== 'list') return;
  for (const id of ['t','sub','state']) {
    const control = document.getElementById(id);
    if (!control) continue;
    control.onchange = () => {
      const next = {...p,[id]:control.value,page:''};
      if (id === 't') {delete next.sub; delete next.cat;}
      go(screen,next);
    };
  }
}

render();

}
startFactorLibrary().catch(()=>{document.getElementById('app').textContent='目录暂时无法读取，请刷新后重试。'});
