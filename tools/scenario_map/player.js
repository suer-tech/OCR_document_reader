let simulation, outgoing, entries, timer, runState='idle', here, itinerary=[], trail=[], origin, lastTrip, manual=false, context;
function initialContext(){return {local:false, upload:false,worker:0,ack:0,field:0};}
function afterEdge(i,state){
  if(!simulation.limits)return state;
  const [a,b]=simulation.edges[i],limits=simulation.limits;
  if(simulation.id==='execution'){
    if(a==='budget'&&b==='retry')return state.worker<limits.worker?{...state,worker:state.worker+1}:null;
    if(a==='budget'&&b==='failed'&&state.worker<limits.worker)return null;
    return state;
  }
  if(simulation.id==='delivery'){
    if(a===b&&['ack','again'].includes(a))return state.ack<limits.ack-1?{...state,ack:state.ack+1}:null;
    if(a==='ack'&&b==='again')return {...state,ack:0};
    return state;
  }
  if(!simulation.profile&&a==='fields'&&['again','retry'].includes(b))
    return state.field<limits.field?{...state,field:state.field+1}:null;
  if((['ack','already','busy','budget'].includes(b)&&state.local)||
     (['localbusy','localend','localerr'].includes(b)&&!state.local)||
     (a==='hint'&&b==='generic'&&state.upload))return null;
  if(b==='local')return {...state,local:true};
  if(a==='entry')return {...state,upload:b==='upload'};
  if(a==='budget'&&b==='retryPublish')return state.worker<limits.worker?{...state,worker:state.worker+1,field:0,ack:0}:null;
  if(a==='budget'&&simulation.edges[i][3]==='исчерпан бюджет'&&state.worker<limits.worker)return null;
  if((a==='ack'||a==='ackagain')&&a===b)return state.ack<limits.ack-1?{...state,ack:state.ack+1}:null;
  if(a==='ack'&&b==='ackagain')return simulation.edges[i][3].includes('лимит')&&state.ack<limits.ack-1?null:{...state,ack:0};
  if(b==='ackfail'&&simulation.edges[i][3]==='попытки исчерпаны'&&state.ack<limits.ack-1)return null;
  if(['passport_main','passport_registration','bankruptcy_application'].includes(simulation.profile)&&a==='p_fields'&&['p_again','p_retry'].includes(b))
    return state.field<limits.field?{...state,field:state.field+1}:null;
  return state;
}
function possible(node,state){
  if(simulation.bytecode)expandCall(node);
  return (outgoing.get(node)||[]).filter(i=>afterEdge(i,state)!==null);
}
function stopTimer(){clearTimeout(timer);timer=null;}
function resetRun(){
  stopTimer();runState='idle';trail=[];itinerary=[];here=null;
  $('pauseRoute').disabled=true;$('playStatus').textContent='';$('playChoices').replaceChildren();$('playHistory').hidden=true;
  $('routeViewport').querySelectorAll('.playing,.traversed,.packet').forEach(el=>{
    if(el.classList.contains('packet'))el.remove();else el.classList.remove('playing','traversed');
  });
}
function startView(g){
  closeCodePanel();
  configurePlayer(g);
}
function configurePlayer(g){
  resetRun();lastTrip=null;draft=null;simulation=g;
  outgoing=new Map(Object.keys(g.nodes).map(id=>[id,[]]));
  const targets=new Set();
  g.edges.forEach(([a,b],i)=>{outgoing.get(a).push(i);targets.add(b);});
  entries=g.entry?[g.entry]:Object.keys(g.nodes).filter(id=>!targets.has(id));
  if(!entries.length)entries=[Object.keys(g.nodes)[0]];
  const select=$('scenarioPick');select.replaceChildren();
  select.add(new Option('Пример маршрута до завершения','auto'));
  for(const entry of entries){
    select.add(new Option('Составить свой сценарий · '+g.nodes[entry].label,'build:'+entry));
    select.add(new Option('Выбирать при просмотре · '+g.nodes[entry].label,'manual:'+entry));
  }
  if(g.profile){
    const stories=[
      ['Повторная загрузка с тем же ключом','valid','duplicate'],
      ['Две загрузки одновременно','race','duplicate'],
      ['Брокер недоступен · локальное завершение','callback','localend'],
      ['Воркер занят · повтор той же доставки','busy','worker'],
      ['Документ уже обработан','state','already'],
      ['Классификация по тексту','generic','detect'],
      ['Скан · резервный Tesseract','vision','tess'],
      ['Чтение оригинала моделью','original','engine'],
      ['Повтор извлечения пропущенного поля','p_fields','p_again'],
      ['Повтор запуска после ошибки','oldAck','worker'],
      ['Остановка после публикации повтора до ACK','retryPublish','retryWindow'],
      ['Исчерпаны повторы воркера','budget','failed','исчерпан бюджет'],
      ['Ошибка доставки webhook','post','log'],['Потеря подтверждения ACK','ackagain','ackfail','попытки исчерпаны']
    ];
    const named=document.createElement('optgroup');named.label='Сценарии документа';
    for(const [title,a,b,label] of stories){
      const i=g.edges.findIndex(([from,to,,s])=>from===a&&to===b&&(!label||s===label));
      if(i>=0)named.append(new Option(title,'story:'+i));
    }
    select.append(named);
  }
  const group=document.createElement('optgroup');group.label='Маршрут к выбранному переходу';
  g.edges.forEach(([a,b,,label],i)=>group.append(new Option(g.nodes[a].label+' → '+(label?label+' → ':'')+g.nodes[b].label,String(i))));
  select.append(group);$('playerPanel').hidden=g.id.startsWith('code:');
}
// Breadth-first predecessors avoid enumerating cycles. Every finite walk is also
// available through successive explicit choices, including the same edge again.
function pathTo(starts, accept, filter=()=>true){
  const queue=starts.map(n=>({n,state:initialContext(),prev:null,via:null})),seen=new Set();
  for(let k=0;k<queue.length;k++){
    const item=queue[k],current=item.n;
    if(accept(current,item.state)){
      const path=[];let hop=item;
      while(hop.prev){path.push(hop.via);hop=hop.prev;}
      return {entry:hop.n,path:path.reverse()};
    }
    for(const i of outgoing.get(current)||[]){
      const edge=simulation.edges[i],n=edge[1];
      const state=afterEdge(i,item.state);if(!state||!filter(edge,i))continue;
      const key=n+':'+JSON.stringify(state);
      if(!seen.has(key)){seen.add(key);queue.push({n,state,prev:item,via:i});}
    }
  }
  return null;
}
function nextDelay(){return Number($('playSpeed').value);}
function setActive(i){
  if(simulation.recording){drawRecorded(here);return;}
  if(simulation.bytecode){drawBlock(here);return;}
  const box=$('routeViewport'),node=box.querySelector('#node-'+CSS.escape(here));
  box.querySelector('.node.playing')?.classList.remove('playing');node?.classList.add('playing');
  box.querySelector('.edge.traversed')?.classList.remove('traversed');
  const edge=i==null?null:box.querySelector('#arc-'+i);
  edge?.classList.add('traversed');
  box.querySelector('.packet')?.remove();
  if(edge&&!matchMedia('(prefers-reduced-motion: reduce)').matches){
    const path=edge.querySelector('path');
    if(path){
      const ns='http://www.w3.org/2000/svg',packet=document.createElementNS(ns,'circle'),motion=document.createElementNS(ns,'animateMotion');
      packet.classList.add('packet');packet.setAttribute('r','3.8');motion.setAttribute('path',path.getAttribute('d'));
      motion.setAttribute('dur',Math.min(600,nextDelay()*.8)+'ms');motion.setAttribute('fill','freeze');
      packet.append(motion);edge.append(packet);motion.beginElement();
    }
  }
  if(node){const r=node.getBoundingClientRect(),bx=box.getBoundingClientRect();
    if(r.top<bx.top+10||r.bottom>bx.bottom-10||r.left<bx.left||r.right>bx.right)
      box.scrollBy({top:r.top-bx.top-(bx.height-r.height)/2,left:r.left-bx.left-(bx.width-r.width)/2,behavior:'instant'});
  }
}
function status(s){$('playStatus').textContent=s;}
function launch(start,path,interactive=false){
  resetRun();context=initialContext();origin=here=start;itinerary=[...path];manual=interactive;runState='running';
  $('pauseRoute').disabled=false;$('pauseRoute').textContent='Пауза';
  setActive(null);status('Старт · '+simulation.nodes[here].label);
  $('playHistory').querySelector('ol').replaceChildren();$('playHistory').hidden=false;
  timer=setTimeout(advance,nextDelay());
}
function traverse(i){
  const [a,b,,label]=simulation.edges[i];
  if(a!==here)throw Error('Разрыв маршрута '+a+' → '+b);
  context=afterEdge(i,context);if(!context)throw Error('Недопустимый переход '+a+' → '+b);
  trail.push(i);here=b;setActive(i);
  const msg=simulation.nodes[a].label+' → '+(label?label+' → ':'')+simulation.nodes[b].label;
  const item=document.createElement('li');item.textContent=msg;$('playHistory').querySelector('ol').append(item);
  status('Шаг '+trail.length+' · '+msg);
}
function offer(ids){
  $('playChoices').replaceChildren();runState='choice';$('pauseRoute').disabled=true;
  status('Выберите переход · '+simulation.nodes[here].label);
  for(const i of ids){const [,b,,label]=simulation.edges[i],button=document.createElement('button');
    button.textContent=(label?label+' → ':'')+simulation.nodes[b].label;
    button.onclick=()=>choose(i);$('playChoices').append(button);}
}
function choose(i){
  if(runState!=='choice'||simulation.edges[i][0]!==here)return;
  $('playChoices').replaceChildren();manual=true;runState='running';$('pauseRoute').disabled=false;
  traverse(i);timer=setTimeout(advance,nextDelay());
}
function finish(){
  runState='done';stopTimer();$('pauseRoute').disabled=true;
  lastTrip={start:origin,path:[...trail]};status('Маршрут завершён · '+simulation.nodes[here].label+' · шагов: '+trail.length);
}
function advance(){
  stopTimer();if(runState!=='running')return;
  if(itinerary.length){traverse(itinerary.shift());timer=setTimeout(advance,nextDelay());return;}
  const ids=possible(here,context);
  if(!ids.length||!manual){finish();return;}
  if(ids.length>1){offer(ids);return;}
  traverse(ids[0]);timer=setTimeout(advance,nextDelay());
}
function startSelected(){
  const value=$('scenarioPick').value;
  if(simulation.recording){
    const position=Number($('examplePos').value),start=position+1===recordedSteps.length?0:position;
    return launch(String(start),simulation.edges.map((_,i)=>i).slice(start));
  }
  if(value.startsWith('build:')){
    if(draft?.path.length)return launch(draft.start,draft.path);
    return prepareDraft(value.slice(6));
  }
  if(value.startsWith('manual:'))return launch(value.slice(7),[],true);
  if(value==='auto'){
    const end=n=>simulation.finish?n===simulation.finish:!outgoing.get(n).length;
    const stable=([,,kind])=>kind!=='error'&&kind!=='retry';
    const p=pathTo(entries,end,stable)||pathTo(entries,end);
    if(p)return launch(p.entry,p.path);
    return launch(entries[0],[],true);
  }
  const i=Number(value.replace(/^story:/,'')),[a]=simulation.edges[i],p=pathTo(entries,(n,s)=>n===a&&afterEdge(i,s)!==null);
  if(!p){resetRun();status('Из точки входа переход недостижим в этом графе.');return;}
  launch(p.entry,[...p.path,i],true);
}
$('playRoute').onclick=startSelected;
let draft=null;
function prepareDraft(start){
  resetRun();draft={start,path:[]};editDraft();
}
function editDraft(){
  context=initialContext();here=draft.start;
  for(const i of draft.path){context=afterEdge(i,context);here=simulation.edges[i][1];}
  setActive(draft.path.at(-1));runState='draft';
  status('Ваш сценарий · '+draft.path.length+' шагов · '+simulation.nodes[here].label);
  const controls=$('playChoices');controls.replaceChildren();
  for(const i of possible(here,context)){
    const [,b,,label]=simulation.edges[i],btn=document.createElement('button');
    btn.textContent=(label?label+' → ':'')+simulation.nodes[b].label;
    btn.onclick=()=>{draft.path.push(i);editDraft();};controls.append(btn);
  }
  if(draft.path.length){const undo=document.createElement('button');undo.textContent='↶ Отменить шаг';
    undo.onclick=()=>{draft.path.pop();editDraft();};controls.append(undo);}
}
$('scenarioPick').onchange=()=>{
  resetRun();draft=null;
  if($('scenarioPick').value.startsWith('build:'))prepareDraft($('scenarioPick').value.slice(6));
  else if(simulation.bytecode)drawBlock(entries[0]);
};
$('pauseRoute').onclick=()=>{
  if(runState==='running'){stopTimer();runState='paused';$('pauseRoute').textContent='Продолжить';status('Пауза · '+simulation.nodes[here].label);}
  else if(runState==='paused'){runState='running';$('pauseRoute').textContent='Пауза';advance();}
};
$('replayRoute').onclick=()=>{const trip=trail.length?{start:origin,path:[...trail]}:lastTrip;if(trip)launch(trip.start,trip.path);};
window.addEventListener('hashchange',()=>{if($('map').hidden)resetRun();});
