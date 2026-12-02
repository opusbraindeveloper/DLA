import {t} from './i18n.js';

const modes = ['original','audio','video','combined'];
const directProtocols = new Set(['http','https']);
const supported = new Set(['http','https','m3u8','m3u8_native','http_dash_segments','dash']);
const dashProtocols = new Set(['http_dash_segments','dash']);
const dashCapabilityKeys = ['candidate_id','review_sha256','schema_version','scope','state'];
const dashScopeKeys = ['audio_codec','extractor','format_id','media_id','periods','protocol','video_codec'];
const dashGrantKeys = ['activation_token','dash_video_only'];
const dashAVGrantKeys = ['activation_token','dash_audio_video'];
const exactKeys = (value, keys) => value && typeof value === 'object' && !Array.isArray(value) && Object.keys(value).sort().join(',') === [...keys].sort().join(',');
const h264 = value => typeof value === 'string' && /^(?:avc1|h264)(?:[.\-].*)?$/i.test(value);
const aac = value => /^(?:aac|mp4a\.40\.2)$/i.test(value);
const tracks = fmt => [fmt.video_codec == null ? null : fmt.video_codec !== 'none',fmt.audio_codec == null ? null : fmt.audio_codec !== 'none'];
export function mediaFormatAllowed(fmt, mode) {
  if (fmt.drm === true || !supported.has(fmt.protocol)) return false;
  const [video,audio] = tracks(fmt);
  return mode === 'original' || mode === 'audio' && video === false && audio === true || mode === 'video' && video === true && audio === false || mode === 'combined' && (video === true && audio !== null || video === false && audio === true);
}
export function mediaSelectionValid(catalog, mode, ids) {
  if (!modes.includes(mode) || !ids.length || ids.length > 2 || new Set(ids).size !== ids.length) return false;
  const chosen = ids.map(id => catalog.formats.find(fmt => fmt.format_id === id));
  if (chosen.some(fmt => !fmt || !mediaFormatAllowed(fmt,mode))) return false;
  if (mode !== 'combined') return chosen.length === 1;
  const kinds = chosen.map(fmt => tracks(fmt).join(','));
  return kinds.length === 1 && kinds[0] === 'true,true' || kinds.length === 2 && kinds.includes('true,false') && kinds.includes('false,true');
}
export function mediaDashVideoCapability(catalog, mode, ids, saved, grant) {
  const value = grant?.dash_video_only, scope = value?.scope;
  if (!exactKeys(grant,dashGrantKeys) || typeof grant.activation_token !== 'string' || !grant.activation_token ||
      !exactKeys(value,dashCapabilityKeys) || !exactKeys(scope,dashScopeKeys) ||
      value.schema_version !== 1 || value.state !== 'verified' ||
      typeof value.candidate_id !== 'string' || !value.candidate_id.trim() ||
      typeof value.review_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(value.review_sha256) ||
      scope.video_codec !== 'h264' || scope.audio_codec !== 'none' ||
      (scope.periods !== 2 && !(scope.periods === 1 && value.candidate_id === 'supervised-remote-video-v1')) ||
      !dashProtocols.has(scope.protocol) || mode !== 'video' || ids.length !== 1 ||
      saved?.mode !== mode || saved?.format_ids?.length !== 1 || saved.format_ids[0] !== ids[0] ||
      catalog?.extractor !== scope.extractor || catalog?.media_id !== scope.media_id || ids[0] !== scope.format_id) return false;
  const fmt = catalog?.formats?.find(item=>item.format_id===ids[0]);
  return !!fmt && fmt.drm !== true && fmt.protocol === scope.protocol &&
    h264(fmt.video_codec) && fmt.audio_codec === 'none';
}
function dashAudioVideo(catalog, mode, ids) {
  if (mode !== 'combined' || ids.length !== 2 || !mediaSelectionValid(catalog,mode,ids)) return null;
  const chosen = ids.map(id=>catalog.formats.find(fmt=>fmt.format_id===id));
  if (chosen.some(fmt=>!dashProtocols.has(fmt.protocol))) return null;
  const video = chosen.find(fmt=>fmt.audio_codec==='none' && h264(fmt.video_codec));
  const audio = chosen.find(fmt=>fmt.video_codec==='none' && /^(?:aac|mp4a\.40\.2)$/i.test(fmt.audio_codec));
  return video && audio ? {video,audio} : null;
}
function dashAudioVideoCapability(catalog, mode, ids, grant) {
  const pair = dashAudioVideo(catalog,mode,ids);
  const value = grant?.dash_audio_video, scope = value?.scope;
  return !!pair && exactKeys(grant,dashAVGrantKeys) &&
    typeof grant.activation_token === 'string' && grant.activation_token.length > 0 &&
    exactKeys(value,dashCapabilityKeys) && exactKeys(scope,[...dashScopeKeys,'audio_format_id','audio_protocol']) &&
    value.schema_version === 1 && value.state === 'verified' &&
    value.candidate_id === 'supervised-remote-audio-video-v1' &&
    typeof value.review_sha256 === 'string' && /^[0-9a-f]{64}$/.test(value.review_sha256) &&
    scope.extractor === catalog.extractor && scope.media_id === catalog.media_id &&
    [1,2].includes(scope.periods) && scope.video_codec === 'h264' && scope.audio_codec === 'aac' &&
    scope.format_id === pair.video.format_id && scope.protocol === pair.video.protocol &&
    scope.audio_format_id === pair.audio.format_id && scope.audio_protocol === pair.audio.protocol;
}
export function mediaTransferAllowed(catalog, mode, ids, saved, capability, dashGrant = null) {
  const currentSaved = saved && saved.mode === mode && saved.format_ids.length === ids.length && saved.format_ids.every(id=>ids.includes(id));
  if (!currentSaved || !mediaSelectionValid(catalog,mode,ids)) return false;
  const chosen = ids.map(id=>catalog.formats.find(fmt=>fmt.format_id===id));
  if (chosen.some(fmt=>fmt && dashProtocols.has(fmt.protocol))) {
    return mediaDashVideoCapability(catalog,mode,ids,saved,dashGrant) ||
      dashAudioVideoCapability(catalog,mode,ids,dashGrant);
  }
  if (chosen.every(format => directProtocols.has(format.protocol)) && (ids.length === 1 || ids.length === 2 && capability?.merging)) return true;
  if (capability?.hls_continuous && ids.length === 1 && ['m3u8','m3u8_native'].includes(chosen[0]?.protocol)) return true;
  const pairedProtocols = new Set(['http','https','m3u8','m3u8_native']);
  return ids.length === 2 && capability?.merging && capability?.hls_pairs && chosen.every(fmt=>fmt && pairedProtocols.has(fmt.protocol)) && chosen.some(fmt=>['m3u8','m3u8_native'].includes(fmt.protocol));
}
export function mediaTransferStatus(catalog, mode, ids, saved, capability, dashGrant = null) {
  const chosen = ids.map(id=>catalog.formats.find(fmt=>fmt.format_id===id));
  if (chosen.some(fmt=>fmt && dashProtocols.has(fmt.protocol))) {
    const videoOnly = chosen.length === 1 && mode === 'video' && h264(chosen[0]?.video_codec) && chosen[0]?.audio_codec === 'none';
    const pair = dashAudioVideo(catalog,mode,ids);
    if (!videoOnly && !pair) return {allowed:false,help:'media_transfer_dash_video_rejected'};
    const allowed = mediaTransferAllowed(catalog,mode,ids,saved,capability,dashGrant);
    return {allowed,help:!allowed ? 'media_transfer_dash_unavailable' :
      pair ? 'media_transfer_dash_av_candidate' : 'media_transfer_dash_video_candidate'};
  }
  return {
    allowed:mediaTransferAllowed(catalog,mode,ids,saved,capability),
    help:capability?.hls_continuous || capability?.hls_pairs ? 'media_transfer_hls_help' : capability?.merging ? 'media_transfer_merge_help' : 'media_transfer_help'
  };
}
export function mediaQuickChoices(catalog, mode, capability) {
  const formats = catalog.formats.filter(fmt => mediaFormatAllowed(fmt,mode));
  const audioRank = fmt => 2 * Number(aac(fmt.audio_codec)) + Number(directProtocols.has(fmt.protocol));
  const audioTracks = formats.filter(fmt => tracks(fmt).join() === 'false,true')
    .sort((a,b) => audioRank(b) - audioRank(a));
  const choices = [];
  for (const format of formats) {
    const candidates = mode === 'combined' && tracks(format).join() === 'true,false' ? audioTracks : [null];
    for (const audio of candidates) {
      const ids = audio ? [format.format_id,audio.format_id] : [format.format_id];
      if (!mediaSelectionValid(catalog,mode,ids)) continue;
      const status = mediaTransferStatus(catalog,mode,ids,{mode,format_ids:ids},capability);
      const dash = status.help === 'media_transfer_dash_unavailable' && capability?.dash;
      if (!status.allowed && !dash) continue;
      const container = dash ? 'MP4' : audio || /^m3u8/.test(format.protocol) ? 'MKV' : format.extension?.toUpperCase();
      const combined = audio ? {...format,audio_codec:audio.audio_codec,
        size:format.size != null && audio.size != null ? format.size + audio.size : null,
        estimated_size:null} : format;
      choices.push({ids,format:combined,container});
      break;
    }
  }
  return choices.sort((a,b) => (b.format.height ?? 0)-(a.format.height ?? 0) || (b.format.fps ?? 0)-(a.format.fps ?? 0));
}
export function mediaQualityChoices(catalog, capability, youtubeOnly = false) {
  const available = catalog.formats.filter(fmt => mediaFormatAllowed(fmt,'original') &&
    (!youtubeOnly || directProtocols.has(fmt.protocol)));
  if (youtubeOnly) catalog = {...catalog, formats: available};
  const hasVideo = available.some(fmt => tracks(fmt)[0] === true);
  const hasAudio = available.some(fmt => tracks(fmt)[1] === true);
  const mode = youtubeOnly || hasVideo && hasAudio ? 'combined' : hasVideo ? 'video' : hasAudio ? 'audio' : 'original';
  const best = new Map();
  const directIds = new Set(available.filter(fmt => directProtocols.has(fmt.protocol)).map(fmt => fmt.format_id));
  const compatibility = choice => 8 * Number(h264(choice.format.video_codec)) +
    4 * Number(aac(choice.format.audio_codec)) + 2 * Number(choice.container === 'MP4') +
    Number(choice.ids.every(id => directIds.has(id)));
  for (const choice of mediaQuickChoices(catalog,mode,capability)) {
    const height = choice.format.height || 0;
    if (youtubeOnly && !height) continue;
    if (!best.has(height) || compatibility(choice) > compatibility(best.get(height))) {
      best.set(height,{...choice,mode});
    }
  }
  return [...best.values()];
}
export function mediaActivationAllowed(capability, draft, transfer, destination, busy = false) {
  return !busy && capability?.transfers === true && draft?.status === 'selected' && transfer?.allowed === true && destination.trim().length > 0;
}
export async function requestMediaActivation(api, capability, draft, mode, ids, destination, busy = false, dashGrant = null) {
  const transfer = draft?.catalog ? mediaTransferStatus(draft.catalog,mode,ids,draft.selection,capability,dashGrant) : {allowed:false,help:'media_transfer_help'};
  if (typeof api !== 'function' || !mediaActivationAllowed(capability,draft,transfer,destination,busy)) return {requested:false,activation_accepted:false,help:transfer.help};
  const body = {expected_revision:draft.revision,destination:destination.trim()};
  if (isDashActivation(transfer.help)) body.dash_activation_token = dashGrant.activation_token;
  const result = await api(`/media/drafts/${encodeURIComponent(draft.id)}/activate`,{method:'POST',body:JSON.stringify(body)},130000);
  return {requested:true,activation_accepted:result?.activation_accepted === true,help:transfer.help,result};
}
export function consumeMediaActivation(activation) {
  if (activation?.requested !== true) return {accepted:false,reason:'not_requested'};
  if (isDashActivation(activation.help) && activation.activation_accepted !== true) return {accepted:false,reason:'not_accepted'};
  return {accepted:true,result:activation.result};
}
const isDashActivation = help => help === 'media_transfer_dash_video_candidate' || help === 'media_transfer_dash_av_candidate';

