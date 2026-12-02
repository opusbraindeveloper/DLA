import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {test} from 'node:test';

const assets = new URL('../drive_downloader/static/', import.meta.url);
const dataURL = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const i18n = dataURL(await readFile(new URL('i18n.js',assets),'utf8'));
const media = dataURL((await readFile(new URL('media.js',assets),'utf8')).replace("'./i18n.js'",JSON.stringify(i18n)));
const app = (await readFile(new URL('app.js',assets),'utf8')).replace("'./i18n.js'",JSON.stringify(i18n))
  .replace("'./media.js'",JSON.stringify(media));
const html = await readFile(new URL('index.html',assets),'utf8');

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise,resolve};
}
const result = (status, data) => ({ok:status===200,status,json:async()=>data});
const error = (code,message) => result(400,{error_code:code,error:message});

async function mount(test, fetch) {
  const elements = new Map(), timers = new Map();
  const downloads = [];
  let timerId = 0, cardId = 0, poll;
  function element(id) {
    if (elements.has(id)) return elements.get(id);
    const attrs = new Map(), events = new Map();
    const node = {
      id, value:'', textContent:'', hidden:false, disabled:false, open:false, dataset:{}, style:{},
      classList:{toggle(){},add(){},remove(){}},
      addEventListener(name,handler){events.set(name,handler);},
      fire(name,options={}){return events.get(name)?.({preventDefault(){},...options});},
      setAttribute(name,value){attrs.set(name,value);},
      getAttribute(name){return attrs.get(name) ?? null;},
      removeAttribute(name){attrs.delete(name);},
      replacements:[],
      replaceChildren(text){this.textContent=text;this.replacements.push(text);},
      focus(){document.activeElement=this;},
      showModal(){this.open=true;},
      close(){this.open=false;this.fire('close');},
      contains(){return false;},
      closest(){return null;},
      insertAdjacentHTML(){},
      getContext(){return null;},
      querySelectorAll(){return [];},
      getClientRects(){return [];},
    };
    const tag = html.match(new RegExp(`<[^<>]*\\bid="${id}"[^<>]*>`))?.[0];
    const description = tag?.match(/aria-describedby="([^"]+)"/)?.[1];
    if (description) attrs.set('aria-describedby',description);
    elements.set(id,node);
    if (id==='jobs') {
      node.children=[];
      node.moves=0;
      node.contains=child=>node.children.includes(child);
      Object.defineProperty(node,'firstElementChild',{get:()=>node.children[0] || null});
      node.insertBefore=(child,next)=>{
        node.moves++;
        child.remove();
        const offset=next===null ? node.children.length : node.children.indexOf(next);
        assert(offset>=0);
        node.children.splice(offset,0,child);
      };
    }
    if (id==='job-card') node.content={firstElementChild:{cloneNode(){
      const button=element(`cloned-job-card-${++cardId}`), list=element('jobs');
      const parts=new Map();
      button.querySelector=selector=>{
        if (!parts.has(selector)) parts.set(selector,element(`${button.id}-${selector}`));
        return parts.get(selector);
      };
      button.closest=selector=>selector==='[data-job]' ? button : null;
      button.remove=()=>{
        const index=list.children.indexOf(button);
        if (index<0) return;
        list.children.splice(index,1);
        if (document.activeElement===button) document.activeElement=document.body;
      };
      Object.defineProperty(button,'nextElementSibling',{get:()=>list.children[list.children.indexOf(button)+1] || null});
      return button;
    }}};
    return node;
  }
  const document = {
    getElementById:element, documentElement:element('document-element'), body:element('body'),
    activeElement:element('body'), querySelectorAll:()=>[], addEventListener(){},
    createElement(tag) {
      assert.equal(tag,'a');
      return {click(){downloads.push({filename:this.download,path:this.href});},remove(){}};
    },
  };
  document.body.append = () => {};
  const previous = new Map();
  for (const [key,value] of Object.entries({
    document, window:{addEventListener(){}}, location:{hash:'#token=fixture',pathname:'/',search:''},
    sessionStorage:new Map(), history:{replaceState(){}},
    fetch:(path,options)=>path==='/api/health' ? Promise.resolve(result(503,{})) : fetch(path,options),
    setInterval:fn=>{poll=fn;return 0;},
    setTimeout:(fn,delay)=>{timers.set(++timerId,{fn,delay});return timerId;},
    clearTimeout:id=>timers.delete(id),
  })) {
    previous.set(key,Object.getOwnPropertyDescriptor(globalThis,key));
    Object.defineProperty(globalThis,key,{value,configurable:true,writable:true});
  }
  globalThis.sessionStorage.setItem=()=>{};
  globalThis.sessionStorage.getItem=()=>null;
  test.after(()=>{
    for (const [key,property] of previous) {
      if (property) Object.defineProperty(globalThis,key,property);
      else delete globalThis[key];
    }
  });
  await import(dataURL(app + `\n// ${test.name}`));
  return {element, downloads, poll, runTimer(delay){
    const entry = [...timers].find(([,timer])=>timer.delay===delay);
    assert(entry,`missing timer for ${delay} ms`);
    timers.delete(entry[0]);
    return entry[1].fn();
  }};
}

