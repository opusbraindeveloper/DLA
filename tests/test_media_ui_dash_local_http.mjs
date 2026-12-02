import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {appendFile,readFile,writeFile} from 'node:fs/promises';
import {test} from 'node:test';

const i18nSource = await readFile(
  new URL('../drive_downloader/static/i18n.js',import.meta.url),'utf8');
const mediaSource = await readFile(
  new URL('../drive_downloader/static/media.js',import.meta.url),'utf8');
const i18nURL = `data:text/javascript;base64,${Buffer.from(i18nSource).toString('base64')}`;
const translations = await import(i18nURL);
const media = await import(`data:text/javascript;base64,${Buffer.from(
  mediaSource.replace("'./i18n.js'",JSON.stringify(i18nURL))).toString('base64')}`);
translations.setLocale('es');

const ids = [
  'media-panel','media-capability','media-source','media-preview','media-cancel','media-status','media-error',
  'media-drafts','media-detail','media-draft-title','media-draft-state','media-review',
  'media-saved','media-mode','media-formats','media-choice','media-save',
  'media-transfer-help','media-activate','media-destination','media-refresh','media-delete',
  'media-clear','media-form'
];

function fakeDOM() {
  const elements = Object.fromEntries(ids.map(id=>[id,{
    id,value:'',textContent:'',innerHTML:'',hidden:false,disabled:false,dataset:{},
    setAttribute(name,value){this[name]=value;},
    getClientRects(){return [];},contains(){return false;},
    focus(){document.activeElement=this;},querySelectorAll(){return [];}
  }]));
  const body={id:'body',dataset:{}};
  globalThis.document={body,activeElement:body,getElementById:id=>elements[id] || null};
  return elements;
}

const base=process.env.DLA_UI_BASE;
const token=process.env.DLA_UI_TOKEN;
const draftId=process.env.DLA_UI_DRAFT;
const destination=process.env.DLA_UI_DESTINATION;
const outputPath=process.env.DLA_UI_OUTPUT;
const successPath=process.env.DLA_UI_SUCCESS;
for(const value of [base,token,draftId,destination,outputPath,successPath]) {
  if(!value) throw new Error('missing local harness configuration');
}

test('DOM-simulated real handlers use authenticated loopback J5 gate',async()=>{
  const calls=[];
  const api=async(path,options={})=>{
    const request={method:options.method || 'GET',headers:{'X-App-Token':token}};
    if(options.body !== undefined) {
      request.body=options.body;
      request.headers['Content-Type']='application/json';
    }
    const response=await fetch(base+'/api'+path,request);
    const payload=await response.json();
    calls.push({path,status:response.status,payload});
    if(!response.ok) throw new Error(payload.error_code || 'operation_failed');
    return payload;
  };
  const elements=fakeDOM();
  const controller=media.createMediaUI({
    api,formatBytes:value=>String(value),escapeHTML:String,
    defaultDestination:()=>destination
  });
  await controller.load();
  const open=()=>elements['media-drafts'].onclick({
    target:{closest:()=>({dataset:{mediaOpen:draftId}})}
  });

  await open();
  assert.equal(elements['media-activate'].disabled,false);
  await elements['media-activate'].onclick();
  assert.equal(elements['media-status'].textContent,
    'Trabajo guardado. Ve a Descargas para iniciarlo.');
  assert.equal(elements['media-error'].hidden,true);
  const accepted=calls.find(item=>item.path.endsWith('/activate'));
  assert.equal(accepted.status,200);
  assert.equal(accepted.payload.activation_accepted,true);
  assert.equal((await api('/jobs')).length,1);

  await open();
  assert.equal(elements['media-activate'].disabled,false);
  await appendFile(outputPath,Buffer.from('altered'));
  const altered=await readFile(outputPath);
  const success=JSON.parse(await readFile(successPath,'utf8'));
  success.output_sha256=createHash('sha256').update(altered).digest('hex');
  await writeFile(successPath,JSON.stringify(success));
  await elements['media-activate'].onclick();
  assert.notEqual(elements['media-status'].textContent,
    'Trabajo guardado. Ve a Descargas para iniciarlo.');
  assert.equal(elements['media-error'].textContent,'media_dash_evidence_stale');
  assert.equal((await api('/jobs')).length,1);
  assert.equal(calls.filter(item=>item.path.endsWith('/activate')).length,2);

  const capability={transfers:true};
  const aac={extractor:'Generic',media_id:'aac',formats:[{
    format_id:'audio',protocol:'dash',video_codec:'none',audio_codec:'aac',drm:false
  }]};
  const av={extractor:'Generic',media_id:'av',formats:[{
    format_id:'av',protocol:'dash',video_codec:'avc1.64001f',audio_codec:'aac',drm:false
  }]};
  assert.deepEqual(media.mediaTransferStatus(
    aac,'audio',['audio'],{mode:'audio',format_ids:['audio']},capability,null),
    {allowed:false,help:'media_transfer_dash_video_rejected'});
  assert.deepEqual(media.mediaTransferStatus(
    av,'combined',['av'],{mode:'combined',format_ids:['av']},capability,null),
    {allowed:false,help:'media_transfer_dash_video_rejected'});
});
