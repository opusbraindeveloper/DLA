import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {test} from 'node:test';

const i18nSource = await readFile(new URL('../drive_downloader/static/i18n.js',import.meta.url),'utf8');
const mediaSource = await readFile(new URL('../drive_downloader/static/media.js',import.meta.url),'utf8');
const i18nURL = `data:text/javascript;base64,${Buffer.from(i18nSource).toString('base64')}`;
const translations = await import(i18nURL);
const media = await import(`data:text/javascript;base64,${Buffer.from(mediaSource.replace("'./i18n.js'",JSON.stringify(i18nURL))).toString('base64')}`);
translations.setLocale('es');

const ids = [
  'media-panel','media-capability','media-source','media-preview','media-cancel','media-status','media-error',
  'media-drafts','media-detail','media-draft-title','media-draft-state','media-review',
  'media-saved','media-mode','media-formats','media-choice','media-save',
  'media-transfer-help','media-activate','media-destination','media-refresh','media-delete',
  'media-clear','media-form','media-quick-format'
];

function fakeDOM() {
  const elements = Object.fromEntries(ids.map(id=>[id,{
    id,value:'',textContent:'',innerHTML:'',hidden:false,disabled:false,dataset:{},
    setAttribute(name,value){this[name]=value;},
    getClientRects(){return [];},contains(){return false;},focus(){document.activeElement=this;},
    querySelectorAll(){return [];}
  }]));
  const body={id:'body',dataset:{}};
  globalThis.document={body,activeElement:body,getElementById:id=>elements[id] || null};
  return elements;
}

const dashCapability={
  discovery:true,transfers:true,merging:true,hls_continuous:true,hls_pairs:true,
  collections:false,busy:false
};
const dashGrant={
  activation_token:'opaque-grant-token',
  dash_video_only:{
    schema_version:1,state:'verified',candidate_id:'synthetic-v1',review_sha256:'a'.repeat(64),
    scope:{extractor:'Generic',media_id:'local',format_id:'video',protocol:'dash',
      video_codec:'h264',audio_codec:'none',periods:2}
  }
};
const dashDraft={
  id:'draft',revision:4,status:'selected',
  catalog:{title:'Synthetic DASH',extractor:'Generic',media_id:'local',formats:[{
    format_id:'video',protocol:'dash',video_codec:'avc1.64001f',audio_codec:'none',drm:false
  }]},
  selection:{mode:'video',format_ids:['video']}
};
const directCapability={...dashCapability};
const directDraft={
  ...dashDraft,
  catalog:{title:'Synthetic direct',extractor:'Generic',media_id:'direct',formats:[{
    format_id:'direct',protocol:'https',video_codec:'avc1',audio_codec:'aac',drm:false
  }]},
  selection:{mode:'original',format_ids:['direct']}
};

test('Review focuses the title and scrolls the entire result into view',async()=>{
  const elements = fakeDOM();
  const detail = elements['media-detail'];
  const title = elements['media-draft-title'];
  elements['media-panel'].getClientRects = () => [{}];
  let focusOptions, scrollOptions;
  title.focus = options => {
    focusOptions = options;
    document.activeElement = title;
  };
  detail.scrollIntoView = options => {
    assert.equal(document.activeElement,title);
    assert.equal(detail.hidden,false);
    scrollOptions = options;
  };
  const api = async path => {
    if (path === '/media/preview') return directDraft;
    if (path === '/media/capabilities') return directCapability;
    if (path === '/media/drafts') return [];
    throw new Error(`unexpected API path: ${path}`);
  };
  const controller = media.createMediaUI({api,formatBytes:String,escapeHTML:String});
  assert.equal(await controller.review('https://example.org/video'),true);
  assert.deepEqual(focusOptions,{preventScroll:true});
  assert.deepEqual(scrollOptions,{block:'start',inline:'nearest'});
});

