import {createMediaUI} from './media.js';
import {t, plural, getLocale, setLocale, intlLocale, formatNumber, localizeDocument, errorMessage, diagnosticMessage} from './i18n.js';
// The UI keeps only one manifest page. The server owns transfer state and persistence.
export const PAGE_SIZE = 100;
export const labels = Object.defineProperties({},Object.fromEntries(['indexing','ready','running','paused','completed','failed','cancelled','pending','queued','downloading','verifying','skipped','checking'].map(key => [key,{get:() => t(key),enumerable:true}])));
export function formatBytes(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value)) || Number(value) < 0) return t('unknown');
  const bytes = Number(value); const unit = Math.min(Math.floor(Math.log(Math.max(bytes, 1)) / Math.log(1024)), 4);
  return `${(bytes / 1024 ** unit).toLocaleString(intlLocale(), {maximumFractionDigits: unit ? 1 : 0})} ${['B','KiB','MiB','GiB','TiB'][unit]}`;
}
export function fraction(bytes, size) { return size > 0 && Number.isFinite(size) ? Math.min(1, Math.max(0, (Number(bytes) || 0) / size)) : null; }
function transferTotal(job) { return job.track_progress ? job.track_progress.total_bytes : job.total_bytes; }
export function totalSize(job) {
  const total = transferTotal(job);
  return total == null && !job.track_progress && job.known_total_bytes != null ?
    t('known_total',{size:formatBytes(job.known_total_bytes)}) : formatBytes(total);
}
export function transferred(job) { return Math.max(0, Number(job.track_progress?.bytes ?? job.downloaded_bytes ?? job.completed_bytes) || 0); }
export const verificationLabels = Object.defineProperties({},Object.fromEntries(Object.entries({'source-sha256':'verified_sha256','source-sha1':'verified_sha1','source-md5':'verified_md5','size-only':'verified_size','local-assembly':'verified_assembly',unverified:'unverified'}).map(([key,value]) => [key,{get:() => t(value),enumerable:true}])));
export function waitingForRetry(job, now = Date.now() / 1000) {
  const retryAt = Number(job.retry_at);
  return ['running','indexing'].includes(job.state) && Number.isFinite(retryAt) && retryAt > now && !(job.active || []).length;
}
export function retryNotice(job, now = Date.now() / 1000) {
  if (!waitingForRetry(job, now)) return '';
  return t('retry_notice',{date:new Date(Number(job.retry_at)*1000).toLocaleString(intlLocale()),hint:job.state === 'indexing' ? t('retry_index') : t('retry_download')});
}
export function eta(job) {
  if (job.state === 'completed' && job.index_complete) return t('finished');
  const total = transferTotal(job);
  if (job.state !== 'running' || job.track_progress?.assembling || waitingForRetry(job) || !(job.speed > 0) || total == null || !job.index_complete) return '—';
  const seconds = Math.max(0, Math.ceil((total - transferred(job)) / job.speed));
  if (seconds < 60) return `${formatNumber(seconds)} s`;
  if (seconds < 3600) return `${formatNumber(Math.ceil(seconds / 60))} min`;
  return `${formatNumber(Math.floor(seconds / 3600))} h ${formatNumber(Math.ceil((seconds % 3600) / 60))} min`;
}
export function escapeHTML(value) { return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
export const BATCH_LIMIT = 50;
export const BATCH_BODY_LIMIT = 65536;
export function sourceLines(text) { return String(text).split(/\r?\n/).map(line => line.trim()).filter(Boolean); }
export function batchPayload(sources, fields = {}) {
  if (!sources.length || sources.length > BATCH_LIMIT) throw localizedError(() => t('batch_bounds'),'batch_bounds');
  const body = JSON.stringify({...fields,sources});
  if (new TextEncoder().encode(body).length > BATCH_BODY_LIMIT) throw localizedError(() => t('batch_size'),'batch_size');
  return body;
}
export function selectableBatchItem(item) { return item.valid === true && item.duplicate_of == null; }
export function selectedBatchSources(items, selected) { return items.filter(item => selectableBatchItem(item) && selected.has(item.index)).map(item => item.source); }
export function providerLabel(job) { return ({http:'HTTP/HTTPS','google-drive':'Google Drive','github-release':'GitHub Releases',dropbox:'Dropbox','wikimedia-commons':'Wikimedia Commons','rss-media':t('rss_media_provider'),media:t('media_provider'),'page-gallery':t('gallery_title')})[job.provider] || t('source'); }
export function batchItemDescription(item) {
  if (!item.valid) return errorMessage(item) || t('unsupported');
  if (item.duplicate_of != null) return t('duplicate',{number:formatNumber(Number(item.duplicate_of)+1)});
  return t('recognized',{provider:providerLabel(item),kind:({file:t('file'),folder:t('folder')})[item.kind] || t('resource'),existing:item.existing_job_id ? t('existing') : ''});
}
export function historyWindow(history, now = Date.now() / 1000) {
  return (Array.isArray(history) ? history : []).map(p => ({t:Number(p.t) > 1e12 ? Number(p.t) / 1000 : Number(p.t), speed:Math.max(0, Number(p.speed) || 0)})).filter(p => Number.isFinite(p.t) && p.t >= now - 60 && p.t <= now + 2).sort((a,b) => a.t - b.t);
}

export function requestOptions(options = {}) {
  const json = options.method === 'POST' || options.body !== undefined;
  return {...options, ...(json ? {body:options.body ?? '{}'} : {}), headers:{...(json ? {'Content-Type':'application/json'} : {}), ...options.headers}};
}
export function visibleJobs(jobs, view = 'queue') { return jobs.filter(job => view === 'library' ? job.state === 'completed' : view === 'history' ? ['completed','cancelled','failed'].includes(job.state) : !['completed','cancelled'].includes(job.state)); }
function jobOutcomeNotice(previous, current) {
  const previousStates = new Map(previous.map(job => [job.id, job.state]));
  const changes = {completed:[], failed:[]};
  for (const job of current) {
    const prior = previousStates.get(job.id);
    if (prior && prior !== job.state && prior !== 'checking' && Object.hasOwn(changes, job.state)) {
      changes[job.state].push(job);
    }
  }
  return Object.entries(changes).filter(([, jobs]) => jobs.length).map(([state, jobs]) => (
    jobs.length === 1 && jobs[0].name
      ? t(`job_outcome_${state}_named`, {name:jobs[0].name})
      : plural(`job_outcome_${state}`, jobs.length)
  )).join(' ');
}
export function libraryJobs(jobs, {search = '', provider = '', sort = 'recent'} = {}) {
  const term = search.trim().toLocaleLowerCase(getLocale());
  return visibleJobs(jobs,'library').filter(job => (!provider || job.provider === provider) && (!term || `${job.name || ''} ${job.destination || ''}`.toLocaleLowerCase(getLocale()).includes(term))).sort((a,b) => sort === 'name' ? String(a.name || '').localeCompare(String(b.name || ''),getLocale()) : sort === 'size' ? (Number(b.total_bytes) || 0) - (Number(a.total_bytes) || 0) : (Number(b.created) || 0) - (Number(a.created) || 0));
}
export function preferenceDefaults(value = {}) {
  return {default_destination:typeof value.default_destination === 'string' ? value.default_destination : '',default_concurrency:Number.isInteger(value.default_concurrency) && value.default_concurrency >= 1 && value.default_concurrency <= 8 ? value.default_concurrency : 4,reduced_motion:value.reduced_motion === true,locale:value.locale === 'es' ? 'es' : 'en'};
}
export function batchJobIds(batch) { return new Set((batch?.items || []).map(item => item.job_id).filter(Boolean)); }
export function groupJobs(jobs, batch) { if (!batch) return jobs; const ids = batchJobIds(batch); return jobs.filter(job => ids.has(job.id)); }
export function groupActionNotice(result, action) {
  const items = Array.isArray(result.items) ? result.items : [];
  const errors = items.filter(item => item.status === 'error').length;
  const skipped = items.filter(item => item.status === 'skipped').length;
  const cancelled = items.filter(item => item.status === 'skipped' && item.state === 'cancelled').length;
  const applied = items.filter(item => item.status === 'ok').length;
  let message = action === 'retry-creation'
    ? t('group_created',{created:formatNumber(Number(result.created_count)||0),errors:formatNumber(errors)})
    : t('group_applied',{applied:formatNumber(applied),errors:formatNumber(errors),skipped:formatNumber(skipped)});
  if (cancelled) message += plural('cancelled',cancelled);
  if (result.partial && !errors) message += t('partial_result');
  if (action === 'cancel') message += t('files_retained');
  return {message, warning:Boolean(result.partial || errors || skipped)};
}
export function priorityOptions(priority = 0) {
  const value = Math.max(0,Math.min(10,Math.trunc(Number(priority) || 0)));
  return [...new Set([0,5,10,value])].sort((a,b) => a-b).map(n => `<option value="${n}"${n === value ? ' selected' : ''}>${({0:t('normal'),5:t('high'),10:t('urgent')})[n] || t('custom')} (${n})</option>`).join('');
}
export function saveBlob(blob, filename, doc = document, urls = URL) {
  const url = urls.createObjectURL(blob), anchor = doc.createElement('a');
  anchor.href = url; anchor.download = filename; doc.body.append(anchor);
  try { anchor.click(); } finally { anchor.remove(); setTimeout(() => urls.revokeObjectURL(url),1000); }
}
export function startReportDownload(path, doc = document) {
  const match = typeof path === 'string' && path.match(/^\/exports\/(support\/)?[0-9a-f]{48}$/);
  if (!match || match[0] !== path) {
    throw localizedError(() => t('report_download_invalid'));
  }
  const anchor = doc.createElement('a');
  anchor.href = path; anchor.download = match[1] ? 'dla-support.json' : 'dla-batch.jsonl'; doc.body.append(anchor);
  try { anchor.click(); } finally { anchor.remove(); }
}
export function jobProgress(job) {
  if (!job.index_complete) return null;
  if (job.state === 'completed') return 1;
  return fraction(transferred(job), transferTotal(job)) ?? (job.track_progress ? null : fraction(job.completed_files, job.total_files));
}
export function stateLabel(job, now = Date.now() / 1000) {
  if (job.state === 'cancelled') return t('cancelled');
  if (job.index_state === 'failed') return t('index_failed');
  if (waitingForRetry(job, now)) return t('retry_wait');
  if (job.state === 'running' && !job.index_complete) return t('running_index');
  return labels[job.state] || job.state;
}
export function selectionEditable(job, summary) {
  return Boolean(job?.index_complete && summary?.editable && !job.index_active && !(job.active || []).length && !['running','indexing','checking'].includes(job.state));
}
export function selectionSummary(summary = {}) {
  return t('selection_summary',{selected:plural('selected_count',Number(summary.selected_count)||0),files:plural('file_count',Number(summary.total_count)||0),size:formatBytes(summary.selected_known_bytes??0),unknown:formatNumber(Number(summary.selected_unknown_count)||0),provisional:summary.index_complete ? '' : t('provisional_index')});
}
export function folderBreadcrumbs(folder = '') {
  const crumbs = [{name:t('root'),path:''}]; let path = '';
  for (const name of folder.split('/').filter(Boolean)) { path = path ? `${path}/${name}` : name; crumbs.push({name,path}); }
  return crumbs;
}
export function folderSelectionPayload(selected, folder, search = '', extension = '') {
  return {selected,folder,...(search ? {search} : {}),...(extension ? {extension} : {})};
}
export function treeRowMarkup(item, index, editable) {
  const esc = escapeHTML, folder = item.kind === 'folder';
  return `<tr><td><input type="checkbox" class="tree-checkbox" data-tree-index="${index}" data-focus-key="${esc(`select:${item.kind}:${item.path}`)}" aria-label="${esc(`${item.selected === null ? t('partial_selection')+': ' : ''}${folder ? t('include_folder') : t('include_file')} ${item.name}`)}" ${item.selected === true ? 'checked' : ''} ${!editable || item.selectable === false ? 'disabled' : ''}></td><td title="${esc(item.path)}"><div class="file-name">${icon(folder ? 'folder' : 'file')}${folder ? `<button class="tree-folder" data-focus-key="${esc(`folder:${item.path}`)}" data-tree-folder="${esc(item.path)}">${esc(item.name)}</button>` : `<span>${esc(item.name)}</span>`}</div>${folder && item.selected === null ? `<small>${esc(t('partial_selection'))}</small>` : ''}</td><td>${formatBytes(item.size)}</td><td>${folder ? t('folder') : esc(labels[item.state] || item.state || t('pending'))}${!folder && item.selected === false ? `<small>${esc(t('excluded'))}</small>` : ''}</td></tr>`;
}
const paths = {index:'M8 3H3v5M16 3h5v5M21 16v5h-5M8 21H3v-5M7 12h10',verify:'m5 12 4 4L19 6',rename:'m4 16 12-12 4 4-12 12H4z',pause:'M8 5v14M16 5v14',resume:'m8 5 11 7-11 7z',start:'M12 3v13m-5-5 5 5 5-5M5 18v3h14v-3',cancel:'m6 6 12 12M6 18 18 6',retry:'M20 7v5h-5M20 12a8 8 0 1 0-2 6',open:'M9 5H4v15h15v-5M13 4h7v7M11 13l9-9',file:'M5 3h9l5 5v13H5zM14 3v6h5',folder:'M3 7h7l3 3h8v10H3zM3 7V4h7l3 3',scan:'M8 3H3v5M16 3h5v5M21 16v5h-5M8 21H3v-5M7 12h10',left:'m14 6-6 6 6 6',right:'m10 6 6 6-6 6'};
const icon = name => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[name] || paths.file}"/></svg>`;
const esc = escapeHTML;
export function localizedError(render, code = '') {
  const error = new Error();
  Object.defineProperty(error,'message',{get:render});
  error.code = code;
  return error;
}
const projectErrorFields = new Map([
  ...['provider_url_required','provider_folder_source_required','provider_drive_folder_required',
      'provider_folder_id_ambiguous','provider_folder_link_unsupported','provider_drive_id_invalid',
      'provider_resource_key_invalid','provider_resource_key_ambiguous','provider_google_url_forbidden',
      'provider_google_native_unsupported','provider_file_parameters_invalid','provider_file_parameters_ambiguous',
      'provider_file_parameters_unsupported','provider_download_file_ambiguous','provider_drive_file_link_unsupported',
      'provider_github_source_invalid','batch_bounds','batch_size','batch_source_invalid'].map(code => [code,'source']),
  ...['destination_absolute','destination_unavailable','destination_required','destination_existing_required',
      'destination_forbidden','destination_missing'].map(code => [code,'destination']),
  ['project_name_invalid','project-name'], ['concurrency_invalid','concurrency']
]);
export function projectErrorField(code) { return projectErrorFields.get(code); }
export function setFieldError(field, errorId, invalid) {
  const description = field.getAttribute('aria-describedby') || '';
  const descriptions = description.split(/\s+/).filter(id => id && id !== errorId);
  if (invalid) {
    descriptions.push(errorId);
    if (field.getAttribute('aria-invalid') !== 'true') field.setAttribute('aria-invalid','true');
  } else if (field.getAttribute('aria-invalid') !== null) {
    field.removeAttribute('aria-invalid');
  }
  const updated = descriptions.join(' ');
  if (updated === description) return;
  if (updated) field.setAttribute('aria-describedby',updated);
  else field.removeAttribute('aria-describedby');
}
const placeholder = (youtubeOnly = false) => '<div class="detail-placeholder">'+icon('folder')+`<h2>${esc(t('placeholder_title'))}</h2><p>${esc(t(youtubeOnly ? 'youtube_transfer_details' : 'placeholder_body'))}${youtubeOnly ? '' : `<br>${esc(t('placeholder_help'))}`}</p></div>`;
if (typeof document !== 'undefined') boot();

