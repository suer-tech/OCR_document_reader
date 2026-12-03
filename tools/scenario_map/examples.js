let recordingData,recordedSteps=[];
$('examplesToggle').hidden=!data.recordings;
async function openExamples(){
  if(!$('examplesPanel').hidden){showDiagram(shownGraph.id);return;}
  closeCodePanel();const token=++codeEpoch;resetRun();$('playerPanel').hidden=true;
  $('examplesPanel').hidden=false;$('examplesToggle').setAttribute('aria-expanded','true');
  if(!recordingData){
    const bytes=Uint8Array.from(atob(data.recordings),c=>c.charCodeAt(0));
    recordingData=JSON.parse(await new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'))).text());
  }
  if(token!==codeEpoch)return;
  if(recordingData.sha!==data.sha)throw Error('Запись относится к другому коммиту');
  $('routeViewport').hidden=true;$('routeInfo').hidden=true;$('codeViewport').hidden=false;
  document.querySelector('.scale-controls').hidden=true;filterExamples();
}
function filterExamples(){
  const q=$('exampleQuery').value.toLowerCase(),select=$('examplePick');select.replaceChildren();
  for(const name of Object.keys(recordingData.cases)){
    if(name.toLowerCase().includes(q))opt(select,name,name.replace(/^tests\/(services\/)?/,''));
  }
  if(!select.options.length){resetRun();$('playerPanel').hidden=true;$('codeViewport').textContent='Совпадений нет';return;}
  showExample();
}
function showExample(){
  resetRun();lastTrip=null;draft=null;
  const name=$('examplePick').value,events=recordingData.cases[name],scale=$('exampleScale').value;
  recordedSteps=[];let last=null;
  for(const id of events){
    const loc=recordingData.locations[id],group=scale==='component'?loc[0]:scale==='function'?loc[0]+':'+loc[1]:null;
    if(group===null||last!==group)recordedSteps.push(loc);last=group;
  }
  const g={id:'recording',entry:'0',title:name,recording:true,nodes:{},edges:[]};
  recordedSteps.forEach(([file,fn,line],i)=>{
    g.nodes[String(i)]={label:scale==='component'?file.split('/').pop():fn+' · L'+line};
    if(i)g.edges.push([String(i-1),String(i),'flow','']);
  });
  simulation=g;entries=['0'];outgoing=new Map();recordedSteps.forEach((_,i)=>outgoing.set(String(i),i+1<recordedSteps.length?[i]:[]));
  const select=$('scenarioPick');select.replaceChildren(new Option('Запись прошедшего теста · '+recordedSteps.length+' шагов','recorded'));
  $('examplePos').max=String(recordedSteps.length-1);
  $('routeTitle').textContent='Запись теста';$('playerPanel').hidden=false;drawRecorded('0');
}
function drawRecorded(id){
  const i=Number(id),[file,fn,line]=recordedSteps[i];
  $('examplePos').value=id;
  const base=data.repo+'/blob/'+data.sha+'/OCR-document-parser/';
  const name=$('examplePick').value;const test=name.split('::')[0];
  const pane=$('codeViewport');pane.innerHTML='<div class="code-scene"><span class="code-title">'+esc(name)+'</span>'+
    '<div class="code-block"><strong>'+esc(file)+'</strong><br><code>'+esc(fn)+'</code></div>'+
    '<div>Шаг '+(i+1)+' из '+recordedSteps.length+' · <a target="_blank" rel="noopener" href="'+esc(base+'src/'+file+'#L'+line)+'">L'+line+' ↗</a></div>'+
    '<a href="'+esc(base+test)+'" target="_blank" rel="noopener">Исходник теста ↗</a></div>';
}
$('examplesToggle').onclick=openExamples;$('exampleQuery').oninput=filterExamples;
$('examplePick').onchange=showExample;$('exampleScale').onchange=showExample;
$('examplePos').oninput=()=>{resetRun();drawRecorded($('examplePos').value);};