async function mount({capability=dashCapability,draft=dashDraft,activate,grant=async()=>dashGrant,cancel=async()=>({}),selectionResult=null,refreshResult=null,expectActivatable=true,startJob}) {
  const elements=fakeDOM(),calls=[];
  let currentDraft=draft;
  const api=async(path,options)=>{
    calls.push([path,options]);
    if(path==='/media/capabilities') return capability;
    if(path==='/media/drafts') return [{id:currentDraft.id,title:currentDraft.catalog.title,status:currentDraft.status}];
    if(path===`/media/drafts/${currentDraft.id}` && !options) return currentDraft;
    if(path===`/media/drafts/${currentDraft.id}/dash-video-capability`) return grant(path,options,calls,currentDraft);
    if(path===`/media/drafts/${currentDraft.id}/selection`) {
      if(!selectionResult) throw new Error('unexpected selection');
      currentDraft=selectionResult;
      return currentDraft;
    }
    if(path===`/media/drafts/${currentDraft.id}/refresh`) {
      if(!refreshResult) throw new Error('unexpected refresh');
      currentDraft=refreshResult;
      return currentDraft;
    }
    if(path==='/media/cancel') return cancel(path,options,calls,currentDraft);
    if(path===`/media/drafts/${currentDraft.id}/activate`) return activate(path,options,calls,currentDraft);
    throw new Error(`unexpected API path: ${path}`);
  };
  const controller=media.createMediaUI({api,formatBytes:value=>String(value),escapeHTML:String,defaultDestination:()=>'/tmp/out',startJob});
  await controller.load();
  await elements['media-drafts'].onclick({target:{closest:()=>({dataset:{mediaOpen:draft.id}})}});
  assert.equal(elements['media-activate'].disabled,!expectActivatable);
  return {elements,calls,getDraft:()=>currentDraft};
}

test('Download saves the chosen format and starts the accepted job in one action',async()=>{
  const format={...directDraft.catalog.formats[0],extension:'mp4',height:720};
  const draft={...directDraft,status:'awaiting_selection',selection:null,catalog:{...directDraft.catalog,formats:[format]}};
  const saved={...draft,revision:draft.revision+1,status:'selected',selection:directDraft.selection};
  const started=[];
  const mounted=await mount({draft,selectionResult:saved,expectActivatable:false,startJob:async id=>started.push(id),
    activate:async(_,options)=>{
      assert.deepEqual(JSON.parse(options.body),{expected_revision:saved.revision,destination:'/tmp/out'});
      return {id:'downloaded-job'};
    }});
  assert.match(mounted.elements['media-quick-format'].innerHTML,/720p · MP4/);
  mounted.elements['media-quick-format'].onchange({target:{value:'0'}});
  assert.equal(mounted.elements['media-activate'].disabled,false);
  await mounted.elements['media-activate'].onclick();
  assert.deepEqual(started,['downloaded-job']);
  assert.deepEqual(mounted.calls.filter(([path])=>/\/(selection|activate)$/.test(path)).map(([path])=>path),
    ['/media/drafts/draft/selection','/media/drafts/draft/activate']);
});