function boot() {
  const $ = id => document.getElementById(id);
  const regionMarkup = new WeakMap();
  const setText = (node,value) => { const text = String(value ?? ''); if (node.textContent !== text) node.textContent = text; };
  const setAttr = (node,name,value) => { if (node.getAttribute(name) !== value) node.setAttribute(name,value); };
  const focusedKey = root => root?.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
  const restoreKey = (root,key) => { if (key) [...root.querySelectorAll('[data-focus-key]')].find(node => node.dataset.focusKey === key && !node.disabled)?.focus({preventScroll:true}); };
  function replaceRegion(root,markup) {
    if (regionMarkup.get(root) === markup) return;
    regionMarkup.set(root,markup); root.innerHTML = markup;
  }
  for (const dialog of document.querySelectorAll('dialog')) dialog.addEventListener('keydown',event => {
    if (event.key !== 'Tab') return;
    const controls = [...dialog.querySelectorAll('button,input,select,textarea,a[href],[tabindex]')].filter(node => !node.disabled && node.tabIndex >= 0 && node.getClientRects().length);
    if (!controls.length) { event.preventDefault(); return; }
    if (event.shiftKey && document.activeElement === controls[0]) { event.preventDefault(); controls.at(-1).focus(); }
    else if (!event.shiftKey && document.activeElement === controls.at(-1)) { event.preventDefault(); controls[0].focus(); }
  });
  const esc = escapeHTML;
  const fragment = new URLSearchParams(location.hash.slice(1));
  let token = fragment.get('token');
  // Never persist credentials in localStorage or send them in query strings.
  if (token) { sessionStorage.setItem('drive-direct-token', token); history.replaceState(null, '', location.pathname + location.search); }
  else token = sessionStorage.getItem('drive-direct-token');
  const youtubeOnly = document.documentElement.classList.contains('youtube-release');
  if (youtubeOnly) {
    for (const [before, after] of [
      ['hero_one', 'youtube_hero'], ['hero_description', 'youtube_help'],
      ['paste_drag', 'youtube_source'], ['queue_empty_help', 'youtube_help'],
      ['placeholder_full', 'youtube_transfer_details'], ['prefs_description', 'youtube_preferences'],
      ['empty_destination', 'youtube_empty_destination'],
    ]) document.querySelector(`[data-i18n="${before}"]`).dataset.i18n = after;
    $('discover-source').rows = 1;
    $('discover-source').inputMode = 'url';
    $('discover-source').setAttribute('placeholder', 'https://www.youtube.com/watch?v=…');
    $('discover-source').removeAttribute('aria-describedby');
  }
  let view = youtubeOnly ? 'discover' : 'queue', initialJobsLoaded = false, preferences = preferenceDefaults(), renderedLibrary = '';
  const viewSelections = new Map();
  let stateGeneration = 0, selectionGeneration = 0;
  let groupId = '', groupGeneration = 0, groupBusy = false, lastGroups = 0;
  const groupSnapshots = new Map();
  const groupActionNotices = new Map();
  let jobs = [], selected = null, requestedSelection = null, offset = 0, fileTotal = 0, pollBusy = false, fileBusy = false, pendingFiles = false, stopped = false, lastFiles = 0, fileGeneration = 0, searchTimer, diskTimer, chartPoints = [];
  const inFlight = new Set();
  const treeStates = new Map(), selectionBusy = new Set();
  let treeGeneration = 0, treeRequest = 0, treeTimer, lastTree = 0, treeLoading = null;
  const treeState = () => treeStates.get(selected);
  const localizedMessages = new Map();
  const localizedText = (id,render) => { localizedMessages.set(id,render); setText($(id),render()); };
  const messageText = value => typeof value === 'function' ? value() : value instanceof Error ? value.message : value;
  const announce = value => localizedText('announcement',() => messageText(value));
  const connectionError = message => { localizedText('connection',() => messageText(message)); $('connection').hidden = false; localizedText('connection-label',() => t('connection_lost')); };
  async function api(path, options = {}, timeoutMs = 20000, responseType = 'json') {
    const mutation = options.method === 'POST' && !path.startsWith('/source/');
    if (mutation) stateGeneration++;
    if (!token) throw localizedError(() => t('missing_token'));
    const controller = new AbortController(); const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const prepared = requestOptions(options);
      const response = await fetch(`/api${path}`, {...prepared, signal:controller.signal, headers:{...prepared.headers, 'X-App-Token':token}});
      if (response.ok && responseType === 'blob') return await response.blob();
      let data; try { data = await response.json(); } catch { data = {}; }
      if (!response.ok) {
        if (response.status === 401 || response.status === 403) { stopped = true; throw localizedError(() => t('rejected_token')); }
        throw localizedError(() => errorMessage(data || {}) || t('operation_failed',{status:response.status}), data?.error_code);
      }
      return data;
    } catch (error) { if (error.name === 'AbortError') throw localizedError(() => t('timeout')); throw error; }
    finally { clearTimeout(timeout); if (mutation) stateGeneration++; }
  }
  const mediaUI = createMediaUI({api,formatBytes,escapeHTML,youtubeOnly,defaultDestination:()=>preferences.default_destination,
    startJob:async id => {
      await api(`/jobs/${encodeURIComponent(id)}/start`,{method:'POST'});
      requestedSelection = id; view = 'queue'; syncView(); await poll();
    }});
  const currentJob = () => jobs.find(j => j.id === selected);
  const filteredJobs = () => view === 'library' ? jobs : groupJobs(jobs, groupId ? groupSnapshots.get(groupId) : null);
  function groupError(message) { localizedText('group-error',() => messageText(message)); $('group-error').hidden = !messageText(message); }
  function renderGroupControls() {
    const batch = groupSnapshots.get(groupId);
    for (const button of $('group-toolbar').querySelectorAll('button')) button.disabled = !groupId || !batch || groupBusy;
    $('group-select').disabled = groupBusy;
    $('group-summary').textContent = groupId && batch ? t('group_counts',{projects:formatNumber(batchJobIds(batch).size),errors:formatNumber((batch.items||[]).filter(item => item.status === 'error').length)}) : '';
  }
  function reconcileSelection() {
    if (['discover','settings'].includes(view)) { renderJobs(); return; }
    const visible = visibleJobs(filteredJobs(),view);
    if (!visible.some(job => job.id === selected)) {
      const ownedFocus = $('detail').contains(document.activeElement);
      selected = null; fileGeneration++; $('detail').innerHTML = placeholder(youtubeOnly);
      if (visible.length) { selectJob(visible[0].id); if (ownedFocus) $('detail-title').focus({preventScroll:true}); return; }
      if (ownedFocus) $('workspace-title').focus({preventScroll:true});
    }
    renderJobs();
  }
  async function loadGroup(id = groupId, generation = groupGeneration) {
    if (!id) return;
    try {
      const batch = await api(`/batches/${encodeURIComponent(id)}`);
      if (!Array.isArray(batch.items)) throw localizedError(() => t('invalid_group'));
      if (generation !== groupGeneration || id !== groupId) return;
      groupSnapshots.set(id,batch); groupError(groupActionNotices.get(id) || ''); reconcileSelection();
    } catch (error) {
      if (generation === groupGeneration && id === groupId) groupError(() => `${error.message} ${groupSnapshots.has(id) ? t('last_filter') : t('all_until_group')}`);
    } finally { renderGroupControls(); }
  }
  async function loadGroups() {
    lastGroups = Date.now();
    try {
      const batches = await api('/batches');
      if (!Array.isArray(batches)) throw localizedError(() => t('invalid_groups'));
      const focused = $('group-select') === document.activeElement;
      $('group-select').innerHTML = `<option value="">${esc(t('all_projects'))}</option>` + batches.map(batch => `<option value="${esc(batch.id)}">${esc(batch.name || t('saved_group'))} · ${formatNumber(Number(batch.job_count) || 0)}</option>`).join('');
      if (groupId && !batches.some(batch => batch.id === groupId)) $('group-select').insertAdjacentHTML('beforeend',`<option value="${esc(groupId)}">${esc(t('selected_group'))}</option>`);
      $('group-select').value = groupId;
      if (focused) $('group-select').focus({preventScroll:true});
      await loadGroup();
    } catch (error) { groupError(error); }
  }
  function progressMarkup(value, label = t('progress')) {
    return `<progress class="progress-track" max="100" aria-label="${esc(label)}" ${value == null ? `aria-valuetext="${esc(t('unknown_total'))}"` : `value="${value * 100}"`}></progress>`;
  }
  const jobCards = new Map();
  function updateJobCards(visible) {
    const list = $('jobs'), visibleIds = new Set(visible.map(job => job.id));
    const focused = list.contains(document.activeElement) ? document.activeElement.closest('[data-job]') : null;
    for (const [id, card] of jobCards) {
      if (!visibleIds.has(id)) {
        card.button.remove();
        jobCards.delete(id);
      }
    }
    let next = list.firstElementChild;
    for (const job of visible) {
      let card = jobCards.get(job.id);
      if (!card) {
        const button = $('job-card').content.firstElementChild.cloneNode(true);
        button.dataset.job = job.id;
        card = {button, title:button.querySelector('.job-title'), counts:button.querySelector('.job-meta span'),
          state:button.querySelector('.badge'), progress:button.querySelector('progress'),
          volume:button.querySelector('.job-bottom span'), rate:button.querySelector('.job-bottom span:last-child')};
        jobCards.set(job.id,card);
      }
      const active = job.id === selected, value = jobProgress(job);
      card.button.classList.toggle('selected',active);
      setAttr(card.button,'aria-pressed',String(active));
      setText(card.title,job.name || t('project'));
      setText(card.counts,t('files_counts',{completed:formatNumber(Number(job.completed_files)||0),
        total:job.total_files == null ? '—' : formatNumber(job.total_files),
        provisional:job.index_complete ? '' : '+',noun:plural('file_word',Number(job.total_files)||0)}));
      setAttr(card.state,'class',`badge ${job.state}`);
      setText(card.state,stateLabel(job));
      setAttr(card.progress,'aria-label',t('progress'));
      if (value == null) {
        card.progress.removeAttribute('value');
        setAttr(card.progress,'aria-valuetext',t('unknown_total'));
      } else {
        card.progress.removeAttribute('aria-valuetext');
        setAttr(card.progress,'value',String(value * 100));
      }
      setText(card.volume,t('received_bytes',{size:formatBytes(transferred(job))}));
      setText(card.rate,job.track_progress?.assembling ? t('joining_tracks') : job.state === 'running' ? `${formatBytes(job.speed || 0)}/s` :
        value == null ? t('calculating') : `${formatNumber(Math.round(value * 100))} %${transferTotal(job) == null ? t('file_percent') : ''}`);
      if (card.button !== next) list.insertBefore(card.button,next);
      next = card.button.nextElementSibling;
    }
    if (focused && document.activeElement !== focused) {
      (list.contains(focused) ? focused : $('workspace-title')).focus({preventScroll:true});
    }
  }
  function renderJobs() {
    const scoped = filteredJobs(), visible = visibleJobs(scoped, view);
    $('job-count').textContent = formatNumber(visibleJobs(scoped).length); $('history-count').textContent = formatNumber(visibleJobs(scoped,'history').length); $('library-count').textContent = formatNumber(visibleJobs(jobs,'library').length); $('queue-total').textContent = plural('items',visible.length);
    $('queue-title').textContent = view === 'history' ? t('history_title') : t('transfers');
    $('running-count').textContent = formatNumber(jobs.filter(j => j.state === 'running').length);
    $('global-speed').textContent = `${formatBytes(jobs.reduce((s,j) => s + (j.state === 'running' ? Number(j.speed) || 0 : 0), 0))}/s`;
    $('global-bytes').textContent = formatBytes(jobs.reduce((s,j) => s + (Number(j.downloaded_bytes) || 0), 0));
    $('empty').hidden = visible.length > 0;
    updateJobCards(visible);
    renderLibrary(); updateDetail();
  }
  function selectJob(id, manual = false) {
    const previousFocus = document.activeElement, keepFocus = !manual && selected === id && $('detail').contains(previousFocus);
    const previousId = previousFocus?.id, previousAction = previousFocus?.dataset.action, previousKey = previousFocus?.dataset.focusKey;
    if (manual) { selectionGeneration++; requestedSelection = null; }
    selected = id; offset = 0; fileGeneration++;
    treeGeneration++; treeRequest++; clearTimeout(treeTimer);
    if (!treeStates.has(id)) treeStates.set(id,{folder:'',offset:0,search:'',extension:'',sort:'name',items:[],total:0,summary:null,loading:true,open:true});
    $('detail').innerHTML = `<div class="detail-header"><div class="detail-heading"><div class="detail-top"><span id="detail-state" class="badge"></span><span id="detail-provider" class="muted"></span></div><h2 id="detail-title" tabindex="-1"></h2><div class="detail-path">${icon('folder')}<span id="detail-path"></span></div></div><div id="detail-actions" class="detail-actions"></div></div><div id="project-meta" class="project-meta"></div><div id="preview" class="preview" hidden></div><div id="job-warning" class="notice warning" role="note" hidden></div><div id="job-error" class="notice error" role="alert" hidden></div><div class="metrics"><div class="metric"><small>${esc(t('speed'))}</small><strong id="detail-speed"></strong><div class="metric-secondary">${esc(t('current_transfer'))}</div></div><div class="metric"><small>${esc(t('received'))}</small><strong id="detail-volume"></strong><div id="detail-total" class="metric-secondary"></div></div><div class="metric"><small>${esc(t('saved_files'))}</small><strong id="detail-file-count"></strong><div id="detail-files-total" class="metric-secondary"></div></div><div class="metric"><small>${esc(t('remaining'))}</small><strong id="detail-eta"></strong><div id="detail-estimate" class="metric-secondary"></div></div></div><div class="progress-section"><div class="progress-caption"><span id="detail-files"></span><span id="detail-percent"></span></div><div id="detail-progress"></div></div><div class="activity-band"><div class="chart-wrap"><div class="chart-heading"><h3>${esc(t('activity'))}</h3><span>${esc(t('last_60'))}</span></div><canvas id="speed-chart" class="speed-chart" tabindex="0" role="img" aria-label="${esc(t('chart_label'))}"></canvas><div id="chart-tooltip" class="chart-tooltip" role="status" hidden></div><div class="chart-caption"><span>${esc(t('ago_60'))}</span><span id="chart-summary">${esc(t('no_samples'))}</span><span>${esc(t('now'))}</span></div></div><div><h3 class="active-heading">${esc(t('transferring'))}</h3><div id="active-files"></div></div></div><section class="audit" aria-labelledby="audit-title"><div class="audit-header"><h3 id="audit-title">${esc(t('files'))}</h3><div class="audit-controls"><input id="file-search" type="search" placeholder="${esc(t('search_path'))}" aria-label="${esc(t('search_files'))}"><select id="file-state" aria-label="${esc(t('filter_state'))}"><option value="">${esc(t('all_states'))}</option><option value="pending">${esc(t('pending_plural'))}</option><option value="downloading">${esc(t('in_progress'))}</option><option value="verifying">${esc(t('verifying'))}</option><option value="completed">${esc(t('completed_plural'))}</option><option value="failed">${esc(t('with_error'))}</option><option value="skipped">${esc(t('unsupported_plural'))}</option></select></div></div><div id="file-error" class="inline-error" role="alert" hidden></div><div class="table-scroll"><table><thead><tr><th scope="col">${esc(t('name_path'))}</th><th scope="col">${esc(t('size_received'))}</th><th scope="col">${esc(t('state_verify'))}</th></tr></thead><tbody id="file-rows"></tbody></table></div><div class="pagination"><span id="page-label">${esc(t('loading'))}</span><div><button id="previous-page" class="secondary" aria-label="${esc(t('previous'))}">${icon('left')}</button> <button id="next-page" class="secondary" aria-label="${esc(t('next'))}">${icon('right')}</button></div></div></section>`;
    $('project-meta').insertAdjacentHTML('afterend',`<label class="priority-control" for="job-priority">${esc(t('priority'))}<select id="job-priority"></select></label>`);
    installTree();
    $('job-priority').addEventListener('change', async event => {
      const id = selected, priority = Number(event.target.value);
      if (!id || inFlight.has(id)) return;
      inFlight.add(id); updateDetail();
      try { const result = await api(`/jobs/${encodeURIComponent(id)}/priority`,{method:'POST',body:JSON.stringify({priority})}); const job = jobs.find(item => item.id === id); if (job) job.priority = result.priority ?? priority; announce(() => t('priority_updated')); await poll(); }
      catch (error) { connectionError(error); }
      finally { inFlight.delete(id); updateDetail(); }
    });
    $('file-search').addEventListener('input', () => { clearTimeout(searchTimer); offset = 0; fileGeneration++; searchTimer = setTimeout(loadFiles, 250); });
    $('file-state').addEventListener('change', () => { offset = 0; fileGeneration++; loadFiles(); });
    $('previous-page').onclick = () => { offset = Math.max(0, offset - PAGE_SIZE); fileGeneration++; loadFiles(); };
    $('next-page').onclick = () => { offset += PAGE_SIZE; fileGeneration++; loadFiles(); };
    $('speed-chart').addEventListener('pointermove', chartPointer);
    $('speed-chart').addEventListener('pointerleave', () => { $('chart-tooltip').hidden = true; });
    let chartIndex = 0;
    $('speed-chart').addEventListener('keydown', event => { if (['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) { event.preventDefault(); chartIndex = event.key === 'Home' ? 0 : event.key === 'End' ? chartPoints.length - 1 : Math.min(chartPoints.length - 1, Math.max(0, chartIndex + (event.key === 'ArrowRight' ? 1 : -1))); showSample(chartIndex); } });
    $('speed-chart').addEventListener('blur', () => { $('chart-tooltip').hidden = true; });
    renderJobs(); loadFiles(); loadTree();
    if (keepFocus) {
      const target = previousId && $(previousId) || (previousAction && $('detail-actions').querySelector(`[data-action="${previousAction}"]`)) || (previousKey && [...$('detail').querySelectorAll('[data-focus-key]')].find(node => node.dataset.focusKey === previousKey));
      (target && !target.disabled ? target : $('detail-title')).focus({preventScroll:true});
    }
  }
  function installTree() {
    const state = treeState();
    $('preview').insertAdjacentHTML('afterend',`<details id="selection-preview" class="selection-preview" ${state.open ? 'open' : ''}><summary>${esc(t('explore'))}</summary><div class="tree-content"><p id="selection-summary" class="selection-summary" role="status"></p><p id="selection-lock" class="field-help"></p><nav id="tree-breadcrumbs" class="tree-breadcrumbs" aria-label="${esc(t('project_folder'))}"></nav><div class="tree-filters"><label>${esc(t('search_folder'))}<input id="tree-search" type="search" placeholder="${esc(t('name_or_path'))}"></label><label>${esc(t('extension'))}<input id="tree-extension" placeholder=".pdf" aria-label="${esc(t('filter_extension'))}"></label><label>${esc(t('sort'))}<select id="tree-sort"><option value="name">${esc(t('name'))}</option><option value="size">${esc(t('size'))}</option></select></label></div><div class="tree-bulk"><button id="tree-up" class="secondary">${esc(t('up_folder'))}</button><button id="tree-include" class="secondary">${esc(t('select_folder'))}</button><button id="tree-exclude" class="secondary">${esc(t('exclude_folder'))}</button></div><p id="tree-scope" class="field-help"></p><div id="tree-error" class="inline-error" role="alert" hidden></div><div class="table-scroll"><table class="tree-table"><thead><tr><th scope="col">${esc(t('choose'))}</th><th scope="col">${esc(t('name'))}</th><th scope="col">${esc(t('size'))}</th><th scope="col">${esc(t('state'))}</th></tr></thead><tbody id="tree-rows"></tbody></table></div><div class="pagination"><span id="tree-page" role="status" tabindex="-1">${esc(t('loading'))}</span><div><button id="tree-previous" class="secondary" aria-label="${esc(t('previous_tree'))}">${icon('left')}</button> <button id="tree-next" class="secondary" aria-label="${esc(t('next_tree'))}">${icon('right')}</button></div></div></div></details>`);
    $('tree-search').value = state.search; $('tree-extension').value = state.extension; $('tree-sort').value = state.sort;
    $('selection-preview').addEventListener('toggle', () => { if (treeState() === state) { state.open = $('selection-preview').open; if (state.open) loadTree(); } });
    const filterChanged = () => {
      clearTimeout(treeTimer); state.offset = 0; state.search = $('tree-search').value; state.extension = $('tree-extension').value.trim(); state.sort = $('tree-sort').value;
      treeGeneration++; state.loading = true; renderTree(); treeTimer = setTimeout(loadTree,250);
    };
    $('tree-search').addEventListener('input',filterChanged); $('tree-extension').addEventListener('input',filterChanged); $('tree-sort').addEventListener('change',filterChanged);
    $('tree-up').onclick = () => navigateTree(folderBreadcrumbs(state.folder).at(-2)?.path || '');
    $('tree-breadcrumbs').onclick = event => { const button = event.target.closest('[data-tree-folder]'); if (button) navigateTree(button.dataset.treeFolder); };
    $('tree-rows').onclick = event => { const button = event.target.closest('[data-tree-folder]'); if (button) navigateTree(button.dataset.treeFolder); };
    $('tree-rows').onchange = event => {
      const checkbox = event.target.closest('[data-tree-index]'); if (!checkbox) return;
      const item = state.items[Number(checkbox.dataset.treeIndex)]; if (!item || checkbox.disabled) return;
      changeSelection(item.kind === 'folder' ? folderSelectionPayload(checkbox.checked,item.path) : {selected:checkbox.checked,file_ids:[item.id]});
    };
    $('tree-include').onclick = () => changeSelection(folderSelectionPayload(true,state.folder,state.search,state.extension));
    $('tree-exclude').onclick = () => changeSelection(folderSelectionPayload(false,state.folder,state.search,state.extension));
    $('tree-previous').onclick = () => treePage(Math.max(0,state.offset - PAGE_SIZE));
    $('tree-next').onclick = () => treePage(state.offset + PAGE_SIZE);
    renderTree();
  }
  function treePage(offset) {
    const ownedFocus = ['tree-next','tree-previous'].includes(document.activeElement.id);
    const state = treeState(); state.offset = offset; treeGeneration++; state.loading = true; renderTree();
    if (ownedFocus) $('tree-page').focus({preventScroll:true});
    loadTree();
  }
  function navigateTree(folder) {
    const ownedFocus = $('selection-preview')?.contains(document.activeElement);
    const state = treeState(); clearTimeout(treeTimer); state.folder = folder; state.offset = 0; state.items = []; treeGeneration++; state.loading = true; renderTree();
    if (ownedFocus) $('tree-breadcrumbs').querySelector('[aria-current]')?.focus({preventScroll:true});
    loadTree();
  }
  function updateSelectionControls() {
    const state = treeState(); if (!state || !$('selection-summary')) return;
    const busy = selectionBusy.has(selected), editable = selectionEditable(currentJob(),state.summary) && !inFlight.has(selected) && !busy && !state.loading;
    setText($('selection-summary'),state.summary ? selectionSummary(state.summary) : t('loading_selection'));
    $('selection-lock').textContent = busy ? t('saving_selection') : state.loading ? t('consulting_folder') : editable ? t('selection_saved_help') : t('selection_locked');
    for (const checkbox of $('tree-rows').querySelectorAll('[data-tree-index]')) checkbox.disabled = !editable || state.items[Number(checkbox.dataset.treeIndex)]?.selectable === false;
    $('tree-include').disabled = !editable; $('tree-exclude').disabled = !editable;
    $('tree-up').disabled = !state.folder;
    $('tree-previous').disabled = state.loading || !state.offset; $('tree-next').disabled = state.loading || state.offset + PAGE_SIZE >= state.total;
    const filtered = Boolean(state.search || state.extension);
    $('tree-include').textContent = filtered ? t('select_matches') : t('select_folder');
    $('tree-exclude').textContent = filtered ? t('exclude_matches') : t('exclude_folder');
    $('tree-scope').textContent = filtered ? t('scope_filtered') : t('scope_all');
  }
  function renderTree() {
    const state = treeState(); if (!state || !$('tree-rows')) return;
    const treeFocus = focusedKey($('tree-rows')), crumbFocus = focusedKey($('tree-breadcrumbs'));
    replaceRegion($('tree-breadcrumbs'),folderBreadcrumbs(state.folder).map(crumb => `<button class="tree-crumb" data-focus-key="${esc(`crumb:${crumb.path}`)}" data-tree-folder="${esc(crumb.path)}" ${crumb.path === state.folder ? 'aria-current="location"' : ''}>${esc(crumb.name)}</button>`).join('<span aria-hidden="true">/</span>'));
    replaceRegion($('tree-rows'),state.items.map((item,index) => treeRowMarkup(item,index,false)).join('') || `<tr><td colspan="4">${state.loading ? t('loading_folder') : t('no_tree_matches')}</td></tr>`);
    for (const checkbox of $('tree-rows').querySelectorAll('[data-tree-index]')) checkbox.indeterminate = state.items[Number(checkbox.dataset.treeIndex)].selected === null;
    setText($('tree-page'),state.loading ? t('loading') : state.total ? t('tree_range',{start:formatNumber(state.offset+1),end:formatNumber(Math.min(state.offset+state.items.length,state.total)),items:plural('items',state.total),limit:formatNumber(PAGE_SIZE)}) : t('zero_items'));
    updateSelectionControls();
    restoreKey($('tree-rows'),treeFocus); restoreKey($('tree-breadcrumbs'),crumbFocus);
  }
  async function loadTree() {
    const state = treeState(); if (!selected || !state || !$('tree-rows') || selectionBusy.has(selected)) return;
    if (treeLoading?.id === selected && treeLoading.generation === treeGeneration && treeLoading.request === treeRequest) return;
    const id = selected, generation = treeGeneration, request = ++treeRequest, folder = state.folder;
    treeLoading = {id,generation,request};
    lastTree = Date.now();
    const query = new URLSearchParams({folder,offset:String(state.offset),limit:String(PAGE_SIZE),search:state.search,extension:state.extension,sort:state.sort});
    try {
      const result = await api(`/jobs/${encodeURIComponent(id)}/tree?${query}`);
      if (id !== selected || generation !== treeGeneration || request !== treeRequest || folder !== treeState()?.folder) return;
      if (!Array.isArray(result.items) || !result.summary) throw localizedError(() => t('invalid_tree'));
      state.items = result.items.slice(0,PAGE_SIZE); state.total = Number(result.total) || 0; state.summary = result.summary; state.loading = false;
      if (state.offset >= state.total && state.offset > 0) { treePage(Math.max(0,Math.floor((state.total - 1) / PAGE_SIZE) * PAGE_SIZE)); return; }
      $('tree-error').hidden = true; renderTree();
    } catch (error) {
      if (id === selected && generation === treeGeneration && request === treeRequest) { state.loading = false; state.summary = null; localizedText('tree-error',() => error.message); $('tree-error').hidden = false; renderTree(); }
    } finally { if (treeLoading?.request === request) treeLoading = null; }
  }
  async function changeSelection(payload) {
    const id = selected, state = treeState(), generation = treeGeneration;
    if (!id || selectionBusy.has(id) || !selectionEditable(currentJob(),state?.summary) || state.loading || inFlight.has(id)) return;
    const initiatingFocus = document.activeElement, selectionFocus = focusedKey($('tree-rows'));
    selectionBusy.add(id); treeRequest++; updateDetail();
    try {
      await api(`/jobs/${encodeURIComponent(id)}/selection`,{method:'POST',body:JSON.stringify(payload)});
      announce(() => t('selection_saved'));
      lastFiles = 0; lastTree = 0; await poll();
    } catch (error) {
      if (id === selected && generation === treeGeneration) { localizedText('tree-error',() => error.message); $('tree-error').hidden = false; }
    } finally {
      selectionBusy.delete(id);
      if (id === selected) {
        state.loading = true; updateDetail(); await loadTree();
        if (generation === treeGeneration && (document.activeElement === document.body || document.activeElement === initiatingFocus)) restoreKey($('tree-rows'),selectionFocus);
      }
    }
  }
  function actionsFor(job) {
    let actions = ['index'];
    if (job.state === 'running') actions.push('pause','cancel');
    else if (job.state === 'checking') actions.push('pause','cancel');
    else actions.push('start', ...(job.state === 'indexing' ? ['pause','cancel'] : []));
    if (!['running','indexing','checking'].includes(job.state)) actions.push('verify','rename','open');
    return actions.map(action => ({action,label:{index:t('refresh_index'),start:t('download_pending'),pause:t('pause'),cancel:t('cancel'),verify:t('verify'),rename:t('rename'),open:t('open_folder')}[action]}));
  }
  function updateDetail() {
    $('detail').hidden = ['discover','settings'].includes(view) || (view === 'library' && !currentJob());
    const job = currentJob(); if (!job || !$('detail-state')) return;
    const retry = retryNotice(job);
    const reviewed = job.last_indexed_at ? new Date(job.last_indexed_at*1000).toLocaleString(intlLocale()) : t('no_review_date');
    const counts = job.source_counts || {};
    $('project-meta').textContent = t('last_index',{date:reviewed,...Object.fromEntries(['new','changed','missing','unverified'].map(key => [key,formatNumber(counts[key]||0)]))});
    $('detail-provider').textContent = providerLabel(job);
    $('detail-title').textContent = job.name || t('project'); $('detail-state').textContent = stateLabel(job); $('detail-state').className = `badge ${job.state}`;
    $('detail-path').textContent = job.destination || t('destination_pending'); $('detail-path').title = job.destination || '';
    $('preview').hidden = job.index_complete && job.state !== 'ready';
    $('preview').textContent = job.index_state === 'failed' ? t('traversal_failed') : job.index_complete ? t('traversal_complete') : t('traversal_status',{state:job.state === 'paused' ? t('traversal_paused') : t('discovering_folders'),indexed:formatNumber(Number(job.folders_indexed)||0),discovered:formatNumber(Number(job.folders_discovered)||0),active:job.index_active ? t('active_traversal') : ''});
    $('job-warning').hidden = !(retry || job.warning); $('job-warning').textContent = [retry, diagnosticMessage(job, 'warning')].filter(Boolean).join(' ');
    $('job-error').hidden = !(job.index_error || job.error); $('job-error').textContent = diagnosticMessage(job, 'index_error') || diagnosticMessage(job);
    $('detail-speed').textContent = job.track_progress?.assembling ? t('joining_tracks') : job.state === 'running' ? `${formatBytes(job.speed || 0)}/s` : '—';
    $('detail-volume').textContent = formatBytes(transferred(job)); $('detail-eta').textContent = eta(job);
    $('detail-total').textContent = t('of_total',{total:totalSize(job),provisional:job.index_complete ? '' : t('provisional')});
    $('detail-file-count').textContent = Number(job.completed_files || 0).toLocaleString(intlLocale());
    $('detail-files-total').textContent = plural(job.index_complete ? 'selected_count' : 'discovered_selected',Number(job.total_files)||0)+(job.excluded_files ? plural('excluded_count',Number(job.excluded_files)) : '');
    $('detail-estimate').textContent = retry ? t('retry_eta') : job.index_complete ? t('speed_estimate') : t('index_eta');
    $('detail-files').textContent = retry ? t('source_wait') : `${job.index_complete ? t('index_complete') : job.state === 'paused' ? t('both_paused') : job.state === 'running' ? t('download_discover') : t('index_parallel')}`; const p = jobProgress(job);
    $('detail-percent').textContent = p == null ? t('undetermined') : `${(p * 100).toLocaleString(intlLocale(), {maximumFractionDigits:1})} %${transferTotal(job) == null ? t('file_percent') : ""}`;
    $('detail-progress').innerHTML = progressMarkup(p, t('total_progress'));
    const actions = actionsFor(job); const signature = getLocale()+':'+actions.map(a => a.action).join(',');
    if ($('detail-actions').dataset.signature !== signature) { const previousAction = $('detail-actions').contains(document.activeElement) ? document.activeElement.dataset.action : null; $('detail-actions').dataset.signature = signature; $('detail-actions').innerHTML = actions.map(a => `<button data-action="${a.action}" class="${['start','resume'].includes(a.action) ? 'primary' : 'secondary'}">${icon(a.action)}${a.label}</button>`).join(''); if (previousAction) ($('detail-actions').querySelector(`[data-action="${previousAction}"]`) || $('detail-title')).focus({preventScroll:true}); }
    for (const button of $('detail-actions').querySelectorAll('button')) button.disabled = inFlight.has(job.id) || selectionBusy.has(job.id) || (button.dataset.action === 'index' && (job.index_active || job.state === 'checking')) || (button.dataset.action === 'start' && job.state === 'checking') || (button.dataset.action === 'verify' && !job.index_complete);
    const priority = $('job-priority'); priority.disabled = inFlight.has(job.id);
    if (priority.dataset.value !== getLocale()+':'+String(job.priority ?? 0)) { priority.innerHTML = priorityOptions(job.priority); priority.dataset.value = getLocale()+':'+String(job.priority ?? 0); }
    priority.value = String(job.priority ?? 0);
    $('active-files').innerHTML = (job.active || []).map(file => `<div class="active-file"><div class="file-heading"><span title="${esc(file.path)}">${esc(file.path)}</span><span>${formatBytes(file.bytes ?? 0)} / ${formatBytes(file.size)} · ${formatBytes(file.speed || 0)}/s</span></div>${progressMarkup(fraction(file.bytes,file.size),file.path)}</div>`).join('') || `<p class="active-files-empty">${esc(t('no_active'))}</p>`;
    updateSelectionControls(); drawChart(job);
  }
  async function loadFiles() {
    if (!selected || !$('file-search')) return;
    if (fileBusy) { pendingFiles = true; return; }
    fileBusy = true; pendingFiles = false;
    const id = selected, generation = fileGeneration, pageOffset = offset;
    const query = new URLSearchParams({offset:String(offset),limit:String(PAGE_SIZE),search:$('file-search').value,state:$('file-state').value});
    try {
      const result = await api(`/jobs/${encodeURIComponent(id)}/files?${query}`);
      if (id !== selected || generation !== fileGeneration) return;
      fileTotal = Number(result.total) || 0;
      if (offset >= fileTotal && offset > 0) { offset = Math.max(0, Math.floor((fileTotal - 1) / PAGE_SIZE) * PAGE_SIZE); pendingFiles = true; return; }
      const items = result.items.slice(0, PAGE_SIZE);
      $('file-rows').innerHTML = items.map(file => `<tr><td title="${esc(file.path)}"><div class="file-name">${icon('file')}<span>${esc(file.path)}</span></div>${file.error ? `<small class="inline-error">${esc(diagnosticMessage(file))}</small>` : ''}</td><td>${formatBytes(file.size)}<small>${esc(t('received_bytes',{size:formatBytes(file.bytes??0)}))}</small></td><td>${esc(labels[file.state] || file.state)}${file.source_status ? `<small>${esc(({new:t('source_new'),changed:t('source_changed'),missing:t('source_missing'),renamed:t('source_renamed'),unchanged:t('source_unchanged'),unverified:t('source_unverified'),superseded:t('source_superseded'),unsupported:t('source_unsupported')})[file.source_status] || file.source_status)}</small>` : ''}${file.check_error ? `<small class="inline-error">${esc(diagnosticMessage(file, 'check_error'))}</small>` : ''}${file.verification ? `<small>${esc(typeof file.verification === 'object' ? JSON.stringify(file.verification) : verificationLabels[file.verification] || file.verification)}</small>` : ''}</td></tr>`).join('') || `<tr><td colspan="3">${esc(t('no_file_matches'))}</td></tr>`;
      $('file-error').hidden = true; $('page-label').textContent = fileTotal ? t('page_range',{start:formatNumber(pageOffset+1),end:formatNumber(Math.min(pageOffset+items.length,fileTotal)),total:formatNumber(fileTotal)}) : t('zero_files');
      for (const [index,row] of [...$('file-rows').rows].entries()) {
        if (items[index]?.selected === false) row.cells[2].insertAdjacentHTML('afterbegin',`<small class="selection-excluded">${esc(t('excluded'))}</small>`);
      }
      $('previous-page').disabled = offset === 0; $('next-page').disabled = offset + PAGE_SIZE >= fileTotal;
      lastFiles = Date.now();
    } catch (error) { if (id === selected && generation === fileGeneration) { localizedText('file-error',() => error.message); $('file-error').hidden = false; } }
    finally { fileBusy = false; if (pendingFiles) queueMicrotask(loadFiles); }
  }
  async function poll() {
    if (pollBusy || stopped || document.hidden) return;
    pollBusy = true;
    const generation = stateGeneration;
    try {
      const result = await api('/jobs'); if (!Array.isArray(result)) throw localizedError(() => t('invalid_jobs'));
      if (generation !== stateGeneration) return;
      const outcome = jobOutcomeNotice(jobs, result);
      jobs = result;
      if (outcome) $('transfer-announcement').replaceChildren(outcome);
      if (!initialJobsLoaded) { initialJobsLoaded = true; if (!jobs.length && selectionGeneration === 0) { view = 'discover'; syncView(); } }
      $('connection').hidden = true; localizedText('connection-label',() => t('connected'));
      if (requestedSelection && filteredJobs().some(j => j.id === requestedSelection)) { view = ['completed','cancelled','failed'].includes(jobs.find(j => j.id === requestedSelection)?.state) ? 'history' : 'queue'; syncView(); selectJob(requestedSelection); requestedSelection = null; } else reconcileSelection();
      if (selected && Date.now() - lastFiles > 2000) loadFiles();
      if (selected && treeState()?.open && Date.now() - lastTree > 2000) loadTree();
      if (!youtubeOnly && Date.now() - lastGroups > 3000 && !groupBusy) await loadGroups();
    } catch (error) { connectionError(error); }
    finally { pollBusy = false; }
  }
  async function action(actionName) {
    const initiatingFocus = document.activeElement, ownedFocus = $('detail-actions')?.contains(initiatingFocus);
    const id = selected, intent = selectionGeneration; if (!id || inFlight.has(id) || selectionBusy.has(id)) return;
    const version = actionName === 'redownload' ? currentJob()?.redownload_version : null;
    if (actionName === 'redownload' && !version) return;
    if (['cancel','verify','redownload'].includes(actionName)) {
      const dialog = $(`${actionName}-dialog`);
      dialog.returnValue = '';
      dialog.showModal();
      const confirmed = await new Promise(resolve => dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), {once:true}));
      if (!confirmed) return;
    }
    const name = actionName === 'rename' ? window.prompt(t('project_name'), currentJob()?.name || '') : null;
    if (actionName === 'rename' && !name?.trim()) return;
    inFlight.add(id); updateDetail();
    const body = version ? {version} : name ? {name} : null;
    try {
      await api(`/jobs/${encodeURIComponent(id)}/${actionName}`, {method:'POST', ...(body ? {body:JSON.stringify(body)} : {})});
      if (intent === selectionGeneration && ['retry','resume','start','index','verify','redownload'].includes(actionName)) {
        view = 'queue'; syncView(); requestedSelection = id;
        if (actionName === 'redownload') $('queue-view').focus();
      }
      announce(actionName === 'cancel' ? t('cancelled_notice') : t('operation_done'));
      await poll();
    }
    catch (error) { connectionError(error); }
    finally {
      inFlight.delete(id); updateDetail();
      if (ownedFocus && id === selected && intent === selectionGeneration && (document.activeElement === document.body || document.activeElement === initiatingFocus)) {
        const successor = $('detail-actions')?.querySelector(`[data-action="${actionName}"]:not(:disabled)`) || $('detail-actions')?.querySelector('button:not(:disabled)') || $('detail-title');
        successor?.focus({preventScroll:true});
      }
    }
  }
  function drawChart(job) {
    const canvas = $('speed-chart'); if (!canvas) return;
    const ctx = canvas.getContext('2d'); if (!ctx) return;
    const width = canvas.clientWidth || 400, height = 115, scale = window.devicePixelRatio || 1;
    canvas.width = width * scale; canvas.height = height * scale; ctx.scale(scale,scale);
    const now = Date.now() / 1000; chartPoints = historyWindow(job.history,now);
    const max = Math.max(1,...chartPoints.map(p => p.speed)); const left = 48, right = width - 10, top = 20, bottom = height - 13;
    ctx.font = '9px system-ui'; ctx.fillStyle = '#a8b2bf'; ctx.strokeStyle = '#303b47'; ctx.lineWidth = 1;
    for (let n = 0; n <= 2; n++) { const y = top + (bottom-top) * n / 2; ctx.beginPath(); ctx.moveTo(left,y); ctx.lineTo(right,y); ctx.stroke(); ctx.fillText(`${formatBytes(max*(1-n/2))}/s`, 5, y-4); }
    if (chartPoints.length) {
      const points = chartPoints.map(p => ({x:left + (p.t - (now-60)) / 60 * (right-left),y:bottom-p.speed/max*(bottom-top)}));
      const fill = '#67e8dc12';
      ctx.beginPath(); ctx.moveTo(points[0].x,bottom); points.forEach(p => ctx.lineTo(p.x,p.y)); ctx.lineTo(points.at(-1).x,bottom); ctx.closePath(); ctx.fillStyle = fill; ctx.fill();
      ctx.beginPath(); points.forEach((p,i) => i ? ctx.lineTo(p.x,p.y) : ctx.moveTo(p.x,p.y)); ctx.strokeStyle = '#67e8dc'; ctx.lineWidth = 1.8; ctx.stroke();
    }
    $('chart-summary').textContent = chartPoints.length ? t('peak',{speed:formatBytes(max)}) : t('no_real_samples');
    canvas.setAttribute('aria-label',t('chart_accessible',{samples:plural('sample_count',chartPoints.length),summary:$('chart-summary').textContent}));
  }
  function showSample(index) { const point = chartPoints[index]; if (!point) return; $('chart-tooltip').hidden = false; $('chart-tooltip').textContent = `${new Date(point.t*1000).toLocaleTimeString(intlLocale())} · ${formatBytes(point.speed)}/s`; }
  function chartPointer(event) { if (!chartPoints.length) return; const rect = event.currentTarget.getBoundingClientRect(); const t = Date.now()/1000 - 60 + Math.max(0,Math.min(1,(event.clientX-rect.left-48)/(rect.width-58)))*60; showSample(chartPoints.reduce((best,p,i) => Math.abs(p.t-t) < Math.abs(chartPoints[best].t-t) ? i : best,0)); }
  function syncView() {
    for (const name of ['discover','queue','library','history','settings']) {
      const button = $(`${name}-view`); button.classList.toggle('selected',view === name); button.setAttribute('aria-pressed',String(view === name));
    }
    for (const name of ['discover','library','settings']) $(`${name}-panel`).hidden = view !== name;
    $('detail').hidden = ['discover','settings'].includes(view);
    $('transfer-sidebar').hidden = !['queue','history'].includes(view);
    $('workspace-title').textContent = t('nav_'+view);
    if (view === 'library') renderLibrary();
  }
  for (const name of ['discover','queue','library','history','settings']) $(`${name}-view`).onclick = () => {
    viewSelections.set(view,selected); selectionGeneration++; requestedSelection = null; view = name;
    selected = viewSelections.get(name) || null; fileGeneration++; syncView();
    if (name === 'discover') mediaUI.load();
    if (selected && visibleJobs(filteredJobs(),view).some(job => job.id === selected)) selectJob(selected); else reconcileSelection();
  };
  function renderLibrary() {
    if (view !== 'library') return;
    const visible = libraryJobs(jobs,{search:$('library-search').value,provider:$('library-provider').value,sort:$('library-sort').value});
    $('library-summary').textContent = plural('library_summary',visible.length);
    const markup = visible.map(job => `<article class="library-card${selected === job.id ? ' selected' : ''}"><div class="library-card-icon">${icon('folder')}</div><div class="library-card-heading"><h3>${esc(job.name || t('project'))}</h3><p>${esc(providerLabel(job))} · ${formatBytes(job.total_bytes)} · ${esc(plural('file_count',Number(job.completed_files)||0))}</p><p class="library-destination" title="${esc(job.destination)}">${esc(job.destination || t('destination_unavailable'))}</p></div><div class="library-card-actions"><button class="secondary" data-focus-key="${esc(`library:${job.id}:details`)}" data-library-action="details" data-library-job="${esc(job.id)}">${esc(t('details'))}</button><button class="secondary" data-focus-key="${esc(`library:${job.id}:copy`)}" data-library-action="copy" data-library-job="${esc(job.id)}" ${job.destination ? '' : 'disabled'}>${esc(t('copy_destination'))}</button><button class="secondary" data-focus-key="${esc(`library:${job.id}:open`)}" data-library-action="open" data-library-job="${esc(job.id)}">${esc(t('open_folder'))}</button><button class="secondary" data-focus-key="${esc(`library:${job.id}:verify`)}" data-library-action="verify" data-library-job="${esc(job.id)}" ${job.index_complete ? '' : 'disabled'}>${esc(t('verify'))}</button>${job.redownload_version ? `<button class="secondary" data-focus-key="${esc(`library:${job.id}:redownload`)}" data-library-action="redownload" data-library-job="${esc(job.id)}">${esc(t('redownload'))}</button>` : ''}</div></article>`).join('') || `<div class="library-empty"><h3>${esc(t('library_empty'))}</h3><p>${esc(t('library_empty_help'))}</p></div>`;
    if (renderedLibrary !== markup) { const key = focusedKey($('library-items')); renderedLibrary = markup; $('library-items').innerHTML = markup; restoreKey($('library-items'),key); }
  }
  for (const id of ['library-search','library-provider','library-sort']) $(id).addEventListener(id === 'library-search' ? 'input' : 'change', renderLibrary);
  $('library-items').addEventListener('click', async event => {
    const button = event.target.closest('[data-library-action]'); if (!button || button.disabled) return;
    const job = jobs.find(item => item.id === button.dataset.libraryJob); if (!job) return;
    if (button.dataset.libraryAction === 'copy') {
      try { await navigator.clipboard.writeText(job.destination); announce(() => t('destination_copied')); }
      catch { connectionError(t('copy_failed')); }
      return;
    }
    selectJob(job.id,true);
    if (button.dataset.libraryAction === 'details') { $('detail-title').focus({preventScroll:true}); $('detail').scrollIntoView({block:'start'}); }
    else await action(button.dataset.libraryAction);
  });
  function refreshLocale() {
    localizeDocument(document); syncView(); mediaUI.refreshLocale();
    for (const [id,render] of localizedMessages) if ($(id)) setText($(id),render());
    const jobId = selected, savedOffset = offset;
    const fileSearch = $('file-search')?.value || '', fileState = $('file-state')?.value || '';
    if (jobId) {
      selectJob(jobId); offset = savedOffset;
      $('file-search').value = fileSearch; $('file-state').value = fileState;
      fileGeneration++; loadFiles(); renderTree();
    } else $('detail').innerHTML = placeholder(youtubeOnly);
    renderJobs(); renderGroupControls();
    if (batchPreview) renderBatch(); else updateCreateButton();
    if (!$('source-matches').hidden) renderSourceMatches();
    if (!youtubeOnly) loadGroups();
  }
  function showPreferences(value) {
    preferences = preferenceDefaults(value);
    const changedLocale = getLocale() !== preferences.locale;
    setLocale(preferences.locale); localizeDocument(document);
    $('settings-language').value = preferences.locale;
    if (changedLocale) refreshLocale();
    $('settings-destination').value = preferences.default_destination;
    $('settings-concurrency').value = preferences.default_concurrency;
    $('settings-concurrency-value').value = preferences.default_concurrency;
    $('settings-motion').checked = preferences.reduced_motion;
    document.documentElement.classList.toggle('reduced-motion',preferences.reduced_motion);
  }
  async function loadPreferences() {
    try { showPreferences(await api('/preferences')); $('settings-fields').disabled = false; localizedText('settings-status',() => t('prefs_local')); }
    catch (error) { localizedText('settings-status',() => ''); localizedText('settings-error',() => error.message); $('settings-error').hidden = false; }
  }
  $('settings-concurrency').oninput = () => { $('settings-concurrency-value').value = $('settings-concurrency').value; };
  $('export-support').onclick = async () => {
    const button = $('export-support');
    button.disabled = true;
    $('support-error').hidden = true;
    try {
      const ticket = await api('/support/export-ticket',{method:'POST',body:'{}'});
      startReportDownload(ticket.path);
      announce(() => t('support_export_ready'));
    } catch (error) {
      localizedText('support-error',() => error.message);
      $('support-error').hidden = false;
    } finally { button.disabled = false; }
  };
  $('settings-form').onsubmit = async event => {
    event.preventDefault(); $('settings-save').disabled = true; $('settings-error').hidden = true; localizedText('settings-status',() => t('saving'));
    try {
      showPreferences(await api('/preferences',{method:'POST',body:JSON.stringify({default_destination:$('settings-destination').value.trim(),default_concurrency:Number($('settings-concurrency').value),reduced_motion:$('settings-motion').checked,locale:$('settings-language').value})}));
      localizedText('settings-status',() => t('prefs_saved_new')); announce(() => t('prefs_saved'));
    } catch (error) { localizedText('settings-status',() => ''); localizedText('settings-error',() => error.message); $('settings-error').hidden = false; }
    finally { $('settings-save').disabled = false; }
  };
  $('group-select').addEventListener('change', async event => {
    selectionGeneration++; requestedSelection = null; groupGeneration++; groupId = event.target.value;
    groupError(groupActionNotices.get(groupId) || ''); renderGroupControls(); reconcileSelection(); await loadGroup();
  });
  $('group-toolbar').addEventListener('click', async event => {
    const button = event.target.closest('[data-group-action]');
    if (!button || button.disabled || !groupId || groupBusy) return;
    const id = groupId, generation = groupGeneration, actionName = button.dataset.groupAction;
    groupBusy = true; groupError(''); renderGroupControls();
    try {
      if (actionName === 'cancel') {
        const dialog = $('group-cancel-dialog'); dialog.returnValue = ''; dialog.showModal();
        const confirmed = await new Promise(resolve => dialog.addEventListener('close',() => resolve(dialog.returnValue === 'confirm'),{once:true}));
        if (!confirmed) return;
      }
      if (actionName === 'export') {
        const ticket = await api(`/batches/${encodeURIComponent(id)}/export-ticket`,{method:'POST',body:'{}'});
        startReportDownload(ticket.path);
        announce(() => t('report_download_requested'));
      } else if (actionName === 'report') {
        const blob = await api(`/batches/${encodeURIComponent(id)}/report`,{},20000,'blob');
        saveBlob(blob,`grupo-${id}.json`);
        announce(() => t('report_saved'));
      } else {
        const result = await api(`/batches/${encodeURIComponent(id)}/${actionName}`,{method:'POST'},120000);
        const notice = groupActionNotice(result,actionName);
        groupActionNotices.set(id,notice.warning ? () => groupActionNotice(result,actionName).message : '');
        groupError(notice.warning ? () => groupActionNotice(result,actionName).message : ''); announce(() => groupActionNotice(result,actionName).message);
        await loadGroup(id,generation); await poll();
      }
    } catch (error) { groupError(error); }
    finally { groupBusy = false; renderGroupControls(); }
  });
  $('jobs').addEventListener('click', event => { const button = event.target.closest('[data-job]'); if (button) selectJob(button.dataset.job, true); });
  $('detail').addEventListener('click', event => { const button = event.target.closest('[data-action]'); if (button) action(button.dataset.action); });
  let sourceTimer, batchGeneration = 0, batchPreview = null, batchSelected = new Set(), createBusy = false, reviewedKind = '', reviewedGallery;
  let createGeneration = 0, diskGeneration = 0, createErrorField, createReturnFocus;
  const currentCreate = generation => generation === createGeneration && $('create-dialog').open;
  function clearCreateError(field) {
    if (field && createErrorField && field !== createErrorField) return;
    if (createErrorField) setFieldError($(createErrorField),'create-error',false);
    createErrorField = undefined;
    $('create-error').hidden = true;
  }
  function showCreateError(message, field) {
    clearCreateError();
    localizedText('create-error',message);
    if (field) setFieldError($(field),'create-error',true);
    createErrorField = field;
    $('create-error').hidden = false;
  }
  function updateCreateButton() {
    const multiple = sourceLines($('source').value).length > 1;
    $('create-submit').textContent = multiple && !batchPreview ? t('review_links') :
      reviewedKind === 'file' ? t('download_now') : multiple ? t('save_projects') :
      reviewedKind === 'folder' ? t('review_choose_files') : t('save_source');
    $('create-submit').classList.toggle('download-action', reviewedKind === 'file' && !multiple);
    $('create-submit').formNoValidate = multiple && !batchPreview;
    $('create-submit').disabled = createBusy || (multiple && batchPreview && !selectedBatchSources(batchPreview, batchSelected).length);
    $('batch-review').disabled = createBusy;
  }
  let sourceMatches = [];
  function renderSourceMatches() {
    $('source-matches').innerHTML = `<p>${esc(t('already_saved'))}</p>`+sourceMatches.map(j => `<button type="button" class="secondary" data-load-project="${esc(j.id)}">${esc(t('open_named',{name:j.name}))}</button>`).join('');
    $('source-matches').hidden = !sourceMatches.length;
  }
  function sourceChanged() {
    batchGeneration++; batchPreview = null; batchSelected.clear();
    $('batch-preview').hidden = true; $('batch-result').hidden = true; clearCreateError('source');
    clearTimeout(sourceTimer); $('source-matches').hidden = true; updateCreateButton();
    sourceTimer = setTimeout(async () => {
      const lines = sourceLines($('source').value); if (lines.length !== 1 || lines[0].length < 10) return;
      const source = lines[0], generation = batchGeneration, dialog = createGeneration;
      try {
        const matches = await api(`/source?${new URLSearchParams({source})}`);
        if (generation !== batchGeneration || !currentCreate(dialog)) return;
        sourceMatches = matches; renderSourceMatches();

      } catch { if (generation === batchGeneration && currentCreate(dialog)) $('source-matches').hidden = true; }
    },450);
  }
  $('source').addEventListener('input', sourceChanged);
  $('source-file').addEventListener('change', async () => {
    const file = $('source-file').files[0]; if (!file) return;
    try {
      if (file.size > BATCH_BODY_LIMIT) throw localizedError(() => t('text_size'));
      const content = await file.text();
      batchPayload(sourceLines(content)); $('discover-source').value = content; resetSourceReview(); $('discover-source').focus();
    } catch (error) { showDiscoverError(error); }
    finally { $('source-file').value = ''; }
  });
  function renderBatch() {
    $('batch-preview').hidden = false;
    localizedText('batch-summary',() => t('batch_summary',{selected:plural('selected_count',selectedBatchSources(batchPreview || [],batchSelected).length),total:formatNumber(batchPreview?.length || 0)}));
    $('batch-items').innerHTML = batchPreview.map(item => `<label class="batch-item"><input type="checkbox" data-batch-index="${esc(item.index)}" ${batchSelected.has(item.index) ? 'checked' : ''} ${selectableBatchItem(item) ? '' : 'disabled'}><span><span class="batch-source">${esc(item.source)}</span><small>${esc(batchItemDescription(item))}</small></span></label>`).join('');
    updateCreateButton();
  }
  $('batch-items').addEventListener('change', event => {
    const checkbox = event.target.closest('[data-batch-index]'); if (!checkbox) return;
    const index = Number(checkbox.dataset.batchIndex);
    if (checkbox.checked) batchSelected.add(index); else batchSelected.delete(index);
    localizedText('batch-summary',() => t('batch_summary',{selected:plural('selected_count',selectedBatchSources(batchPreview || [],batchSelected).length),total:formatNumber(batchPreview?.length || 0)}));
    updateCreateButton();
  });
  async function reviewBatch() {
    const generation = batchGeneration, dialog = createGeneration;
    const result = await api('/batches/preview', {method:'POST',body:batchPayload(sourceLines($('source').value))});
    if (generation !== batchGeneration || !currentCreate(dialog)) return;
    batchPreview = result.items; batchSelected = new Set(batchPreview.filter(selectableBatchItem).map(item => item.index)); renderBatch();
  }
  $('batch-review').onclick = async () => {
    const generation = batchGeneration, dialog = createGeneration;
    createBusy = true; updateCreateButton(); clearCreateError('source');
    try { await reviewBatch(); }
    catch (error) { if (generation === batchGeneration && currentCreate(dialog)) showCreateError(() => error.message, projectErrorField(error.code)); }
    finally { createBusy = false; updateCreateButton(); }
  };
  $('source-matches').addEventListener('click', async event => { const button = event.target.closest('[data-load-project]'); if (!button) return; selectionGeneration++; groupGeneration++; groupId = ''; $('group-select').value = ''; renderGroupControls(); requestedSelection = button.dataset.loadProject; $('create-dialog').close(); await poll(); announce(() => t('index_recovered')); });
  const openCreate = (returnFocus = document.activeElement) => {
    createReturnFocus = returnFocus;
    createGeneration++; diskGeneration++; clearTimeout(diskTimer); clearCreateError();
    $('destination').value = preferences.default_destination;
    $('concurrency').value = preferences.default_concurrency; $('concurrency-value').value = preferences.default_concurrency;
    localizedText('disk-info',() => ''); $('create-dialog').showModal(); $('create-title').focus();
    if (preferences.default_destination) checkDisk();
  };
  function restoreCreateFocus() {
    if (view !== 'discover') return;
    const target = createReturnFocus?.isConnected && createReturnFocus !== document.body && !createReturnFocus.disabled ?
      createReturnFocus : $('discover-source');
    target.focus();
  }
  function dismissCreate() {
    $('create-dialog').close();
    restoreCreateFocus();
  }
  $('create-dialog').addEventListener('cancel', event => {
    event.preventDefault();
    dismissCreate();
  });
  $('create-dialog').addEventListener('close', () => {
    if ($('create-dialog').open) return;
    diskGeneration++; clearTimeout(diskTimer);
    if (document.activeElement === document.body) restoreCreateFocus();
  });
  const clearDiscoverError = () => {
    setFieldError($('discover-source'),'discover-error',false);
    $('discover-error').hidden = true;
  };
  const showDiscoverError = error => {
    localizedText('discover-error',() => error.message);
    setFieldError($('discover-source'),'discover-error',true);
    $('discover-error').hidden = false;
  };
  let sourceReviewGeneration = 0, gallery = [], galleryReviewId, gallerySelected = new Set(), thumbnailObserver;
  function resetSourceReview() {
    sourceReviewGeneration++;
    clearDiscoverError(); $('review-html-file').hidden = true;
    $('gallery-panel').hidden = true; gallery = []; galleryReviewId = undefined; gallerySelected.clear(); thumbnailObserver?.disconnect();
    localizedText('discover-status',() => ''); mediaUI.clearResult();
  }
  async function openReviewed(sources, summary, kind = '', {selection, returnFocus} = {}) {
    reviewedKind = kind;
    reviewedGallery = selection;
    $('source').value = sources.join('\n'); sourceChanged();
    $('create-dialog').classList.toggle('gallery-download', Boolean(selection));
    if (selection) $('project-name').value = '';
    localizedText('create-source-summary',() => selection ? `${summary} · ${plural('selected_count',selection.indices.length)}` : summary);
    openCreate(returnFocus);
    if (sources.length > 1) {
      const dialog = createGeneration;
      createBusy = true; updateCreateButton();
      try { await reviewBatch(); }
      catch (error) { if (currentCreate(dialog)) showCreateError(() => error.message); }
      finally { createBusy = false; updateCreateButton(); }
    }
  }
  function syncGallerySelection() {
    $('gallery-review').disabled = !gallerySelected.size;
    const total = gallery.filter(asset => asset.kind !== 'embed').length;
    localizedText('gallery-count',() => t('gallery_count',{selected:formatNumber(gallerySelected.size),total:formatNumber(total)}));
    let canSelectVisible = false;
    for (const element of $('gallery-items').querySelectorAll('[data-gallery-item]')) {
      element.checked = gallerySelected.has(Number(element.value));
      if (!element.closest('.gallery-card').hidden && !element.checked) canSelectVisible = true;
    }
    $('gallery-select-all').disabled = !canSelectVisible;
    $('gallery-clear').disabled = !gallerySelected.size;
  }
  function filterGallery(filter) {
    for (const button of $('gallery-filters').querySelectorAll('[data-gallery-filter]')) {
      button.setAttribute('aria-pressed', String(button.dataset.galleryFilter === filter));
    }
    for (const card of $('gallery-items').querySelectorAll('[data-gallery-kind]')) {
      card.hidden = filter !== 'all' && card.dataset.galleryKind !== filter;
    }
    syncGallerySelection();
  }
  function showGallery(result, generation) {
    gallery = result.items;
    galleryReviewId = result.review_id;
    $('gallery-title').textContent = result.title || t('gallery_title');
    $('gallery-limit').hidden = !result.truncated;
    $('gallery-panel').hidden = false;
    $('gallery-items').innerHTML = gallery.map((asset,index) => {
      if (asset.kind === 'embed') return `<button type="button" class="gallery-card gallery-embed" data-gallery-kind="video" data-gallery-embed="${index}"><span class="gallery-visual">${esc(t('gallery_type_video'))}</span><span class="gallery-name">${esc(asset.name)}</span><span>${esc(t('review_links'))}</span></button>`;
      const kind = asset.kind === 'image' && /\.gif$/i.test(asset.name) ? 'gif' : asset.kind;
      const thumbnail = asset.kind === 'image' ? `<img alt="" data-gallery-thumb="${index}" hidden>` : '';
      return `<label class="gallery-card" data-gallery-kind="${esc(kind)}"><span class="gallery-visual">${thumbnail}<span class="gallery-type" data-i18n="gallery_type_${esc(kind)}">${esc(t('gallery_type_'+kind))}</span></span><span class="gallery-name" title="${esc(asset.name)}">${esc(asset.name)}</span><input type="checkbox" data-gallery-item value="${index}" aria-label="${esc(asset.name)}"></label>`;
    }).join('');
    filterGallery('all');
    $('gallery-title').focus();
    if (typeof IntersectionObserver !== 'function') return;
    const pending = [];
    let active = 0;
    async function loadVisible() {
      if (active >= 4 || !pending.length || generation !== sourceReviewGeneration) return;
      const img = pending.shift(), asset = gallery[Number(img.dataset.galleryThumb)];
      active++;
      try {
        const {image} = await api('/source/thumbnail',{method:'POST',body:JSON.stringify({source:asset.url})},10000);
        if (image && generation === sourceReviewGeneration && img.isConnected) { img.src = image; img.hidden = false; }
      } catch { /* File cards remain usable without a thumbnail. */ }
      finally { active--; void loadVisible(); }
    }
    thumbnailObserver = new IntersectionObserver(entries => {
      for (const entry of entries) if (entry.isIntersecting && generation === sourceReviewGeneration) {
        thumbnailObserver.unobserve(entry.target);
        pending.push(entry.target.querySelector('[data-gallery-thumb]')); void loadVisible();
      }
    });
    $('gallery-items').querySelectorAll('[data-gallery-thumb]').forEach(img => thumbnailObserver.observe(img.parentElement));
  }
  $('gallery-items').onchange = event => {
    const input = event.target.closest('[data-gallery-item]'); if (!input) return;
    const index = Number(input.value);
    if (!input.checked) gallerySelected.delete(index);
    else gallerySelected.add(index);
    syncGallerySelection();
  };
  $('gallery-items').onclick = event => {
    const button = event.target.closest('[data-gallery-embed]');
    if (button) mediaUI.review(gallery[Number(button.dataset.galleryEmbed)].url);
  };
  $('gallery-filters').onclick = event => {
    const button = event.target.closest('[data-gallery-filter]');
    if (button) filterGallery(button.dataset.galleryFilter);
  };
  $('gallery-select-all').onclick = () => {
    for (const element of $('gallery-items').querySelectorAll('.gallery-card:not([hidden]) [data-gallery-item]')) {
      gallerySelected.add(Number(element.value));
    }
    syncGallerySelection();
  };
  $('gallery-clear').onclick = () => { gallerySelected.clear(); syncGallerySelection(); };
  $('gallery-review').onclick = () => openReviewed([], $('gallery-title').textContent, 'file',
    {selection:{review_id:galleryReviewId,indices:[...gallerySelected]}});
  let originalFileLabel = 'review_html_file';
  $('review-html-file').onclick = () => openReviewed(sourceLines($('discover-source').value), t(originalFileLabel),'file');
  $('discover-source').addEventListener('input',resetSourceReview);
  $('discover-form').onsubmit = async event => {
    event.preventDefault(); if ($('discover-review').disabled) return;
    const returnFocus = document.activeElement;
    resetSourceReview(); const generation = sourceReviewGeneration;
    const sources = sourceLines($('discover-source').value);
    try {
      if (youtubeOnly && sources.length !== 1) throw localizedError(() => t('youtube_source'));
      if (!youtubeOnly) batchPayload(sources);
      if (sources.length > 1) { await openReviewed(sources,t('batch_review')); return; }
      $('discover-review').disabled = true;
      localizedText('discover-status',() => t('review_working'));
      const result = await api('/source/review',{method:'POST',body:JSON.stringify({source:sources[0]})},25000);
      if (generation !== sourceReviewGeneration) return;
      if (result.kind === 'gallery') showGallery(result,generation);
      else if (result.kind === 'media') {
        const accepted = await mediaUI.review(result.source || sources[0]);
        const showFallback = !accepted && result.allow_html_file ||
          result.allow_original_file && (!accepted || $('media-quick-format').disabled);
        if (showFallback && generation === sourceReviewGeneration) {
          originalFileLabel = result.allow_original_file ? 'review_original_file' : 'review_html_file';
          localizedText('review-html-file',() => t(originalFileLabel));
          $('review-html-file').hidden = false;
        }
      } else await openReviewed(sources,result.name || providerLabel(result),result.item_type,{returnFocus});
    } catch (error) { if (generation === sourceReviewGeneration) showDiscoverError(error); }
    finally { $('discover-review').disabled = false; if (generation === sourceReviewGeneration) localizedText('discover-status',() => ''); }
  };
  $('discover-paste').onclick = async () => {
    try { const value = await navigator.clipboard.readText(); if (value) { $('discover-source').value = value; resetSourceReview(); $('discover-source').focus(); } clearDiscoverError(); }
    catch { localizedText('discover-error',() => t('clipboard_failed')); $('discover-error').hidden = false; }
  };
  $('discover-form').addEventListener('dragover', event => { event.preventDefault(); $('discover-form').classList.add('drag-active'); });
  $('discover-form').addEventListener('dragleave', () => $('discover-form').classList.remove('drag-active'));
  $('discover-form').addEventListener('drop', async event => {
    event.preventDefault(); $('discover-form').classList.remove('drag-active'); clearDiscoverError();
    try {
      const file = event.dataTransfer.files[0];
      if (youtubeOnly && file) throw localizedError(() => t('youtube_source'));
      if (file && file.size > BATCH_BODY_LIMIT) throw localizedError(() => t('text_size'));
      const text = file ? await file.text() : event.dataTransfer.getData('text/uri-list').split(/\r?\n/).filter(line => !line.startsWith('#')).join('\n') || event.dataTransfer.getData('text/plain');
      batchPayload(sourceLines(text)); $('discover-source').value = text; resetSourceReview(); $('discover-source').focus();
    } catch (error) { localizedText('discover-error',() => error.message); $('discover-error').hidden = false; }
  });
  $('new-job').onclick = $('empty-new').onclick = () => { $('discover-view').onclick(); $('discover-source').focus(); };
  $('create-dialog').querySelectorAll('.close-dialog').forEach(button => button.onclick = dismissCreate);
  $('concurrency').oninput = () => { $('concurrency-value').value = $('concurrency').value; clearCreateError('concurrency'); };
  $('project-name').addEventListener('input', () => clearCreateError('project-name'));
  $('pick-directory').onclick = async () => {
    const dialog = createGeneration, requestedValue = $('destination').value;
    $('pick-directory').disabled = true;
    try { const result = await api('/pick-directory', {method:'POST'}, 300000); if (result.path && currentCreate(dialog) && requestedValue === $('destination').value) { clearCreateError('destination'); $('destination').value = result.path; checkDisk(); } }
    catch (error) { if (currentCreate(dialog) && requestedValue === $('destination').value) showCreateError(() => t('manual_destination',{error:error.message})); }
    finally { $('pick-directory').disabled = false; }
  };
  async function checkDisk() {
    const request = ++diskGeneration, dialog = createGeneration;
    const path = $('destination').value.trim(); if (!path) { localizedText('disk-info',() => ''); return; }
    const current = () => currentCreate(dialog) && request === diskGeneration && path === $('destination').value.trim();
    try { const disk = await api(`/disk?${new URLSearchParams({path})}`); if (current()) localizedText('disk-info',() => t('disk_space',{free:formatBytes(disk.free),total:formatBytes(disk.total)})); }
    catch (error) { if (current()) localizedText('disk-info',() => t('disk_failed',{error:error.message})); }
  }
  $('destination').addEventListener('input', () => {
    diskGeneration++; clearTimeout(diskTimer); clearCreateError('destination');
    localizedText('disk-info',() => ''); diskTimer = setTimeout(checkDisk,500);
  });
  $('create-form').onsubmit = async event => {
    event.preventDefault(); if (createBusy) return; selectionGeneration++; requestedSelection = null; createBusy = true; updateCreateButton(); clearCreateError();
    const submitGeneration = batchGeneration, intent = selectionGeneration, dialog = createGeneration;
    const download = reviewedKind === 'file', galleryRequest = reviewedGallery;
    const fields = ['source','destination','project-name','concurrency'];
    const submittedValues = fields.map(field => $(field).value);
    const current = () => currentCreate(dialog) && submitGeneration === batchGeneration &&
      fields.every((field,index) => $(field).value === submittedValues[index]);
    try {
      if (sourceLines($('source').value).length > 1) {
        if (!batchPreview) { await reviewBatch(); return; }
        const sources = selectedBatchSources(batchPreview,batchSelected);
        const generation = batchGeneration;
        const result = await api('/batches', {method:'POST',body:batchPayload(sources,{destination:$('destination').value.trim(),concurrency:Number($('concurrency').value),name:$('project-name').value.trim()})});
        const errors = result.items.filter(item => item.status === 'error');
        if (download && result.batch_id && !result.partial && !errors.length && current()) {
          await api(`/batches/${encodeURIComponent(result.batch_id)}/start`,{method:'POST'},120000);
        }
        if (generation === batchGeneration && current()) {
          if (intent === selectionGeneration && result.batch_id) {
            groupId = result.batch_id; groupGeneration++; groupSnapshots.set(groupId,{items:result.items});
            $('group-select').insertAdjacentHTML('beforeend',`<option value="${esc(groupId)}">${esc($('project-name').value.trim() || t('saved_group'))}</option>`);
            $('group-select').value = groupId; renderGroupControls();
          }
          localizedText('batch-result',() => t('batch_created',{created:formatNumber(result.created_count),reused:formatNumber(result.items.filter(item => item.status === 'reused').length)}));
          $('batch-result').hidden = false;
          if (errors.length || result.partial) {
            showCreateError(() => errors.map(item => `${sources[item.index] || t('link',{number:formatNumber(item.index+1)})}: ${errorMessage(item) || t('save_failed')}`).join('\n') || t('batch_partial'));
          } else { $('create-dialog').close(); if (intent === selectionGeneration) requestedSelection = result.items.find(item => item.job_id)?.job_id || null; view = 'queue'; syncView(); }
        }
        lastGroups = 0; await poll(); announce(() => t('batch_done')); return;
      }
      const destination = $('destination').value.trim(), concurrency = Number($('concurrency').value), name = $('project-name').value.trim();
      const source = galleryRequest ?? {source:$('source').value.trim()};
      const result = await api(galleryRequest ? '/gallery/download' : '/jobs',
        {method:'POST',body:JSON.stringify({...source,destination,concurrency,name})});
      if (download && !galleryRequest && result.id && current()) await api(`/jobs/${encodeURIComponent(result.id)}/start`,{method:'POST'});
      if (current()) {
        $('create-dialog').close();
        if (intent === selectionGeneration) { groupId = ''; groupGeneration++; $('group-select').value = ''; renderGroupControls(); requestedSelection = result.id || null; }
        view = 'queue'; syncView();
      }
      await poll(); announce(() => t('project_saved'));
    } catch (error) { if (current()) showCreateError(() => error.message, projectErrorField(error.code)); }
    finally { createBusy = false; updateCreateButton(); }
  };
  window.addEventListener('resize', () => { if (currentJob()) drawChart(currentJob()); });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
  if (!token) { stopped = true; connectionError(() => t('missing_token')); }
  else api('/health').then(() => { mediaUI.load(); return loadPreferences().then(poll); }).catch(error => connectionError(error));
  localizeDocument(document); syncView();
  setInterval(poll,500);
}
