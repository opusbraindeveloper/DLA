import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {test} from 'node:test';

// Import as a module without requiring package.json or a browser DOM.
const source = await readFile(new URL('../drive_downloader/static/app.js', import.meta.url), 'utf8');
const i18nSource = await readFile(new URL('../drive_downloader/static/i18n.js',import.meta.url),'utf8');
const i18nURL = `data:text/javascript;base64,${Buffer.from(i18nSource).toString('base64')}`;
const mediaSource = await readFile(new URL('../drive_downloader/static/media.js',import.meta.url),'utf8');
const mediaURL = `data:text/javascript;base64,${Buffer.from(mediaSource.replace("'./i18n.js'",JSON.stringify(i18nURL))).toString('base64')}`;
const ui = await import(`data:text/javascript;base64,${Buffer.from(source.replace("'./i18n.js'",JSON.stringify(i18nURL)).replace("'./media.js'",JSON.stringify(mediaURL))).toString('base64')}`);

(await import(i18nURL)).setLocale('es');

test('unknown and zero volumes remain distinct', () => {
  assert.equal(ui.formatBytes(null), 'Desconocido');
  assert.equal(ui.formatBytes(undefined), 'Desconocido');
  assert.equal(ui.formatBytes(-1), 'Desconocido');
  assert.equal(ui.formatBytes(0), '0 B');
  assert.equal(ui.formatBytes(1024), '1 KiB');
  assert.match(ui.totalSize({total_bytes:null, known_total_bytes:1024}), /1 KiB conocidos.*sin determinar/);
});
test('progress stays bounded and does not invent an unknown denominator', () => {
  assert.equal(ui.fraction(100, null), null);
  assert.equal(ui.fraction(100, 0), null);
  assert.equal(ui.fraction(250, 100), 1);
  assert.equal(ui.fraction(-10, 100), 0);
  assert.equal(ui.fraction(50, 100), .5);
});
test('ETA is unavailable until traversal, total, state and speed permit it', () => {
  const job = {state:'running',index_complete:true,total_bytes:1000,completed_bytes:500,speed:100};
  assert.equal(ui.eta(job), '5 s');
  assert.equal(ui.eta({...job,downloaded_bytes:900}), '1 s');
  assert.equal(ui.transferred({...job,downloaded_bytes:900}),900);
  for (const change of [{speed:0},{total_bytes:null},{index_complete:false},{state:'paused'}]) assert.equal(ui.eta({...job,...change}), '—');
  assert.equal(ui.eta({...job,completed_bytes:2000}), '0 s');
});
test('chart uses only real recent samples, supporting seconds and milliseconds', () => {
  assert.deepEqual(ui.historyWindow([{t:900,speed:10},{t:950,speed:200},{t:990,speed:-1},{t:1100,speed:30}],1000), [{t:950,speed:200},{t:990,speed:0}]);
  assert.deepEqual(ui.historyWindow([{t:1700000000000,speed:10}],1700000000), [{t:1700000000,speed:10}]);
  assert.deepEqual(ui.historyWindow(null,1000), []);
});
test('paired transfers show received bytes and ETA from the same tracks', () => {
  const job = {state:'running',index_complete:true,total_files:1,completed_files:0,downloaded_bytes:0,total_bytes:null,speed:100,
    track_progress:{bytes:500,total_bytes:1000,assembling:false}};
  assert.equal(ui.transferred(job),500);
  assert.equal(ui.jobProgress(job),.5);
  assert.equal(ui.eta(job),'5 s');
  assert.equal(ui.jobProgress({...job,track_progress:{...job.track_progress,total_bytes:null}}),null);
  assert.equal(ui.eta({...job,track_progress:{...job.track_progress,assembling:true}}),'—');
});
test('untrusted names and errors are escaped before HTML insertion', () => {
  assert.equal(ui.escapeHTML('<img src=x onerror="alert(1)">&\''), '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;&amp;&#39;');
});
test('manifest request window is bounded to 100 files', () => {
  assert.equal(ui.PAGE_SIZE,100);
  assert.match(source, /result\.items\.slice\(0, PAGE_SIZE\)/);
  assert.match(source, /if \(pollBusy \|\| stopped \|\| document\.hidden\) return/);
});
test('all POST operations send JSON including bodyless controls and picker', () => {
  for (const path of ['/pick-directory','/jobs/id/cancel','/jobs/id/pause','/jobs/id/resume']) {
    const options = ui.requestOptions({method:'POST'});
    assert.equal(options.body,'{}',path);
    assert.equal(options.headers['Content-Type'],'application/json',path);
  }
  assert.deepEqual(ui.requestOptions({method:'POST',body:'{"source":"x"}',headers:{'X-Test':'yes'}}), {method:'POST',body:'{"source":"x"}',headers:{'Content-Type':'application/json','X-Test':'yes'}});
  assert.equal(ui.requestOptions().body,undefined);
});
test('queue retains retryable errors while history includes every terminal outcome', () => {
  const jobs = ['running','ready','paused','failed','cancelled','completed'].map((state,id) => ({state,id}));
  assert.deepEqual(ui.visibleJobs(jobs).map(j => j.state),['running','ready','paused','failed']);
  assert.deepEqual(ui.visibleJobs(jobs,'history').map(j => j.state),['failed','cancelled','completed']);
});
test('index traversal keeps progress provisional and failed indexing explicit', () => {
  const job = {state:'running',index_complete:false,total_bytes:1024,downloaded_bytes:1024,completed_files:2,total_files:2};
  assert.equal(ui.jobProgress(job),null);
  assert.equal(ui.jobProgress({...job,state:'completed'}),null);
  assert.equal(ui.jobProgress({...job,index_complete:true}),1);
  assert.equal(ui.stateLabel(job),'Descargando e indexando');
  assert.equal(ui.stateLabel({...job,index_state:'failed'}),'Error de recorrido');
  assert.equal(ui.stateLabel({...job,state:'ready',index_complete:true}),'Lista para iniciar');
});
test('future provider backoff shows automatic waiting only without active transfers', () => {
  const job = {state:'running',index_complete:true,retry_at:2000,active:[]};
  assert.equal(ui.waitingForRetry(job,1000),true);
  assert.equal(ui.stateLabel(job,1000),'Esperando reintento automático');
  assert.equal(ui.retryNotice(job,1000),`Espera temporal del origen · reintento automático: ${new Date(2000000).toLocaleString('es-ES')}. Puedes pausar o cancelar la descarga.`);
  for (const change of [{retry_at:1000},{retry_at:999},{retry_at:null},{retry_at:Infinity},{retry_at:'invalid'},{state:'paused'},{state:'cancelled'},{state:'failed'},{active:[{path:'still-downloading'}]}]) {
    assert.equal(ui.waitingForRetry({...job,...change},1000),false);
    assert.equal(ui.retryNotice({...job,...change},1000),'');
  }
  assert.equal(ui.stateLabel({...job,active:[{path:'still-downloading'}]},1000),'Descargando');
  assert.equal(ui.stateLabel({...job,index_complete:false},1000),'Esperando reintento automático');
  assert.equal(ui.stateLabel({...job,index_state:'failed'},1000),'Error de recorrido');
});
test('provider waiting suppresses ETA even when the last speed is nonzero', () => {
  const job = {state:'running',index_complete:true,total_bytes:1000,downloaded_bytes:500,speed:100,retry_at:Date.now()/1000+3600,active:[]};
  assert.equal(ui.eta(job),'—');
  assert.equal(ui.eta({...job,active:[{path:'still-downloading'}]}),'5 s');
});
test('temporary indexing failure shows automatic retry without claiming a download', () => {
  const job = {state:'indexing',retry_at:2000,active:[]};
  assert.equal(ui.waitingForRetry(job,1000),true);
  assert.equal(ui.stateLabel(job,1000),'Esperando reintento automático');
  assert.equal(ui.waitingForRetry({...job,active:[{}]},1000),false);
});
test('batch input trims empty lines, preserves order, and enforces count and byte bounds', () => {
  assert.deepEqual(ui.sourceLines(' \n https://a.test/a \r\n\nhttps://b.test/\n'),['https://a.test/a','https://b.test/']);
  assert.deepEqual(JSON.parse(ui.batchPayload(['https://a.test/'],{name:'Name'})),{name:'Name',sources:['https://a.test/']});
  assert.throws(() => ui.batchPayload([]),/1 y 50/);
  assert.throws(() => ui.batchPayload(Array(51).fill('https://a.test/')),/1 y 50/);
  assert.throws(() => ui.batchPayload(['https://a.test/'],{name:'é'.repeat(33000)}),/64 KiB/);
  assert.doesNotThrow(() => ui.batchPayload(Array(50).fill('https://a.test/')));
});
test('batch selections exclude invalid and duplicate rows even if selected externally', () => {
  const items = [{index:0,source:'a',valid:true,duplicate_of:null},{index:1,source:'b',valid:false},{index:2,source:'a',valid:true,duplicate_of:0},{index:3,source:'c',valid:true,existing_job_id:'saved'}];
  assert.deepEqual(ui.selectedBatchSources(items,new Set([0,1,2,3])),['a','c']);
  assert.deepEqual(ui.selectedBatchSources(items,new Set([3])),['c']);
  assert.match(ui.batchItemDescription(items[2]),/Duplicado del enlace 1/);
  assert.match(ui.batchItemDescription({...items[3],provider:'http',kind:'file'}),/Formato reconocido.*HTTP.*Archivo.*existente/);
  assert.equal(ui.batchItemDescription({valid:false,error:'<invalid>'}),'<invalid>');
});
test('saved groups filter queue and history using unique persisted job ids', () => {
  const jobs = [{id:'a',state:'running'},{id:'b',state:'completed'},{id:'c',state:'cancelled'},{id:'outside',state:'ready'}];
  const batch = {items:[{job_id:'a',status:'created'},{job_id:'b',status:'reused'},{job_id:'a',status:'duplicate'},{status:'error',error:'failed'},{job_id:'c'}]};
  assert.deepEqual([...ui.batchJobIds(batch)],['a','b','c']);
  assert.deepEqual(ui.visibleJobs(ui.groupJobs(jobs,batch)).map(j => j.id),['a']);
  assert.deepEqual(ui.visibleJobs(ui.groupJobs(jobs,batch),'history').map(j => j.id),['b','c']);
  assert.equal(ui.groupJobs(jobs,null),jobs,'no available snapshot preserves all projects');
  assert.deepEqual(ui.groupJobs(jobs,{items:[]}),[],'a successfully loaded empty group is empty');
});
test('priority options preserve valid custom priorities and expose real scheduler values', () => {
  assert.match(ui.priorityOptions(),/<option value="0" selected>Normal \(0\)/);
  assert.match(ui.priorityOptions(5),/<option value="5" selected>Alta \(5\)/);
  assert.match(ui.priorityOptions(10),/<option value="10" selected>Urgente \(10\)/);
  assert.match(ui.priorityOptions(3),/<option value="3" selected>Personalizada \(3\)/);
  assert.doesNotMatch(ui.priorityOptions('<img>'),/<img>/);
});
test('group action notices distinguish partial errors and skipped cancelled jobs', () => {
  const notice = ui.groupActionNotice({partial:true,items:[{status:'ok'},{status:'error'},{status:'skipped',state:'cancelled'}]},'start');
  assert.equal(notice.warning,true);
  assert.match(notice.message,/Acciones aplicadas: 1; con error: 1; omitidos: 1/);
  assert.match(notice.message,/Proyecto que sigue cancelado: 1.*Reintentar descargas/);
  assert.equal(ui.groupActionNotice({items:[{status:'skipped',state:'cancelled'}]},'start').warning,true);
  assert.match(ui.groupActionNotice({partial:true,items:[]},'pause').message,/resultado parcial/);
  assert.deepEqual(ui.groupActionNotice({items:[{status:'ok'}]},'cancel'),{message:'Acciones aplicadas: 1; con error: 0; omitidos: 0. Los archivos guardados se conservan.',warning:false});
  assert.deepEqual(ui.groupActionNotice({created_count:1,partial:true,items:[{status:'created'},{status:'reused'},{status:'error'}]},'retry-creation'),{message:'Proyectos nuevos: 1; errores de creación pendientes: 1.',warning:true});
});
test('report download clicks a local blob URL then releases it', async () => {
  const events = [], blob = new Blob(['{"safe":true}']);
  const anchor = {click() { events.push(['click',this.href,this.download]); },remove() {events.push(['remove']);}};
  const doc = {createElement(tag) {assert.equal(tag,'a'); return anchor;},body:{append(value) {assert.equal(value,anchor);events.push(['append']);}}};
  const urls = {createObjectURL(value) {assert.equal(value,blob);return 'blob:local-report';},revokeObjectURL(value) {events.push(['revoke',value]);}};
  ui.saveBlob(blob,'grupo-safe.jsonl',doc,urls);
  assert.deepEqual(events,[['append'],['click','blob:local-report','grupo-safe.jsonl'],['remove']]);
  await new Promise(resolve => setTimeout(resolve,1050));
  assert.deepEqual(events.at(-1),['revoke','blob:local-report']);
});
test('group exports use authenticated API fetch and cancellation requires explicit confirmation', () => {
  assert(source.includes("/export-ticket`,{method:'POST',body:'{}'}"));
  assert(source.includes('startReportDownload(ticket.path);'));
  assert.match(source,/'X-App-Token':token/);
  assert.doesNotMatch(source,/href\s*=.*(?:\?token|\/api\/batches)/);
  assert.match(source,/group-cancel-dialog[\s\S]*?dialog\.returnValue === 'confirm'/);
  assert.match(source,/group-select'\)\.addEventListener\('change',[\s\S]*?selectionGeneration\+\+; requestedSelection = null/);
});

test('full reports delegate to a local download without constructing a Blob', () => {
  const events = [], ticket = '/exports/' + 'a'.repeat(48);
  const link = {click(){events.push([this.href,this.download]);},remove(){events.push('removed');}};
  const doc = {createElement(tag){assert.equal(tag,'a'); return link;},body:{append(){}}};
  for (const value of [null, 'https://outside.example'+ticket, '//outside.example'+ticket,
                         ticket+'?x=1',ticket+'#x',ticket+'\n',ticket.slice(0,-1)]) {
    assert.throws(() => ui.startReportDownload(value, doc));
  }
  assert.deepEqual(events,[]);
  ui.startReportDownload(ticket,doc);
  const support = '/exports/support/' + 'b'.repeat(48);
  ui.startReportDownload(support,doc);
  assert.deepEqual(events,[[ticket,'dla-batch.jsonl'],'removed',[support,'dla-support.json'],'removed']);
  assert(source.includes("api('/support/export-ticket',{method:'POST',body:'{}'})"));
});

test('library includes completed projects only and searches names and destinations', () => {
  const jobs = [
    {id:'one',state:'completed',name:'Álbum',destination:'/downloads/photos',provider:'google-drive',created:1,total_bytes:100},
    {id:'two',state:'completed',name:'Backup',destination:'/downloads/archive',provider:'http',created:3,total_bytes:20},
    {id:'pending',state:'running',name:'Photos',provider:'http',created:4,total_bytes:1000},
    {id:'failed',state:'failed',name:'Failed',created:5},
    {id:'cancelled',state:'cancelled',created:6}
  ];
  assert.deepEqual(ui.visibleJobs(jobs,'library').map(job => job.id),['one','two']);
  assert.deepEqual(ui.libraryJobs(jobs).map(job => job.id),['two','one']);
  assert.deepEqual(ui.libraryJobs(jobs,{search:'PHOTOS'}).map(job => job.id),['one']);
  assert.deepEqual(ui.libraryJobs(jobs,{provider:'http'}).map(job => job.id),['two']);
  assert.deepEqual(ui.libraryJobs(jobs,{sort:'name'}).map(job => job.id),['one','two']);
  assert.deepEqual(ui.libraryJobs(jobs,{sort:'size'}).map(job => job.id),['one','two']);
  assert.equal(jobs[0].id,'one','sorting must not mutate the polled snapshot');
});
test('library offers Dropbox and filters completed Dropbox projects', async () => {
  const html = await readFile(new URL('../drive_downloader/static/index.html',import.meta.url),'utf8');
  const options = html.match(/<select id="library-provider">([\s\S]*?)<\/select>/)?.[1];
  assert.match(options,/<option value="dropbox">Dropbox<\/option>/);
  const shared = {id:'shared',state:'completed',provider:'dropbox'};
  const direct = {id:'direct',state:'completed',provider:'http'};
  assert.deepEqual(ui.libraryJobs([shared,direct],{provider:'dropbox'}),[shared]);
  assert.equal(ui.providerLabel(shared),'Dropbox');
});
test('preference defaults preserve valid settings without coercing invalid concurrency', () => {
  assert.deepEqual(ui.preferenceDefaults(),{default_destination:'',default_concurrency:4,reduced_motion:false,locale:'en'});
  assert.deepEqual(ui.preferenceDefaults({default_destination:'/tmp/downloads',default_concurrency:2,reduced_motion:true}),{default_destination:'/tmp/downloads',default_concurrency:2,reduced_motion:true,locale:'en'});
  for (const value of [true,'2',0,9,1.5,null]) assert.equal(ui.preferenceDefaults({default_concurrency:value}).default_concurrency,4);
  assert.equal(ui.preferenceDefaults({default_destination:12,reduced_motion:'true'}).default_destination,'');
  assert.equal(ui.preferenceDefaults({reduced_motion:'true'}).reduced_motion,false);
});
test('product navigation invalidates late intent and discovery opens the existing review dialog', async () => {
  const html = await readFile(new URL('../drive_downloader/static/index.html',import.meta.url),'utf8');
  for (const name of ['discover','queue','library','history','settings']) assert.match(html,new RegExp(`id="${name}-view"`));
  assert.match(html,/data-i18n="hero_one">DownLoad Anything/);
  assert.match(source,/viewSelections\.set\(view,selected\); selectionGeneration\+\+; requestedSelection = null/);
  assert.match(source,/\$\('discover-form'\)\.onsubmit[\s\S]*?api\('\/source\/review'/);
  assert.match(source,/\$\('destination'\)\.value = preferences\.default_destination/);
  assert.match(source,/\$\('concurrency'\)\.value = preferences\.default_concurrency/);
  assert.match(source,/api\('\/preferences',\{method:'POST'/);
  assert.match(source,/esc\(job\.destination/);
  assert.match(source,/esc\(job\.name/);
});

test('selection edits require a complete stopped index and server permission', () => {
  const job = {state:'paused',index_complete:true,index_active:false,active:[]};
  assert.equal(ui.selectionEditable(job,{editable:true}),true);
  assert.equal(ui.selectionEditable({...job,state:'completed'},{editable:true}),true,'completed projects may be reviewed without starting them');
  for (const state of ['running','indexing','checking']) assert.equal(ui.selectionEditable({...job,state},{editable:true}),false);
  for (const change of [{index_complete:false},{index_active:true},{active:[{}]}]) assert.equal(ui.selectionEditable({...job,...change},{editable:true}),false);
  assert.equal(ui.selectionEditable(job,{editable:false}),false);
  assert.equal(ui.selectionEditable(job,null),false);
});
test('selection summary distinguishes known bytes, unknown sizes and provisional counts', () => {
  assert.equal(ui.selectionSummary({selected_count:3,total_count:5,selected_known_bytes:1024,selected_unknown_count:2,index_complete:true}),'3 seleccionados de 5 archivos · 1 KiB conocidos · 2 con tamaño desconocido');
  assert.match(ui.selectionSummary({selected_count:0,total_count:4,index_complete:false}),/0 seleccionados de 4.*0 B conocidos.*0 con tamaño desconocido.*índice provisional/);
});
test('folder breadcrumbs preserve paths and recursive payloads distinguish filtered scope', () => {
  assert.deepEqual(ui.folderBreadcrumbs(''),[{name:'Raíz',path:''}]);
  assert.deepEqual(ui.folderBreadcrumbs('a/b & <c>'),[{name:'Raíz',path:''},{name:'a',path:'a'},{name:'b & <c>',path:'a/b & <c>'}]);
  assert.deepEqual(ui.folderSelectionPayload(false,'a/b'),{selected:false,folder:'a/b'});
  assert.deepEqual(ui.folderSelectionPayload(true,'a','invoice','.pdf'),{selected:true,folder:'a',search:'invoice',extension:'.pdf'});
  assert.deepEqual(ui.folderSelectionPayload(true,''),{selected:true,folder:''});
});
test('tree rows escape paths, represent mixed folders and disable unsafe edits', () => {
  const folder = {kind:'folder',name:'<img onerror=x>',path:'a/" onclick="x',selected:null};
  const markup = ui.treeRowMarkup(folder,0,true);
  assert.match(markup,/Selección parcial/);
  assert.match(markup,/&lt;img onerror=x&gt;/);
  assert.match(markup,/data-tree-folder="a\/&quot; onclick=&quot;x"/);
  assert.doesNotMatch(markup,/<img|data-tree-folder="a\/"/);
  assert.match(ui.treeRowMarkup({...folder,selectable:false},0,true),/disabled/);
  assert.match(ui.treeRowMarkup(folder,0,false),/disabled/);
  const file = ui.treeRowMarkup({kind:'file',name:'zero',path:'zero',size:0,selected:false,state:'pending'},1,true);
  assert.match(file,/0 B/); assert.match(file,/Excluido de la descarga/); assert.doesNotMatch(file,/data-tree-folder/);
});
test('tree reads and selection writes guard job, folder, generation and mutation state', () => {
  assert.match(source,/result\.items\.slice\(0,PAGE_SIZE\)/);
  assert.match(source,/id !== selected \|\| generation !== treeGeneration \|\| request !== treeRequest \|\| folder !== treeState\(\)\?\.folder/);
  assert.match(source,/\/selection`,\{method:'POST',body:JSON\.stringify\(payload\)\}/);
  assert.match(source,/checkbox\.indeterminate = state\.items/);
  assert.match(source,/state\.items = \[\]; treeGeneration\+\+/);
});
