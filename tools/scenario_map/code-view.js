let codeData, loadingCode, codeEpoch=0, currentModule, currentIndex, sourceSite;
const runtimePrefix='OCR-document-parser/src/ocr_platform/';
const codeUI=$('codePanel');
function closeCodePanel(){
  codeEpoch++;codeUI.hidden=true;$('codeViewport').hidden=true;$('routeViewport').hidden=false;
  $('examplesPanel').hidden=true;$('examplesToggle').setAttribute('aria-expanded','false');
  $('codeToggle').setAttribute('aria-expanded','false');
  document.querySelector('.scale-controls').hidden=false;
}
async function loadCode(){
  if(!loadingCode)loadingCode=(async()=>{
    const bytes=Uint8Array.from(atob(data.controlFlow),c=>c.charCodeAt(0));
    const stream=new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
    return JSON.parse(await new Response(stream).text());
  })().catch(error=>{loadingCode=null;throw error;});
  return loadingCode;
}
async function openCode(path='',line=0){
  $('examplesPanel').hidden=true;$('examplesToggle').setAttribute('aria-expanded','false');
  const token=++codeEpoch;
  resetRun();codeUI.hidden=false;$('codeToggle').setAttribute('aria-expanded','true');
  $('codeStatus').textContent='Чтение индекса…';
  try{codeData=await loadCode();}catch(e){if(token===codeEpoch)$('codeStatus').textContent='Ошибка чтения индекса: '+e.message;return;}
  if(token!==codeEpoch)return;
  $('routeViewport').hidden=true;$('routeInfo').hidden=true;$('codeViewport').hidden=false;
  document.querySelector('.scale-controls').hidden=true;
  if(path){$('codeSearch').value='';$('codeScope').value=path.startsWith(runtimePrefix)?'pipeline':'all';}
  const profileNode=shownGraph.profile?Object.entries(shownGraph.nodes).find(([key])=>key.startsWith('p_'))?.[1]:null;
  const profileFile=profileNode?.files.find(f=>f.endsWith('.py'));
  filterCode(path||(profileFile?runtimePrefix+profileFile:currentModule?.path)||runtimePrefix+'workers/pipeline_worker.py');
  if(line&&currentModule){const idx=currentModule.sites.findIndex(s=>s[0]===line);
    if(idx>=0){$('codeSite').value=String(idx);pickSite();}}
}
$('codeToggle').onclick=()=>codeUI.hidden?openCode():showDiagram(shownGraph.id);
function opt(select,value,label){select.add(new Option(label,value));}
function filterCode(preferred){
  const scope=$('codeScope').value,q=$('codeSearch').value.toLowerCase().trim();
  const matches=codeData.modules.filter(m=>(scope==='all'||(scope==='tests'?m.path.includes('/tests/'):m.path.startsWith(runtimePrefix)))&&
    (!q||m.path.toLowerCase().includes(q)||m.functions.some(f=>f[0].toLowerCase().includes(q))));
  const sel=$('codeFile');sel.replaceChildren();
  matches.forEach(m=>opt(sel,m.path,m.path.replace(runtimePrefix,'')));
  if(matches.some(m=>m.path===preferred))sel.value=preferred;
  if(!matches.length){resetRun();currentModule=null;$('codeFunc').replaceChildren();$('codeSite').replaceChildren();$('playerPanel').hidden=true;$('codeViewport').replaceChildren();$('codeStatus').textContent='Совпадений нет';return;}
  setFile();
}
function setFile(){
  currentModule=codeData.modules.find(m=>m.path===$('codeFile').value);if(!currentModule)return;
  const fn=$('codeFunc'),sites=$('codeSite'),q=$('codeSearch').value.toLowerCase().trim();
  fn.replaceChildren();sites.replaceChildren();opt(sites,'','Все конструкции файла · '+currentModule.sites.length);
  currentModule.functions.forEach(([name,line],i)=>opt(fn,String(i),name+' · L'+line));
  currentModule.sites.forEach(([line,col,tag],i)=>opt(sites,String(i),'L'+line+':'+(col+1)+' · '+tag+' · '+currentModule.lines[line-1].trim().slice(0,85)));
  let index=q?currentModule.functions.findIndex(f=>f[0].toLowerCase().includes(q)):-1;
  if(index<0)index=currentModule.functions.findIndex(f=>f[0]==='_handle_job');
  fn.value=String(Math.max(0,index));sourceSite=null;showFunction();
}
function pickSite(){
  if($('codeSite').value==='')return;
  const [line,col,tag]=currentModule.sites[Number($('codeSite').value)];
  let match=null;
  currentModule.functions.forEach((f,i)=>f[2].forEach((b,j)=>{
    if(line<b[3]||line>b[4])return;
    const score=(line===b[0]?0:10000)+(b[2].length>1?0:1000)+(b[4]-b[3]);
    if(!match||score<match.score)match={i,j,score};
  }));
  sourceSite={line,col,tag};
  if(!match){resetRun();$('playerPanel').hidden=true;$('codeViewport').innerHTML='<p>У конструкции нет отдельного блока инструкций в этой сборке.</p>'+codeLink(line);return;}
  $('codeFunc').value=String(match.i);showFunction(match.j);
}
function codeLink(line,file=currentModule){
  if(data.local)return '<span>Локальный снимок · L'+line+'</span>';
  const url=data.repo+'/blob/'+data.sha+'/'+file.path.split('/').map(encodeURIComponent).join('/')+'#L'+line;
  return '<a target="_blank" rel="noopener" href="'+esc(url)+'">Исходник · L'+line+' ↗</a>';
}
function addFrame(g,file,fid,prefix='',caller=null){
  const [name,,blocks]=file.functions[fid];
  blocks.forEach(([at,op,edges,first,last,offset,call],j)=>{
    const source=(file.lines[at-1]||op).trim(),id=prefix+'b'+j;
    g.nodes[id]={label:'L'+at+' · '+source.slice(0,65),source,at,op,first,last,offset,call,file,name};
    for(const [to,label] of edges){
      let target=prefix+'b'+to;
      if(to<0){
        const normal=label==='возврат';
        target=caller?(normal?caller.normal:caller.fault):(normal?'returned':'raised');
        if(!caller&&!g.nodes[target])g.nodes[target]={label:normal?'Возврат из функции':'Исключение наружу',at,file,name};
      }
      g.edges.push([id,target,label.includes('исключение')?'error':to>=0&&to<=j?'retry':'flow',label]);
    }
  });
}
function expandCall(id){
  const n=simulation.nodes[id];
  if(!n?.call||n.expanded)return;
  const old=outgoing.get(id).map(i=>simulation.edges[i]);
  const normal=old.find(e=>e[2]!=='error')?.[1],fault=old.find(e=>e[2]==='error')?.[1];
  if(!normal||!fault)return;
  n.expanded=true;
  const [mid,fid]=n.call,file=codeData.modules[mid],prefix=id+'_';
  const first=simulation.edges.length;
  simulation.edges.push([id,prefix+'b0','flow','войти · '+file.functions[fid][0]]);
  addFrame(simulation,file,fid,prefix,{normal,fault});
  for(let i=first;i<simulation.edges.length;i++){
    const [a,b]=simulation.edges[i];
    if(!outgoing.has(a))outgoing.set(a,[]);
    if(!outgoing.has(b))outgoing.set(b,[]);
    outgoing.get(a).push(i);
  }
}
function showFunction(block=null){
  currentIndex=Number($('codeFunc').value);
  const [name]=currentModule.functions[currentIndex];
  const g={id:'function',title:name,entry:'b0',bytecode:true,nodes:{},edges:[]};
  addFrame(g,currentModule,currentIndex);
  if(g.nodes.returned)g.finish='returned';
  configurePlayer(g);$('routeTitle').textContent=name;
  $('codeStatus').textContent=currentModule.path+' · CPython '+codeData.version+' · допустимый переход зависит от входных данных';
  if(block!==null){
    const choices=outgoing.get('b'+block);if(choices.length)$('scenarioPick').value=String(choices[0]);
  }
  drawBlock('b'+(block??0));
}
function drawBlock(id){
  const n=simulation.nodes[id], pane=$('codeViewport');
  if(!n)return;
  const scene=document.createElement('div');scene.className='code-scene';
  const title=document.createElement('span');title.className='code-title';title.textContent=(n.name||simulation.title)+(n.op?' · '+n.op+' @'+n.offset:'');
  const current=document.createElement('div');current.className='code-block';const body=document.createElement('code');
  body.textContent=n.source||n.label;current.append(body);
  const link=document.createElement('div');link.innerHTML=codeLink(n.at,n.file);
  if(sourceSite)link.insertAdjacentHTML('beforeend',' · '+esc(sourceSite.tag)+' '+codeLink(sourceSite.line));
  scene.append(title,current,link);
  const exits=document.createElement('div');exits.className='code-links';
  expandCall(id);
  for(const i of outgoing.get(id)||[]){const [,b,,label]=simulation.edges[i];
    const btn=document.createElement('button');const name=document.createElement('strong');name.textContent='↓ '+label;
    const next=document.createElement('small');next.textContent=simulation.nodes[b].label;
    btn.append(name,next);btn.onclick=()=>{
      if(runState==='choice'&&here===id){choose(i);return;}
      if(runState==='draft'&&here===id){draft.path.push(i);editDraft();return;}
      if(![...$('scenarioPick').options].some(o=>o.value===String(i)))opt($('scenarioPick'),String(i),label+' → '+simulation.nodes[b].label);
      $('scenarioPick').value=String(i);startSelected();
    };exits.append(btn);}
  scene.append(exits);pane.replaceChildren(scene);
}
$('codeScope').onchange=()=>filterCode(currentModule?.path);
$('codeSearch').oninput=()=>filterCode(currentModule?.path);
$('codeFile').onchange=setFile;$('codeFunc').onchange=()=>{sourceSite=null;$('codeSite').value='';showFunction();};
$('codeSite').onchange=pickSite;
<!--examples.js-->