async function reviewFixture($) {
  $('new-job').onclick();
  $('discover-source').value = 'https://fixture.example/item';
  await $('discover-form').onsubmit({preventDefault(){}});
  assert.equal($('create-dialog').open,true);
}

test('Settings requests an authenticated ticket and opens the support attachment',async test=>{
  const ticket = `/exports/support/${'a'.repeat(48)}`;
  const {element:$, downloads} = await mount(test,async (path,options)=>{
    assert.equal(path,'/api/support/export-ticket');
    assert.equal(options.method,'POST');
    assert.equal(options.headers['X-App-Token'],'fixture');
    assert($('export-support').disabled);
    return result(200,{path:ticket});
  });
  assert.equal($('export-support').getAttribute('aria-describedby'),'support-description');
  await $('export-support').onclick();
  assert.equal($('export-support').disabled,false);
  assert.equal($('support-error').hidden,true);
  assert.deepEqual(downloads,[{filename:'dla-support.json',path:ticket}]);
});

test('a submitted destination error is connected to the field and cleared when that field changes',async test=>{
  const {element:$} = await mount(test,async path=>{
    if (path==='/api/source/review') return result(200,{kind:'source',provider:'http',name:'file'});
    assert.equal(path,'/api/jobs');
    return error('destination_absolute','Enter an absolute path.');
  });
  await reviewFixture($);
  $('destination').value='relative';
  await $('create-form').onsubmit({preventDefault(){}});
  assert.equal($('create-error').textContent,'Enter an absolute path.');
  assert.equal($('create-error').hidden,false);
  assert.equal($('destination').getAttribute('aria-invalid'),'true');
  assert.equal($('destination').getAttribute('aria-describedby'),'destination-instructions disk-info create-error');
  assert.equal($('source').getAttribute('aria-invalid'),null);
  $('source').fire('input');
  assert.equal($('create-error').hidden,false);
  $('destination').fire('input');
  assert.equal($('create-error').hidden,true);
  assert.equal($('destination').getAttribute('aria-invalid'),null);
  assert.equal($('destination').getAttribute('aria-describedby'),'destination-instructions disk-info');

  $('discover-source').value='  ';
  await $('discover-form').onsubmit({preventDefault(){}});
  assert.equal($('discover-source').getAttribute('aria-invalid'),'true');
  assert.equal($('discover-source').getAttribute('aria-describedby'),'discover-help discover-error');
  $('discover-source').fire('input');
  assert.equal($('discover-source').getAttribute('aria-describedby'),'discover-help');
});

