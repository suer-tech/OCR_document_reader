const routeIndex = new Map([...data.diagrams,...data.modules].map(graph => [graph.id, graph]));
const profileIds = new Set(data.profiles.map(p => p.id));
const legacyRoutes = {IN:'intake', Q:'delivery', W:'execution', TXT:'reading', RT:'routing', LLM:'profiles', DB:'result', OUT:'result', N:'failures'};
const options = graphs => graphs.map(g => '<option value="'+esc(g.id)+'">'+esc(g.title)+'</option>').join('');
$('flowPick').innerHTML = '<option value="">Этап обработки</option>'+options(data.diagrams.filter(g => g.id !== 'overview' && !g.profile && !profileIds.has(g.id)));
$('flowPick').add(new Option('Импорты API','code:api/main.py'));
$('flowPick').add(new Option('Импорты воркера','code:workers/pipeline_worker.py'));
$('profilePick').innerHTML = '<option value="">Профиль документа</option>'+options(data.diagrams.filter(g => profileIds.has(g.id)));
let shownGraph, scale = 1, focusedNode;
function goGraph(id) { navigate('map', id); }
$('flowPick').onchange = e => { if(e.target.value) goGraph(e.target.value); };
$('profilePick').onchange = e => { if(e.target.value) goGraph('journey-'+e.target.value); };
$('routeHome').onclick = () => goGraph('overview');
function resizeGraph() {
  const box = $('routeViewport'), svg = box.querySelector('svg');
  if(!svg) return;
  const natural = svg.viewBox.baseVal.width;
  // Never reduce the text below its natural reading size on a narrow phone.
  const minimum = box.clientWidth<600 ? natural*.9 : natural*.74;
  const availableHeight = Math.max(330, innerHeight-box.getBoundingClientRect().top-50);
  const heightLimit = shownGraph.id==='overview' && box.clientWidth>600
    ? availableHeight*natural/svg.viewBox.baseVal.height : Infinity;
  const baseline = Math.max(minimum, Math.min(box.clientWidth-12, natural*1.40, heightLimit));
  svg.style.width = Math.round(baseline*scale)+'px';
  $('zoomReset').textContent = Math.round(scale*100)+'%';
  $('zoomIn').disabled = scale>=2; $('zoomOut').disabled = scale<=0.5;
}
for(const [id, delta] of [['zoomIn',0.25],['zoomOut',-0.25],['zoomReset',0]]) {
  $(id).onclick = () => { scale = delta ? Math.max(.5,Math.min(2,scale+delta)) : 1; resizeGraph(); };
}
new ResizeObserver(resizeGraph).observe($('routeViewport'));
function selectNode(id) {
  const n = shownGraph.nodes[id];
  if (!n) return;
  if ((['overview','profiles'].includes(shownGraph.id)||shownGraph.id.startsWith('code:')) && n.target) {goGraph(n.target); return;}
  focusedNode = focusedNode === id ? null : id;
  for (const el of $('routeViewport').querySelectorAll('g.node')) {
    const active = el.id === 'node-'+focusedNode;
    el.classList.toggle('selected',active); el.setAttribute('aria-pressed',String(active));
  }
  for(const edge of $('routeViewport').querySelectorAll('g.edge')) {
    const pair = edge.querySelector('title').textContent.split('->');
    edge.classList.toggle('subdued',!!focusedNode && !pair.includes(focusedNode));
  }
  const info=$('routeInfo');
  info.hidden=!focusedNode;
  if(!focusedNode) return;
  const links=n.files.filter(f=>!n.missing.includes(f)).map(f=>{
    const inspect=routeIndex.has('code:'+f)&&shownGraph.id!=='code:'+f?' <a href="#map/'+encodeURIComponent('code:'+f)+'" aria-label="Импорты '+esc(f)+'">связи →</a>':'';
    const control=f.endsWith('.py')?' <button data-control="'+esc(f)+'">Развилки</button>':'';
    if(data.local)return '<span>'+esc(f.split('/').pop())+inspect+control+'</span>';
    return '<span><a href="'+esc(data.sourceBase+f)+'" target="_blank" rel="noopener">'+esc(f.split('/').pop())+' ↗</a>'+inspect+control+'</span>';
  });
  const open=n.target?'<button type="button" class="drill">Открыть маршрут →</button>':'';
  info.innerHTML='<strong>'+esc(n.label)+'</strong>'+open+(n.changed||n.missing.length?'<span>Требует сверки с кодом</span>':'')+'<span class="refs">'+links.join(' ')+'</span>';
  if(n.target) info.querySelector('.drill').onclick=()=>goGraph(n.target);
  for(const b of info.querySelectorAll('[data-control]'))b.onclick=()=>openCode(runtimePrefix+b.dataset.control);
}
function showDiagram(id) {
  shownGraph=routeIndex.get(id)||routeIndex.get(legacyRoutes[id])||routeIndex.get('overview');
  const g=shownGraph, box=$('routeViewport');
  $('routeTitle').textContent=(g.id.startsWith('code:')?'Импорты · ':'')+g.title; $('routeHome').setAttribute('aria-pressed',String(g.id==='overview'));
  $('flowPick').value=!profileIds.has(g.id)&&g.id!=='overview'?g.id:'';
  $('profilePick').value=g.profile || (profileIds.has(g.id)?g.id:'');
  for(const el of [$('flowPick'),$('profilePick')]) el.classList.toggle('chosen',!!el.value);
  $('routeInfo').hidden=true; focusedNode=null; scale=1;
  box.innerHTML=g.svg; box.scrollTo(0,0);
  const svg=box.querySelector('svg');
  svg.setAttribute('role','group');svg.setAttribute('aria-label',g.title);
  for(const node of svg.querySelectorAll('g.node')) {
    const id=node.id.slice(5), n=g.nodes[id];
    node.setAttribute('role','button');node.setAttribute('tabindex','0');
    node.setAttribute('aria-label',n.label+(n.target?' — открыть маршрут':' — исходный код'));
    node.querySelector('title').textContent=n.label;
    node.onclick=()=>selectNode(id);
    node.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();selectNode(id);}};
  }
  resizeGraph();
  startView(g);
}
<!--player.js-->
<!--code-view.js-->