test('real mutate path announces DASH success only after explicit acceptance',async()=>{
  const accepted=await mount({activate:async()=>({activation_accepted:true,id:'synthetic-job'})});
  await accepted.elements['media-activate'].onclick();
  assert.equal(accepted.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  assert.equal(accepted.elements['media-error'].hidden,true);

  const omitted=await mount({activate:async()=>({id:'missing-acceptance'})});
  await omitted.elements['media-activate'].onclick();
  assert.notEqual(omitted.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  assert.equal(omitted.elements['media-error'].textContent,'No se pudo validar esta selección.');
});

test('saved DASH A/V acquires the pair grant before enabling activation',async()=>{
  const draft={...dashDraft,catalog:{...dashDraft.catalog,formats:[
    ...dashDraft.catalog.formats,
    {format_id:'audio',protocol:'dash',video_codec:'none',audio_codec:'mp4a.40.2',drm:false}
  ]},selection:{mode:'combined',format_ids:['audio','video']}};
  const grant={activation_token:'opaque-pair',dash_audio_video:{
    ...dashGrant.dash_video_only,candidate_id:'supervised-remote-audio-video-v1',
    scope:{...dashGrant.dash_video_only.scope,audio_codec:'aac',audio_format_id:'audio',audio_protocol:'dash'}
  }};
  const mounted=await mount({draft,grant:async()=>grant,
    activate:async()=>({activation_accepted:true,id:'paired-job'})});
  await mounted.elements['media-activate'].onclick();
  assert.equal(mounted.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  const operations=mounted.calls.filter(([path])=>path.endsWith('/dash-video-capability') || path.endsWith('/activate'));
  assert.deepEqual(operations.map(([path,options])=>[path,JSON.parse(options.body)]),[
    ['/media/drafts/draft/dash-video-capability',{expected_revision:4}],
    ['/media/drafts/draft/activate',{expected_revision:4,destination:'/tmp/out',dash_activation_token:'opaque-pair'}]
  ]);
});

test('real mutate path handles rejection cancellation and retry without false DASH success',async()=>{
  let attempt=0;
  const retry=await mount({activate:async()=>{
    attempt++;
    if(attempt===1) throw new Error('synthetic J5 rejection');
    return {activation_accepted:true,id:'retry-job'};
  }});
  await retry.elements['media-activate'].onclick();
  assert.equal(retry.elements['media-error'].textContent,'synthetic J5 rejection');
  assert.notEqual(retry.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  await retry.elements['media-activate'].onclick();
  assert.equal(retry.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  assert.equal(retry.elements['media-error'].hidden,true);

  const cancelled=await mount({activate:async()=>{const error=new Error('synthetic cancellation');error.name='AbortError';throw error;}});
  await cancelled.elements['media-activate'].onclick();
  assert.equal(cancelled.elements['media-error'].textContent,'synthetic cancellation');
  assert.notEqual(cancelled.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
});

test('real mutate path ignores accepted response after selection changes in flight',async()=>{
  let release;
  const response=new Promise(resolve=>{release=resolve;});
  const mounted=await mount({activate:async()=>response});
  const pending=mounted.elements['media-activate'].onclick();
  mounted.elements['media-mode'].onchange({target:{value:'original'}});
  release({activation_accepted:true,id:'stale-job'});
  await pending;
  assert.notEqual(mounted.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  assert.equal(mounted.elements['media-mode'].value,'original');
});

test('choose save acquire grant and activate works without reopening the draft',async()=>{
  const unselected={...dashDraft,status:'awaiting_selection',selection:null};
  const selected={...dashDraft,revision:5};
  const mounted=await mount({draft:unselected,selectionResult:selected,expectActivatable:false,
    activate:async()=>({activation_accepted:true,id:'selected-job'})});
  mounted.elements['media-mode'].onchange({target:{value:'video'}});
  mounted.elements['media-formats'].onchange({target:{closest:()=>({checked:true,dataset:{mediaFormat:'video'}})}});
  await mounted.elements['media-save'].onclick();
  assert.equal(mounted.elements['media-activate'].disabled,false);
  await mounted.elements['media-activate'].onclick();
  assert.equal(mounted.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  const activation=mounted.calls.find(([path])=>path.endsWith('/activate'));
  assert.deepEqual(JSON.parse(activation[1].body),{
    expected_revision:5,destination:'/tmp/out',dash_activation_token:'opaque-grant-token'
  });
});

test('valid refresh acquires grant and activates without reopening the draft',async()=>{
  const needsReview={...dashDraft,status:'needs_review',selection:null};
  const refreshed={...dashDraft,revision:6};
  const mounted=await mount({draft:needsReview,refreshResult:refreshed,expectActivatable:false,
    activate:async()=>({activation_accepted:true,id:'refreshed-job'})});
  await mounted.elements['media-refresh'].onclick();
  assert.equal(mounted.elements['media-activate'].disabled,false);
  await mounted.elements['media-activate'].onclick();
  assert.equal(mounted.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  const grantCall=mounted.calls.find(([path])=>path.endsWith('/dash-video-capability'));
  assert.deepEqual(JSON.parse(grantCall[1].body),{expected_revision:6});
});

test('change or cancellation while grant is pending never enables or announces DASH',async()=>{
  const unselected={...dashDraft,status:'awaiting_selection',selection:null};
  const selected={...dashDraft,revision:5};
  let release,markEntered;
  const pendingGrant=new Promise(resolve=>{release=resolve;});
  const enteredGrant=new Promise(resolve=>{markEntered=resolve;});
  const changed=await mount({draft:unselected,selectionResult:selected,expectActivatable:false,
    grant:async(path,options)=>{markEntered({path,options});return pendingGrant;},
    activate:async()=>{throw new Error('must not activate');}});
  changed.elements['media-mode'].onchange({target:{value:'video'}});
  changed.elements['media-formats'].onchange({target:{closest:()=>({checked:true,dataset:{mediaFormat:'video'}})}});
  const saving=changed.elements['media-save'].onclick();
  const observed=await enteredGrant;
  assert.equal(observed.path,'/media/drafts/draft/dash-video-capability');
  assert.deepEqual(JSON.parse(observed.options.body),{expected_revision:5});
  changed.elements['media-mode'].onchange({target:{value:'original'}});
  release(dashGrant);
  await saving;
  assert.equal(changed.elements['media-activate'].disabled,true);
  assert.notEqual(changed.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');

  const cancelled=await mount({draft:unselected,selectionResult:selected,expectActivatable:false,
    grant:async()=>{const error=new Error('synthetic grant cancellation');error.name='AbortError';throw error;},
    activate:async()=>{throw new Error('must not activate');}});
  cancelled.elements['media-mode'].onchange({target:{value:'video'}});
  cancelled.elements['media-formats'].onchange({target:{closest:()=>({checked:true,dataset:{mediaFormat:'video'}})}});
  await cancelled.elements['media-save'].onclick();
  assert.equal(cancelled.elements['media-activate'].disabled,true);
  assert.equal(cancelled.elements['media-error'].textContent,'synthetic grant cancellation');
  assert.notEqual(cancelled.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
});

test('real cancel handler invalidates a pending refresh grant and preserves cancellation notice',async()=>{
  const needsReview={...dashDraft,status:'needs_review',selection:null};
  const refreshed={...dashDraft,revision:6};
  let releaseGrant,markEntered;
  const pendingGrant=new Promise(resolve=>{releaseGrant=resolve;});
  const enteredGrant=new Promise(resolve=>{markEntered=resolve;});
  const mounted=await mount({draft:needsReview,refreshResult:refreshed,expectActivatable:false,
    grant:async(path,options)=>{markEntered({path,options});return pendingGrant;},
    cancel:async()=>({cancel_requested:true}),
    activate:async()=>{throw new Error('must not activate');}});

  const refreshing=mounted.elements['media-refresh'].onclick();
  const observed=await enteredGrant;
  assert.equal(observed.path,'/media/drafts/draft/dash-video-capability');
  assert.deepEqual(JSON.parse(observed.options.body),{expected_revision:6});
  assert.equal(mounted.elements['media-cancel'].hidden,false);
  assert.equal(mounted.elements['media-panel']['aria-busy'],'true');

  await mounted.elements['media-cancel'].onclick();
  const cancelCall=mounted.calls.find(([path])=>path==='/media/cancel');
  assert.deepEqual(cancelCall[1],{method:'POST'});
  assert.equal(mounted.elements['media-panel']['aria-busy'],'false');
  assert.equal(mounted.elements['media-activate'].disabled,true);
  assert.equal(mounted.elements['media-status'].textContent,'Cancelación solicitada…');

  releaseGrant(dashGrant);
  await refreshing;
  assert.equal(mounted.elements['media-activate'].disabled,true);
  assert.equal(mounted.elements['media-status'].textContent,'Cancelación solicitada…');
  assert.equal(mounted.calls.some(([path])=>path.endsWith('/activate')),false);
});

test('double click emits one DASH activation while first response is pending',async()=>{
  let release,activationCalls=0;
  const response=new Promise(resolve=>{release=resolve;});
  const mounted=await mount({activate:async()=>{activationCalls++;return response;}});
  const first=mounted.elements['media-activate'].onclick();
  const second=mounted.elements['media-activate'].onclick();
  assert.equal(activationCalls,1);
  release({activation_accepted:true,id:'one-job'});
  await Promise.all([first,second]);
  assert.equal(mounted.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
});

test('real mutate path preserves direct non-DASH response compatibility',async()=>{
  const mounted=await mount({capability:directCapability,draft:directDraft,activate:async()=>({id:'direct-job'})});
  await mounted.elements['media-activate'].onclick();
  assert.equal(mounted.elements['media-status'].textContent,'Trabajo guardado. Ve a Descargas para iniciarlo.');
  assert.equal(mounted.elements['media-error'].hidden,true);
});