test('old destination checks and submissions cannot mark a reopened dialog',async test=>{
  const oldDisk=deferred(), newDisk=deferred(), submitted=deferred();
  const {element:$,runTimer} = await mount(test,path=>{
    if (path==='/api/source/review') return result(200,{kind:'source',provider:'http',name:'file'});
    if (path==='/api/disk?path=%2Fold') return oldDisk.promise;
    if (path==='/api/disk?path=%2Fnew') return newDisk.promise;
    assert.equal(path,'/api/jobs');
    return submitted.promise;
  });
  await reviewFixture($);
  $('destination').value='/old';
  $('destination').fire('input');
  const first=runTimer(500);
  $('destination').value='/new';
  $('destination').fire('input');
  const second=runTimer(500);
  oldDisk.resolve(error('destination_unavailable','Old destination failed.'));
  await first;
  assert.equal($('disk-info').textContent,'');
  newDisk.resolve(result(200,{free:1024,total:2048}));
  await second;
  assert.match($('disk-info').textContent,/1 KiB/);

  const previous=$('create-form').onsubmit({preventDefault(){}});
  $('create-dialog').close();
  await reviewFixture($);
  $('destination').value='/new';
  submitted.resolve(error('destination_unavailable','This was the old dialog.'));
  await previous;
  assert.equal($('create-dialog').open,true);
  assert.equal($('create-error').hidden,true);
  assert.equal($('destination').getAttribute('aria-invalid'),null);
});

test('the shared Review button submits a large gallery selection as one download',async test=>{
  const items = [
    {name:'image.gif',kind:'image',url:'https://fixture.example/image.gif'},
    ...Array.from({length:74},(_,i)=>({name:`video-${i}.mp4`,kind:'video',url:`https://fixture.example/video-${i}.mp4`})),
  ];
  const submissions = [];
  const {element:$} = await mount(test,(path,options)=>{
    if (path==='/api/gallery/download') {
      submissions.push(JSON.parse(options.body));
      return result(200,{id:'gallery-project'});
    }
    if (path==='/api/jobs') return result(200,[]);
    assert.equal(path,'/api/source/review');
    assert.deepEqual(JSON.parse(options.body),{source:'https://fixture.example/album'});
    return result(200,{kind:'gallery',title:'Album',review_id:'gallery-fixture',items});
  });
  $('new-job').onclick();
  $('discover-source').value = 'https://fixture.example/album';
  await $('discover-form').onsubmit({preventDefault(){}});
  assert.equal($('gallery-panel').hidden,false);
  assert.equal($('gallery-title').textContent,'Album');
  assert.match($('gallery-items').innerHTML,/image\.gif/);
  assert.match($('gallery-items').innerHTML,/video-73\.mp4/);
  assert.equal($('create-dialog').open,false);
  const indices = items.map((_,i)=>i);
  for (const index of indices) $('gallery-items').onchange({target:{closest:()=>({value:String(index),checked:true})}});
  await $('gallery-review').onclick();
  assert.equal($('create-dialog').open,true);
  $('destination').value = '/test/downloads';
  await $('create-form').onsubmit({preventDefault(){}});
  assert.deepEqual(submissions,[{review_id:'gallery-fixture',indices,destination:'/test/downloads',concurrency:4,name:''}]);
  assert.equal($('create-dialog').open,false);
});

test('closing destination review returns focus to the button that started the async review',async test=>{
  const {element:$} = await mount(test,path=>{
    assert.equal(path,'/api/source/review');
    return result(200,{kind:'source',provider:'http',name:'file'});
  });
  const review = $('discover-review');
  review.isConnected = true;
  let disabled = false;
  Object.defineProperty(review,'disabled',{
    get:()=>disabled,
    set(value){
      disabled = value;
      if (value && document.activeElement === review) document.body.focus();
    },
  });
  $('new-job').onclick();
  $('discover-source').value = 'https://fixture.example/file';
  review.focus();
  await $('discover-form').onsubmit({preventDefault(){}});
  assert.equal(document.activeElement.id,'create-title');
  $('create-dialog').fire('cancel');
  assert.equal($('create-dialog').open,false);
  assert.equal(document.activeElement.id,review.id);
});

