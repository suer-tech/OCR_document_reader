// Pre-render on the local machine. The delivered HTML contains only SVG.
const fs = require('node:fs');
const { instance } = require('@viz-js/viz');

const palette = {
  step: ['#14252c', '#568688'], decision: ['#32291d', '#dda34c'],
  end: ['#11322d', '#65c9ae'], fail: ['#351f27', '#df898a']
};
const edges = {flow: '#84abae', retry: '#e9b361', error: '#e48b93'};
const q = JSON.stringify;
function wrap(text, width) {
  const lines = [''];
  for (const word of text.split(' ')) {
    const index = lines.length - 1;
    if (lines[index] && lines[index].length + word.length >= width) lines.push(word);
    else lines[index] += (lines[index] ? ' ' : '') + word;
  }
  return lines.join('\n');
}
function dot(graph) {
  const overview = {
    in:[0,3.4], q:[2.8,3.4], w:[5.6,3.4], busy:[4.2,4.45],
    txt:[7.9,1.65], rt:[5.6,1.65], ex:[2.8,1.65], fault:[0,1.65],
    failed:[0,0], db:[2.8,0], out:[5.6,0.35], cb:[5.6,-0.65]
  };
  const fixed = graph.id === 'overview';
  const parts = ['digraph G {',
    'graph [bgcolor="transparent", pad="0.22", nodesep="0.40", ranksep="0.44", outputorder="edgesfirst", fontname="Arial", splines=polyline];',
    'node [fontname="Arial", fontsize=13, margin="0.18,0.10", fontcolor="#f5eee4", penwidth=1.5];',
    'edge [fontname="Arial", fontsize=10, arrowsize=0.7, penwidth=1.4];'];
  for (const [id,n] of Object.entries(graph.nodes)) {
    const [fill,stroke] = palette[n.kind];
    const shape = {step:'box',decision:'diamond',end:'oval',fail:'octagon'}[n.kind];
    const position = fixed ? `,pos="${overview[id].join(',')}!",pin=true` : '';
    const width = fixed && n.kind==='decision' ? 12 : 20;
    parts.push(`${id} [id="node-${id}",label=${q(wrap(n.label,width))},shape=${shape},style="rounded,filled",fillcolor="${fill}",color="${stroke}"${position}];`);
  }
  if(graph.id.startsWith('code:')) parts.push('rankdir=LR;');
  for (const [i,[a,b,type,label]] of graph.edges.entries()) {
    parts.push(`${a} -> ${b} [id="arc-${i}",label=${q(wrap(label,24))},color="${edges[type]}",fontcolor="${edges[type]}",style="${type==='retry'?'dashed':'solid'}"];`);
  }
  for (const ids of graph.ranks) parts.push('{rank=same; '+ids.join(';')+';}');
  return parts.join('\n')+'\n}';
}
(async () => {
  const viz = await instance();
  const routes = JSON.parse(fs.readFileSync(0,'utf8'));
  const diagrams = routes.map(graph => {
    const svg = viz.renderString(dot(graph), {format:'svg', engine:graph.id==='overview'?'neato':'dot'});
    return svg.slice(svg.indexOf('<svg'));
  });
  process.stdout.write(JSON.stringify(diagrams));
})().catch(err => {console.error(err); process.exitCode = 1;});
