import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {test} from 'node:test';
const i18n = await readFile(new URL('../drive_downloader/static/i18n.js',import.meta.url),'utf8');
const source = await readFile(new URL('../drive_downloader/static/media.js',import.meta.url),'utf8');
const i18nURL = `data:text/javascript;base64,${Buffer.from(i18n).toString('base64')}`;
const translations = await import(i18nURL);
const ui = await import(`data:text/javascript;base64,${Buffer.from(source.replace("'./i18n.js'",JSON.stringify(i18nURL))).toString('base64')}`);
const fmt=(id,video,audio,extra={})=>({format_id:id,protocol:'https',video_codec:video,audio_codec:audio,...extra});
const catalog={formats:[fmt('mux','avc1','aac'),fmt('video','avc1','none'),fmt('audio','none','aac'),fmt('unknown',null,null),fmt('drm','avc1','aac',{drm:true}),fmt('unsupported','avc1','aac',{protocol:'file'})]};
test('media modes preserve unknown tracks and reject DRM/protocols',()=>{
 assert(ui.mediaFormatAllowed(catalog.formats[3],'original'));
 for(const mode of ['audio','video','combined'])assert(!ui.mediaFormatAllowed(catalog.formats[3],mode));
 for(const format of catalog.formats.slice(4))for(const mode of ['original','audio','video','combined'])assert(!ui.mediaFormatAllowed(format,mode));
});
test('media selection validates IDs and paired tracks without silently substituting formats',()=>{
 for(const pair of [['video','audio'],['audio','video']])assert(ui.mediaSelectionValid(catalog,'combined',pair));
 assert(ui.mediaSelectionValid(catalog,'combined',['mux']));
 assert(ui.mediaSelectionValid(catalog,'audio',['audio']));
 assert(ui.mediaSelectionValid(catalog,'video',['video']));
 for(const ids of [[],['missing'],['video'],['audio'],['video','video'],['mux','audio'],['mux','video','audio']])assert(!ui.mediaSelectionValid(catalog,'combined',ids));
 assert(!ui.mediaSelectionValid(catalog,'audio',['mux']));
 assert(!ui.mediaSelectionValid(catalog,'unknown',['mux']));
});
test('saved combined HLS pairs require both capabilities and supported pair protocols',()=>{
 const paired={formats:[fmt('hls-video','avc1','none',{protocol:'m3u8'}),fmt('direct-audio','none','aac'),fmt('hls-audio','none','aac',{protocol:'m3u8_native'}),fmt('dash-video','avc1','none',{protocol:'dash'})]};
 const selection={mode:'combined',format_ids:['hls-video','direct-audio']};
 const capability={merging:true,hls_pairs:true};
 assert(ui.mediaTransferAllowed(paired,'combined',selection.format_ids,selection,capability));
 assert(ui.mediaTransferAllowed(paired,'combined',['direct-audio','hls-video'],selection,capability));
 assert(!ui.mediaTransferAllowed(paired,'combined',selection.format_ids,selection,{merging:true}));
 assert(!ui.mediaTransferAllowed(paired,'combined',selection.format_ids,selection,{hls_pairs:true}));
 assert(!ui.mediaTransferAllowed(paired,'combined',['hls-video','dash-video'],{mode:'combined',format_ids:['hls-video','dash-video']},{merging:true,hls_pairs:true}));
 assert(!ui.mediaTransferAllowed(paired,'combined',['hls-video'],{mode:'combined',format_ids:['hls-video']},{merging:true,hls_pairs:true}));
 assert(ui.mediaTransferAllowed(paired,'original',['hls-video'],{mode:'original',format_ids:['hls-video']},{hls_continuous:true}));
 assert(!ui.mediaTransferAllowed(paired,'combined',selection.format_ids,{mode:'audio',format_ids:selection.format_ids},capability));
});
test('quick combined selection prefers direct audio with direct video and retains HLS fallback',()=>{
 const video=fmt('video','avc1','none',{height:144});
 const segmented=fmt('segmented','none','aac',{protocol:'m3u8_native'});
 const direct=fmt('audio','none','aac');
 const capability={merging:true,hls_pairs:true};
 const choices=formats=>ui.mediaQuickChoices({formats},'combined',capability).map(entry=>entry.ids);
 assert.deepEqual(choices([video,segmented,direct]),[['video','audio']]);
 assert.deepEqual(choices([video,segmented]),[['video','segmented']]);
});
test('quality picker keeps a single compatible choice per resolution',()=>{
 const formats=[
  fmt('vp9','vp9','opus',{height:720,extension:'webm',fps:60}),
  fmt('avc','avc1','none',{height:720,extension:'mp4'}),
  fmt('opus','none','opus'),
  fmt('aac','none','aac'),
  fmt('360','avc1','aac',{height:360,extension:'mp4'}),
 ];
 assert.deepEqual(ui.mediaQualityChoices({formats},{merging:true}).map(({format,ids})=>[format.height,ids]),
  [[720,['avc','aac']],[360,['360']]]);
 assert.deepEqual(ui.mediaQualityChoices({formats:[formats[1]]},{}).map(choice=>choice.mode),['video']);
 assert.deepEqual(ui.mediaQualityChoices({formats:[formats[3]]},{}).map(choice=>choice.mode),['audio']);
});
test('equal quality and codecs prefer direct video and audio over segmented tracks',()=>{
 const formats=[
  fmt('hls-video','avc1','none',{protocol:'m3u8',height:144}),
  fmt('direct-video','avc1','none',{height:144}),
  fmt('direct-audio','none','aac'),
 ];
 const capability={merging:true,hls_pairs:true};
 assert.deepEqual(ui.mediaQualityChoices({formats},capability).map(choice=>choice.ids),
  [['direct-video','direct-audio']]);
 assert.deepEqual(ui.mediaQualityChoices({formats:formats.filter(format=>format.format_id!=='direct-video')},capability)
  .map(choice=>choice.ids),[['hls-video','direct-audio']]);
});
test('saved muxed DASH remains reviewable without a supported transfer',()=>{
 const capability={discovery:true,transfers:true,merging:true,hls_continuous:true,hls_pairs:true,collections:false,busy:false};
 assert.deepEqual(Object.keys(capability).sort(),['busy','collections','discovery','hls_continuous','hls_pairs','merging','transfers']);
 for(const protocol of ['dash','http_dash_segments']) {
  const dashCatalog={formats:[fmt('dash-mux','avc1','aac',{protocol})]};
  const saved={mode:'original',format_ids:['dash-mux']};
  assert(ui.mediaSelectionValid(dashCatalog,'original',saved.format_ids));
  assert.deepEqual(ui.mediaTransferStatus(dashCatalog,'original',saved.format_ids,saved,capability),{
   allowed:false,
   help:'media_transfer_dash_video_rejected'
  });
 }
 assert.equal(translations.catalogs.es.media_transfer_dash_unavailable,'Esta combinación necesita validación antes de descargar.');
 assert.equal(translations.catalogs.en.media_transfer_dash_unavailable,'This combination needs validation before download.');
 const directCatalog={formats:[fmt('direct','avc1','aac')]};
 const directSaved={mode:'original',format_ids:['direct']};
 assert.deepEqual(ui.mediaTransferStatus(directCatalog,'original',directSaved.format_ids,directSaved,capability),{
  allowed:true,
  help:'media_transfer_hls_help'
 });
});
test('DASH A/V requires a grant for both saved tracks and explicit queue acceptance',async()=>{
 const catalog={extractor:'Generic',media_id:'clip',formats:[
  fmt('v','avc1.64001f','none',{protocol:'dash'}),
  fmt('a','none','mp4a.40.2',{protocol:'http_dash_segments'})
 ]};
 const selection={mode:'combined',format_ids:['a','v']};
 const draft={id:'pair',revision:2,status:'selected',catalog,selection};
 const capability={transfers:true};
 const av={schema_version:1,state:'verified',candidate_id:'supervised-remote-audio-video-v1',
  review_sha256:'a'.repeat(64),scope:{extractor:'Generic',media_id:'clip',periods:2,
   format_id:'v',protocol:'dash',video_codec:'h264',
   audio_format_id:'a',audio_protocol:'http_dash_segments',audio_codec:'aac'}};
 const grant={dash_audio_video:av,activation_token:'opaque-pair-token'};
 const requests=[];
 const api=async(path,options)=>{requests.push([path,JSON.parse(options.body)]);return {id:'job'};};
 assert.equal(ui.mediaTransferAllowed(catalog,'combined',['v','a'],selection,capability,grant),true);
 const activate=grant=>ui.requestMediaActivation(api,capability,draft,'combined',['v','a'],'/tmp/dla',false,grant);
 for(const candidate of [null,{...grant,dash_audio_video:{...av,scope:{...av.scope,audio_format_id:'other'}}},
  {...grant,dash_audio_video:{...av,scope:{...av.scope,periods:3}}}]) {
  assert.equal((await activate(candidate)).requested,false);
 }
 const result=await activate({...grant,dash_audio_video:{...av,scope:{...av.scope,periods:1}}});
 assert.deepEqual(requests,[['/media/drafts/pair/activate',{
  expected_revision:2,destination:'/tmp/dla',dash_activation_token:'opaque-pair-token'
 }]]);
 assert.deepEqual(ui.consumeMediaActivation(result),{accepted:false,reason:'not_accepted'});
 assert.deepEqual(ui.consumeMediaActivation({...result,activation_accepted:true}),
  {accepted:true,result:{id:'job'}});
});
test('VIDEO-ONLY declaration is exact and only makes a request eligible',async()=>{
 const dashCatalog={extractor:'Generic',media_id:'v1-local',formats:[fmt('v1-video','avc1.64001f','none',{protocol:'dash'})]};
 const selection={mode:'video',format_ids:['v1-video']};
 const draft={id:'draft/1',revision:7,status:'selected',catalog:dashCatalog,selection};
 const base={discovery:true,transfers:true,merging:true,hls_continuous:true,hls_pairs:true,collections:false,busy:false};
 const verified={schema_version:1,state:'verified',candidate_id:'v1-video-candidate',review_sha256:'a'.repeat(64),scope:{extractor:'Generic',media_id:'v1-local',format_id:'v1-video',protocol:'dash',video_codec:'h264',audio_codec:'none',periods:2}};
 const grant={dash_video_only:verified,activation_token:'opaque-token'};
 assert.deepEqual(ui.mediaTransferStatus(dashCatalog,'video',selection.format_ids,selection,base),{allowed:false,help:'media_transfer_dash_unavailable'});
 assert.deepEqual(ui.mediaTransferStatus(dashCatalog,'video',selection.format_ids,selection,{...base,dash_video_only:verified}),{allowed:false,help:'media_transfer_dash_unavailable'},'global capability cannot open DASH');
 assert.deepEqual(ui.mediaTransferStatus(dashCatalog,'video',selection.format_ids,selection,base,grant),{allowed:true,help:'media_transfer_dash_video_candidate'});
 const singlePeriod={...verified,scope:{...verified.scope,periods:1}};
 assert.equal(ui.mediaDashVideoCapability(dashCatalog,'video',selection.format_ids,selection,
  {...grant,dash_video_only:singlePeriod}),false);
 assert.equal(ui.mediaDashVideoCapability(dashCatalog,'video',selection.format_ids,selection,
  {...grant,dash_video_only:{...singlePeriod,candidate_id:'supervised-remote-video-v1'}}),true);
 const calls=[];const api=async(...args)=>{calls.push(args);return {activation_accepted:true,id:'job'};};
 for(const rejectedGrant of [null,{...grant,dash_video_only:{...verified,state:'unavailable'}},{...grant,dash_video_only:{...verified,review_sha256:'bad'}},{...grant,activation_token:''}]) {
  const result=await ui.requestMediaActivation(api,base,draft,'video',selection.format_ids,'/tmp/downloads',false,rejectedGrant);
  assert.equal(result.requested,false);assert.equal(result.activation_accepted,false);
 }
 assert.equal(calls.length,0);
 const avCatalog={...dashCatalog,formats:[fmt('v1-video','avc1','aac',{protocol:'dash'})]};
 const avDraft={...draft,catalog:avCatalog,selection:{mode:'original',format_ids:['v1-video']}};
 assert.equal((await ui.requestMediaActivation(api,base,avDraft,'original',['v1-video'],'/tmp/downloads',false,grant)).requested,false);
 assert.equal(calls.length,0);
 const activated=await ui.requestMediaActivation(api,base,draft,'video',selection.format_ids,' /tmp/downloads ',false,grant);
 assert.equal(activated.requested,true);assert.equal(activated.activation_accepted,true);assert.equal(calls.length,1);
 assert.deepEqual(calls[0],[
  '/media/drafts/draft%2F1/activate',
  {method:'POST',body:JSON.stringify({expected_revision:7,destination:'/tmp/downloads',dash_activation_token:'opaque-token'})},130000
 ]);
 const directCatalog={extractor:'Generic',media_id:'direct',formats:[fmt('direct','avc1','aac')]};
 const directSelection={mode:'original',format_ids:['direct']};
 const directDraft={id:'direct',revision:2,status:'selected',catalog:directCatalog,selection:directSelection};
 const direct=await ui.requestMediaActivation(api,base,directDraft,'original',['direct'],'/tmp/downloads');
 assert.equal(direct.requested,true);assert.equal(direct.activation_accepted,true);
 assert.equal(calls.length,2);
});
test('VIDEO-ONLY consumer rejects identity scope version DRM and changed selection',async()=>{
 const catalog={extractor:'Generic',media_id:'v1-local',formats:[fmt('v1-video','avc1.64001f','none',{protocol:'dash'})]};
 const selection={mode:'video',format_ids:['v1-video']};
 const draft={id:'draft',revision:7,status:'selected',catalog,selection};
 const base={transfers:true};
 const grant={activation_token:'opaque',dash_video_only:{schema_version:1,state:'verified',candidate_id:'v1-video-candidate',review_sha256:'a'.repeat(64),scope:{extractor:'Generic',media_id:'v1-local',format_id:'v1-video',protocol:'dash',video_codec:'h264',audio_codec:'none',periods:2}}};
 const mutations=[
  value=>{value.dash_video_only.schema_version=2;},
  value=>{value.dash_video_only.candidate_id='';},
  value=>{value.dash_video_only.scope.extractor='Other';},
  value=>{value.dash_video_only.scope.media_id='other';},
  value=>{value.dash_video_only.scope.format_id='other';},
  value=>{value.dash_video_only.scope.protocol='http';},
  value=>{value.dash_video_only.scope.periods=1;},
  value=>{value.dash_video_only.scope.audio_codec='aac';},
  value=>{value.dash_video_only.scope.video_codec='vp9';},
 ];
 for(const mutate of mutations) {
  const changed=structuredClone(grant);mutate(changed);
  assert.equal((await ui.requestMediaActivation(()=>{throw new Error('must not request');},base,draft,'video',['v1-video'],'/tmp',false,changed)).requested,false);
 }
 const drmDraft={...draft,catalog:{...catalog,formats:[{...catalog.formats[0],drm:true}]}};
 assert.equal((await ui.requestMediaActivation(()=>{throw new Error('must not request');},base,drmDraft,'video',['v1-video'],'/tmp',false,grant)).requested,false);
 const changedSelection={...draft,selection:{mode:'video',format_ids:['other']}};
 assert.equal((await ui.requestMediaActivation(()=>{throw new Error('must not request');},base,changedSelection,'video',['v1-video'],'/tmp',false,grant)).requested,false);
});
test('consumer propagates the agreed synthetic J5 error contract after request emission',async()=>{
 const catalog={extractor:'Generic',media_id:'v1-local',formats:[fmt('v1-video','avc1','none',{protocol:'dash'})]};
 const selection={mode:'video',format_ids:['v1-video']};
 const draft={id:'draft',revision:7,status:'selected',catalog,selection};
 const declaration={transfers:true};
 const grant={activation_token:'untrusted-opaque',dash_video_only:{schema_version:1,state:'verified',candidate_id:'claimed-candidate',review_sha256:'a'.repeat(64),scope:{extractor:'Generic',media_id:'v1-local',format_id:'v1-video',protocol:'dash',video_codec:'h264',audio_codec:'none',periods:2}}};
 for(const code of ['media_dash_video_unsupported','media_dash_evidence_stale','media_dash_activation_required','media_conflict','media_unavailable']) {
  const emitted=[];
  const mockJ5=async(...args)=>{emitted.push(args);throw Object.assign(new Error(code),{code});};
  await assert.rejects(ui.requestMediaActivation(mockJ5,declaration,draft,'video',['v1-video'],'/tmp',false,grant),error=>error.code===code);
  assert.equal(emitted.length,1);
 }
});
test('consumer path distinguishes VIDEO-ONLY request emission from acceptance',()=>{
 const result={id:'synthetic-job'};
 assert.deepEqual(ui.consumeMediaActivation({requested:true,activation_accepted:false,help:'media_transfer_dash_video_candidate',result}),
  {accepted:false,reason:'not_accepted'});
 assert.deepEqual(ui.consumeMediaActivation({requested:true,activation_accepted:true,help:'media_transfer_dash_video_candidate',result}),
  {accepted:true,result});
 assert.deepEqual(ui.consumeMediaActivation({requested:true,activation_accepted:false,help:'media_transfer_help',result}),
  {accepted:true,result});
 assert.deepEqual(ui.consumeMediaActivation({requested:false,activation_accepted:false,help:'media_transfer_dash_video_candidate'}),
  {accepted:false,reason:'not_requested'});
 assert.match(source,/const consumed = consumeMediaActivation\(activation\)/);
});
test('activation decision keeps DASH disabled in a selected UI draft',()=>{
 const capability={discovery:true,transfers:true,merging:true,hls_continuous:true,hls_pairs:true,collections:false,busy:false};
 const draft={status:'selected'};
 assert.equal(ui.mediaActivationAllowed(capability,draft,{allowed:false},'/tmp/downloads'),false);
 assert.equal(ui.mediaActivationAllowed(capability,draft,{allowed:true},'/tmp/downloads'),true);
 for(const change of [
  [{...capability,transfers:false},draft,{allowed:true},'/tmp/downloads',false],
  [capability,{status:'needs_review'},{allowed:true},'/tmp/downloads',false],
  [capability,draft,{allowed:true},'   ',false],
  [capability,draft,{allowed:true},'/tmp/downloads',true]
 ]) assert.equal(ui.mediaActivationAllowed(...change),false);
});

test('YouTube release offers direct video with sound at each supported quality', () => {
  const formats = [
    {format_id:'silent', height:1080, extension:'mp4', protocol:'https', video_codec:'avc1', audio_codec:'none'},
    {format_id:'progressive', height:720, extension:'mp4', protocol:'https', video_codec:'avc1', audio_codec:'mp4a.40.2'},
    {format_id:'audio', extension:'m4a', protocol:'https', video_codec:'none', audio_codec:'aac'},
    {format_id:'segmented', height:2160, extension:'mp4', protocol:'m3u8', video_codec:'avc1', audio_codec:'aac'},
  ];
  assert.deepEqual(ui.mediaQualityChoices({formats},{merging:true,hls_continuous:true},true)
    .map(choice => [choice.format.height, choice.mode, choice.ids]),
    [[1080,'combined',['silent','audio']], [720,'combined',['progressive']]]);
  assert.deepEqual(ui.mediaQualityChoices({formats:[formats[0]]},{merging:true},true),[]);
});