test('a failed source review gives a status and leaves the download dialog closed',async test=>{
  const message = 'The server returned HTTP 403 while reviewing the link.';
  const {element:$} = await mount(test,path=>{
    assert.equal(path,'/api/source/review');
    return error('source_review_http',message);
  });
  $('new-job').onclick();
  $('discover-source').value = 'https://fixture.example/album';
  await $('discover-form').onsubmit({preventDefault(){}});
  assert.equal($('discover-error').textContent,message);
  assert.equal($('discover-error').hidden,false);
  assert.equal($('create-dialog').open,false);
  assert.equal($('discover-review').disabled,false);
});

test('Library confirms before posting the completed project version and moves focus to Downloads',async test=>{
  const job = {id:'library-project',name:'Library fixture',state:'completed',provider:'http',
    index_complete:1,completed_files:1,total_files:1,total_bytes:10,redownload_version:'37'};
  const other = {...job,id:'media-project',provider:'media',redownload_version:null};
  const actions = [];
  const {element:$,poll} = await mount(test,async (path,options)=>{
    if (path==='/api/jobs') return result(200,[job,other]);
    if (path==='/api/batches') return result(200,[]);
    if (path.startsWith('/api/jobs/library-project/files')) return result(200,{items:[],total:0});
    assert.equal(path,'/api/jobs/library-project/redownload');
    assert.equal(options.method,'POST');
    assert.equal(options.headers['X-App-Token'],'fixture');
    actions.push(JSON.parse(options.body));
    job.state='running'; job.redownload_version=null;
    return result(200,job);
  });
  await poll();
  $('library-view').onclick();
  const buttons=$('library-items').innerHTML.match(/data-library-action="redownload"/g);
  assert.equal(buttons?.length,1);
  assert.equal($('redownload-dialog').getAttribute('aria-describedby'),'redownload-description');
  const click=()=> $('library-items').fire('click',{target:{closest:()=>({
    dataset:{libraryAction:'redownload',libraryJob:job.id},
  })}});
  const cancel=click();
  $('redownload-dialog').returnValue='back';
  $('redownload-dialog').close();
  await cancel;
  assert.deepEqual(actions,[]);
  const confirm=click();
  assert($('redownload-dialog').open);
  $('redownload-dialog').returnValue='confirm';
  $('redownload-dialog').close();
  await confirm;
  assert.deepEqual(actions,[{version:'37'}]);
  assert.equal(document.activeElement,$('queue-view'));
});

test('accepted polls announce only new project outcomes and keep keyboard focus',async test=>{
  const base = {name:'Manual', state:'running', index_complete:true, provider:'http'};
  const jobs = [{...base,id:'download'},{...base,id:'error',name:'Archive'},
    {...base,id:'checked',state:'checking'},{...base,id:'history',state:'completed'}];
  const {element:$,poll} = await mount(test,async path=>{
    if (path==='/api/jobs') return result(200,jobs.map(job=>({...job})));
    if (path==='/api/batches') return result(200,[]);
    if (path.includes('/files?') || path.includes('/tree?')) return result(200,{items:[],total:0});
    assert.fail(path);
  });
  assert.match(html, /id="transfer-announcement"[^>]*role="status"[^>]*aria-atomic="true"/);
  const region = $('transfer-announcement');
  await poll();
  assert.deepEqual(region.replacements,[]);
  $('settings-view').focus();
  jobs[0].downloaded_bytes=3;
  await poll();
  assert.deepEqual(region.replacements,[]);

  jobs[0].state='completed';
  jobs[1].state='failed';
  jobs[2].state='completed';
  jobs.push({...base,id:'new-history',state:'completed'});
  await poll();
  await poll();
  assert.deepEqual(region.replacements,['The project Manual completed. The project Archive failed.']);
  assert.equal(document.activeElement,$('settings-view'));
  assert.equal($('announcement').textContent,'');

  const {setLocale}=await import(i18n);
  test.after(()=>setLocale('en'));
  setLocale('es');
  jobs[0].state='running';
  jobs[1].state='running';
  await poll();
  jobs[0].state='completed';
  jobs[1].state='completed';
  await poll();
  assert.equal(region.replacements[1],'Se completaron 2 proyectos.');

  for (let cycle=0;cycle<2;cycle++) {
    jobs[0].state='running';
    await poll();
    jobs[0].state='completed';
    await poll();
  }
  assert.deepEqual(region.replacements.slice(2),['Se completó el proyecto Manual.','Se completó el proyecto Manual.']);
});