// All requests reuse the authenticated application API. Only catalog metadata is rendered.
export function createMediaUI({api,formatBytes,escapeHTML:esc,defaultDestination=()=>'',startJob,youtubeOnly=false}) {
  const $ = id => document.getElementById(id);
  const panel = $('media-panel');
  if (!panel) return {refreshLocale(){},load(){}};
  const modeField = $('media-mode');
  const manualFormats = $('media-formats');
  const thumbnail = $('media-thumbnail');
  let thumbnailRequest = 0, thumbnailKey = '';
  let capability = null, dashGrant = null, rows = [], draft = null, mode = 'original', ids = [], quickChoices = [], busy = false, loading = false;
  let generation = 0, listGeneration = 0, capabilityGeneration = 0, editGeneration = 0, message = null, notice = '';
  const choices = new Map();
  const text = (id,value) => { const element = $(id); if (element) element.textContent = value; };
  const error = value => { message = value; text('media-error',value?.message || ''); $('media-error').hidden = !value; };
  const remember = () => { if (draft) choices.set(draft.id,{mode,ids:[...ids]}); };
  const focusResult = startedInside => {
    if (panel.getClientRects().length && (panel.contains(document.activeElement) || startedInside && document.activeElement === document.body)) $('media-draft-title').focus({preventScroll:true});
  };
  function loadThumbnail(key, reload = false) {
    if (!thumbnail || (!reload && key === thumbnailKey)) return;
    thumbnailKey = key;
    const request = ++thumbnailRequest;
    thumbnail.hidden = true;
    thumbnail.removeAttribute('src');
    if (!key) return;
    api('/media/drafts/'+encodeURIComponent(key)+'/thumbnail',{},8000).then(({image}) => {
      if (request === thumbnailRequest && draft?.id === key && image?.startsWith('data:image/')) {
        thumbnail.src = image;
        return thumbnail.decode().then(() => {
          if (request === thumbnailRequest && draft?.id === key) thumbnail.hidden = false;
        });
      }
    }).catch(() => {});
  }
  function accept(value, preserve = false, reloadThumbnail = false) {
    dashGrant = null;
    draft = value;
    loadThumbnail(value.id, reloadThumbnail);
    const saved = preserve ? choices.get(value.id) : null;
    mode = saved?.mode || value.selection?.mode || 'original';
    ids = [...(saved?.ids || value.selection?.format_ids || [])];
    remember();
  }
  function formatLabel(fmt) {
    const size = fmt.size != null ? t('media_exact',{size:formatBytes(fmt.size)}) : fmt.estimated_size != null ? t('media_estimated',{size:formatBytes(fmt.estimated_size)}) : t('media_size_unknown');
    const [video,audio] = tracks(fmt);
    const kind = video ? t(audio ? 'media_mode_combined' : 'media_mode_video') : t('media_mode_audio');
    return [fmt.height && `${fmt.height}p`, fmt.extension?.toUpperCase(), kind, fmt.fps && `${fmt.fps} fps`,
      fmt.language, size, fmt.video_codec !== 'none' && fmt.video_codec, fmt.audio_codec !== 'none' && fmt.audio_codec].filter(Boolean).join(' · ');
  }
  function selectionPayload(value) {
    return {schema_version:1,extractor:value.catalog.extractor,media_id:value.catalog.media_id,mode,format_ids:[...ids]};
  }
  function canDownload(destination) {
    if (!draft || !capability?.transfers || !destination.trim() || !mediaSelectionValid(draft.catalog,mode,ids)) return false;
    if (!modeField && !quickChoices.some(choice => choice.mode === mode &&
        choice.ids.length === ids.length && choice.ids.every(id=>ids.includes(id)))) return false;
    const choice = selectionPayload(draft);
    const status = mediaTransferStatus(draft.catalog,mode,ids,startJob ? choice : draft.selection,capability,dashGrant);
    return startJob ? status.allowed || status.help === 'media_transfer_dash_unavailable' && capability.dash :
      mediaActivationAllowed(capability,draft,status,destination,false);
  }
  function render() {
    text('media-capability',capability?.discovery ? t(capability?.transfers ? 'media_direct_available' : 'media_preview_only') : t('media_unavailable_ui'));
    panel.hidden = !(busy || draft || rows.length || message);
    $('media-cancel').hidden = !(busy && loading || capability?.busy);
    text('media-status',busy ? t(loading ? 'media_analyzing' : 'saving') : notice ? t(notice) : '');
    panel.setAttribute('aria-busy',String(busy));
    text('media-error',message?.message || '');
    const focus = document.activeElement?.id;
    const listFocus = document.activeElement?.dataset.mediaOpen;
    $('media-drafts').innerHTML = rows.map(row => `<li><button type="button" class="secondary" data-media-open="${esc(row.id)}" aria-pressed="${draft?.id === row.id}" ${busy ? 'disabled' : ''}>${esc(row.title)} · ${esc(t('media_state_'+row.status))}</button></li>`).join('') || `<li>${esc(t('media_empty'))}</li>`;
    $('media-detail').hidden = !draft;
    if (draft) {
      text('media-draft-title',draft.catalog.title);
      text('media-draft-state',t('media_state_'+draft.status));
      $('media-review').hidden = draft.status !== 'needs_review';
      text('media-saved',draft.selection ? t('media_saved_choice',{mode:t('media_mode_'+draft.selection.mode),ids:draft.selection.format_ids.join(', ')}) : t('media_no_choice'));
      if (modeField) {
        modeField.value = mode;
        modeField.disabled = busy;
      }
      if ($('media-quick-format')) {
        quickChoices = modeField ? mediaQuickChoices(draft.catalog,mode,capability) : mediaQualityChoices(draft.catalog,capability,youtubeOnly);
        $('media-quick-format').innerHTML = `<option value="">${esc(t('media_choose_quality'))}</option>` + quickChoices.map((choice,index) => {
          const label = modeField ? formatLabel({...choice.format,extension:choice.container}) :
            choice.format.height ? choice.format.height + 'p' : t(choice.mode==='audio' ? 'media_mode_audio' : 'media_mode_original');
          return `<option value="${index}">${esc(label)}</option>`;
        }).join('');
        const quickIndex = quickChoices.findIndex(choice => (!choice.mode || choice.mode === mode) &&
          choice.ids.length === ids.length && choice.ids.every(id=>ids.includes(id)));
        $('media-quick-format').value = quickIndex < 0 ? '' : String(quickIndex);
        $('media-quick-format').disabled = busy || !quickChoices.length;
      }
      if (manualFormats) manualFormats.innerHTML = draft.catalog.formats.filter(fmt => mediaFormatAllowed(fmt,mode))
        .sort((a,b) => (b.height ?? 0)-(a.height ?? 0) || (b.fps ?? 0)-(a.fps ?? 0))
        .map((fmt,index) => `<label class="media-format" for="media-format-${index}"><input id="media-format-${index}" type="checkbox" data-media-format="${esc(fmt.format_id)}" ${ids.includes(fmt.format_id) ? 'checked' : ''} ${busy || !ids.includes(fmt.format_id) && !canAdd(fmt.format_id) ? 'disabled' : ''}><span>${esc(formatLabel(fmt))}</span></label>`).join('');
      text('media-choice',ids.length ? t('media_choice',{ids:ids.join(', ')}) : '');
      if ($('media-save')) $('media-save').disabled = busy || !mediaSelectionValid(draft.catalog,mode,ids);
      const selection = modeField ? draft.selection : selectionPayload(draft);
      const transfer = mediaTransferStatus(draft.catalog,mode,ids,selection,capability,dashGrant);
      const help = modeField || ids.length && !transfer.allowed ? transfer.help :
        !quickChoices.length ? youtubeOnly ? 'youtube_quality_unavailable' : 'media_quality_unavailable' : '';
      text('media-transfer-help', help ? t(help) : '');
      $('media-activate').disabled = busy || !canDownload($('media-destination').value);
      $('media-destination').disabled = busy;
      if ($('media-pick-directory')) $('media-pick-directory').disabled = busy;
      $('media-refresh').disabled = busy || !capability?.discovery || capability?.busy;
      $('media-delete').disabled = busy;
      if ($('media-clear')) $('media-clear').disabled = busy;
    }
    if (focus && $(focus) && !$(focus).disabled) $(focus).focus({preventScroll:true});
    if (listFocus) [...$('media-drafts').querySelectorAll('button')].find(node => node.dataset.mediaOpen === listFocus && !node.disabled)?.focus({preventScroll:true});
  }
  function canAdd(id) {
    if (mode !== 'combined') return !ids.length;
    if (!ids.length) return true;
    return mediaSelectionValid(draft.catalog,mode,[...ids,id]);
  }
  async function loadList() {
    if (youtubeOnly) return;
    const current = ++listGeneration;
    try { const result = await api('/media/drafts'); if (current !== listGeneration) return; if (!Array.isArray(result)) return; rows = result; render(); }
    catch (err) { if (current === listGeneration && capability) { error(err); render(); } }
  }
  async function open(id) {
    remember(); const current = ++generation, edits = editGeneration, startedInside = panel.contains(document.activeElement); error(null); notice = '';
    try {
      const value = await api(`/media/drafts/${encodeURIComponent(id)}`);
      if (current !== generation || edits !== editGeneration) return;
      accept(value,true); render();
      await loadDashGrant(value,current,editGeneration);
      if (current === generation) { render(); focusResult(startedInside); }
    }
    catch (err) { if (current === generation && edits === editGeneration) { error(err); render(); } }
  }
  async function mutate(action, source) {
    if (busy) return;
    const current = ++generation, edits = editGeneration, previous = draft, startedInside = panel.contains(document.activeElement);
    if (action === 'activate') {
      if (!canDownload($('media-destination').value)) return;
    }
    let accepted = false;
    busy = true; loading = action === 'preview' || action === 'refresh'; notice = ''; error(null); render();
    try {
      let result;
      if (action === 'preview') result = await api('/media/preview',{method:'POST',body:JSON.stringify({source})},130000);
      else {
        const body = {expected_revision:previous.revision};
        if (action === 'selection') body.selection = selectionPayload(previous);
        if (action === 'activate') {
          let ready = previous;
          if (startJob && (previous.selection?.mode !== mode || previous.selection.format_ids.join() !== ids.join())) {
            body.selection = selectionPayload(previous);
            ready = await api(`/media/drafts/${encodeURIComponent(previous.id)}/selection`,{method:'POST',body:JSON.stringify(body)},130000);
            if (current !== generation || edits !== editGeneration) return;
            accept(ready);
            await loadDashGrant(ready,current,edits);
          }
          if (current !== generation || edits !== editGeneration) return;
          const activation = await requestMediaActivation(api,capability,ready,mode,ids,$('media-destination').value,false,dashGrant);
          if (current !== generation || edits !== editGeneration) return;
          const consumed = consumeMediaActivation(activation);
          if (!consumed.accepted) {
            if (consumed.reason === 'not_accepted') throw new Error(t('media_candidate_activation_not_accepted'));
            return;
          }
          result = consumed.result;
          dashGrant = null;
          if (startJob) await startJob(result.id);
        } else result = await api(`/media/drafts/${encodeURIComponent(previous.id)}/${action}`,{method:'POST',body:JSON.stringify(body)},130000);
      }
      if (current !== generation) return;
      if (action === 'delete') { choices.delete(previous.id); draft = null; loadThumbnail(''); ids = []; }
      else if (action !== 'activate' && edits === editGeneration) {
        accept(result,false,action === 'refresh' || youtubeOnly && action === 'preview'); accepted = true;
        if (action === 'preview' && !result.selection) {
          mode = youtubeOnly ? 'combined' : ['combined','video','audio','original'].find(value => mediaQuickChoices(result.catalog,value,capability).length) || 'original';
          remember();
        }
        if (action === 'selection' || action === 'refresh') await loadDashGrant(result,current,editGeneration);
        if (current !== generation || edits !== editGeneration) return;
      }
      notice = action === 'activate' ? startJob ? 'media_started' : 'media_activated' : action === 'selection' ? 'media_selection_saved' : action === 'delete' ? 'media_deleted' : 'media_preview_saved';
      await loadList();
    } catch (err) {
      if (current === generation) {
        error(err);
        if (action === 'activate' && edits === editGeneration) await loadDashGrant(previous,current,edits,true);
      }
    }
    finally {
      if (current === generation) {
        busy = false; loading = false; await loadCapability();
        if (current === generation) {
          render();
          if (accepted && action === 'preview' && panel.getClientRects().length) {
            $('media-draft-title').focus({preventScroll:true});
            $('media-detail').scrollIntoView({block:'start',inline:'nearest'});
          }
          if (accepted && action === 'refresh') focusResult(startedInside);
        }
      }
    }
    return accepted;
  }
  $('media-drafts').onclick = event => { const button = event.target.closest('[data-media-open]'); if (button && !busy) return open(button.dataset.mediaOpen); };
  if (modeField) modeField.onchange = event => { mode = event.target.value; ids = []; dashGrant = null; editGeneration++; remember(); notice = ''; render(); };
  if ($('media-quick-format')) $('media-quick-format').onchange = event => {
    const choice = event.target.value === '' ? null : quickChoices[Number(event.target.value)];
    if (choice?.mode) mode = choice.mode;
    ids = choice ? [...choice.ids] : [];
    dashGrant = null; editGeneration++; remember(); notice = ''; render();
  };
  if (manualFormats) manualFormats.onchange = event => {
    const input = event.target.closest('[data-media-format]'); if (!input || busy) return;
    const id = input.dataset.mediaFormat;
    if (input.checked && canAdd(id)) ids.push(id); else ids = ids.filter(value => value !== id);
    dashGrant = null; editGeneration++; remember(); notice = ''; render();
  };
  $('media-destination').oninput = render;
  if ($('media-pick-directory')) $('media-pick-directory').onclick = async () => {
    const current = generation, field = $('media-destination'), value = field.value;
    try {
      const result = await api('/pick-directory',{method:'POST',body:JSON.stringify({path:value})},300000);
      if (current === generation && field.value === value && result.path) { field.value = result.path; render(); }
    } catch (err) { if (current === generation) error(err); }
  };
  $('media-activate').onclick = () => mutate('activate');
  if ($('media-save')) $('media-save').onclick = () => mutate('selection');
  if ($('media-clear')) $('media-clear').onclick = () => { ids = []; dashGrant = null; editGeneration++; remember(); notice = ''; render(); };
  $('media-refresh').onclick = () => mutate('refresh');
  $('media-delete').onclick = () => mutate('delete');
  $('media-cancel').onclick = async () => {
    const current = ++generation;
    editGeneration++;
    dashGrant = null;
    try {
      await api('/media/cancel',{method:'POST'});
      if (current !== generation) return;
      busy = false;
      loading = false;
      error(null);
      notice = 'media_cancel_requested';
      await loadCapability();
      if (current === generation) render();
    } catch (err) {
      if (current !== generation) return;
      busy = false;
      loading = false;
      dashGrant = null;
      error(err);
      await loadCapability();
      if (current === generation) render();
    }
  };
  async function loadCapability() {
    const current = ++capabilityGeneration;
    try { const value = await api('/media/capabilities'); if (current === capabilityGeneration) capability = value; }
    catch { if (current === capabilityGeneration) capability = {discovery:false}; }
  }
  async function loadDashGrant(value, expectedGeneration, expectedEdits, silent = false) {
    const saved = value?.selection;
    const format = saved?.format_ids?.length === 1 ? value.catalog?.formats?.find(item=>item.format_id===saved.format_ids[0]) : null;
    const pair = saved && dashAudioVideo(value.catalog,saved.mode,saved.format_ids);
    const videoOnly = saved?.mode === 'video' && format && dashProtocols.has(format.protocol) &&
      h264(format.video_codec) && format.audio_codec === 'none' && format.drm !== true;
    if (!pair && !videoOnly) return;
    try {
      const result = await api(`/media/drafts/${encodeURIComponent(value.id)}/dash-video-capability`,{
        method:'POST',body:JSON.stringify({expected_revision:value.revision})
      });
      if (expectedGeneration !== generation || expectedEdits !== editGeneration ||
          draft?.id !== value.id || draft?.revision !== value.revision) return;
      dashGrant = exactKeys(result,pair ? dashAVGrantKeys : dashGrantKeys) ? result : null;
      if (!dashGrant && !silent) error(new Error('media_dash_activation_required'));
    } catch (err) {
      if (expectedGeneration === generation && expectedEdits === editGeneration) {
        dashGrant = null;
        if (!silent) error(err);
      }
    }
  }
  async function load() {
    if (!$('media-destination').value) $('media-destination').value = defaultDestination();
    await loadCapability();
    render(); await loadList();
  }
  render();
  return {load,refreshLocale:render,
    review(source) {
      if (!$('media-destination').value) $('media-destination').value = defaultDestination();
      return mutate('preview',source);
    },
    clearResult() {
      if (busy) return;
      generation++; remember(); draft = null; loadThumbnail(''); dashGrant = null; notice = ''; error(null); render();
    }};
}