test('polling keeps queue buttons and progress nodes through updates and reordering',async test=>{
  const base={state:'running',index_complete:false,provider:'http',downloaded_bytes:0,total_bytes:null};
  const jobs=[{...base,id:'a',name:'<Manual>'},{...base,id:'b',name:'Archive'}];
  const {element:$,poll}=await mount(test,async path=>{
    if (path==='/api/jobs') return result(200,jobs.map(job=>({...job})));
    if (path==='/api/batches') return result(200,[]);
    if (path.includes('/files?') || path.includes('/tree?')) return result(200,{items:[],total:0});
    assert.fail(path);
  });
  assert.match(html, /<template id="job-card"><button[^>]*>.*?<progress[^>]*>.*?<\/template>/s);
  await poll();
  const list=$('jobs'), [first,second]=list.children, progress=second.querySelector('progress');
  assert.equal(first.querySelector('.job-title').textContent,'<Manual>');
  assert.equal(first.getAttribute('aria-pressed'),'true');
  assert.equal(second.getAttribute('aria-pressed'),'false');
  assert.equal(progress.getAttribute('value'),null);
  assert(progress.getAttribute('aria-valuetext'));
  second.focus();
  await poll();
  assert.equal(list.moves,2);
  assert.equal(document.activeElement,second);

  Object.assign(jobs[1],{index_complete:true,total_bytes:40,downloaded_bytes:10});
  await poll();
  assert.equal(list.moves,2);
  assert.strictEqual(list.children[1],second);
  assert.strictEqual(second.querySelector('progress'),progress);
  assert.equal(progress.getAttribute('value'),'25');
  assert.equal(progress.getAttribute('aria-valuetext'),null);
  assert.equal(document.activeElement,second);

  jobs.reverse();
  await poll();
  assert.deepEqual(list.children.map(node=>node.dataset.job),['b','a']);
  assert.equal(list.moves,3);
  assert.strictEqual(list.children[0],second);
  assert.equal(document.activeElement,second);

  jobs[0].state='completed';
  await poll();
  assert.deepEqual(list.children,[first]);
  assert.equal(list.moves,3);
  assert.equal(document.activeElement,$('workspace-title'));
});

test('confirmed cancellation keeps its own notice and an older poll cannot announce completion',async test=>{
  const job = {id:'cancel-test',name:'Archive',state:'running',index_complete:true,provider:'http'};
  let lagged = null, count = 0;
  const responseBeforeCancellation = deferred();
  const {element:$,poll} = await mount(test,async (path,options)=>{
    if (path==='/api/jobs') return lagged?.promise || result(200,[{...job}]);
    if (path==='/api/batches') return result(200,[]);
    if (path.includes('/files?') || path.includes('/tree?')) return result(200,{items:[],total:0});
    assert.equal(path,'/api/jobs/cancel-test/cancel');
    assert.equal(options.method,'POST');
    count++;
    job.state='cancelled';
    return result(200,{...job});
  });
  await poll();
  lagged=responseBeforeCancellation;
  const older=poll();
  const click=()=> $('detail').fire('click',{target:{closest:()=>({dataset:{action:'cancel'}})}});

  click();
  $('cancel-dialog').returnValue='back';
  $('cancel-dialog').close();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(count,0);
  click();
  $('cancel-dialog').returnValue='confirm';
  $('cancel-dialog').close();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(count,1);
  assert.match($('announcement').textContent,/Saved files are retained/);

  lagged=null;
  responseBeforeCancellation.resolve(result(200,[{...job,state:'completed'}]));
  await older;
  await poll();
  assert.deepEqual($('transfer-announcement').replacements,[]);
});
