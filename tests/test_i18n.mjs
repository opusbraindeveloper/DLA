import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {test,afterEach} from 'node:test';
const source = await readFile(new URL('../drive_downloader/static/app.js',import.meta.url),'utf8');
const catalogSource = await readFile(new URL('../drive_downloader/static/i18n.js',import.meta.url),'utf8');
const html = await readFile(new URL('../drive_downloader/static/index.html',import.meta.url),'utf8');
const catalogURL = `data:text/javascript;base64,${Buffer.from(catalogSource).toString('base64')}`;
const i18n = await import(catalogURL);
const mediaSource = await readFile(new URL('../drive_downloader/static/media.js',import.meta.url),'utf8');
const mediaURL = `data:text/javascript;base64,${Buffer.from(mediaSource.replace("'./i18n.js'",JSON.stringify(catalogURL))).toString('base64')}`;
const ui = await import(`data:text/javascript;base64,${Buffer.from(source.replace("'./i18n.js'",JSON.stringify(catalogURL)).replace("'./media.js'",JSON.stringify(mediaURL))).toString('base64')}`);
afterEach(() => i18n.setLocale('es'));

test('complete catalogs have identical keys and interpolation parameters',() => {
  assert.deepEqual(Object.keys(i18n.catalogs.es).sort(),Object.keys(i18n.catalogs.en).sort());
  assert.ok(Object.keys(i18n.catalogs.es).length >= 300);
  for (const key of Object.keys(i18n.catalogs.es)) {
    const params = value => [...value.matchAll(/\{(\w+)\}/g)].map(match=>match[1]).sort();
    assert.deepEqual(params(i18n.catalogs.es[key]),params(i18n.catalogs.en[key]),key);
    for (const locale of ['es','en']) assert.ok(i18n.catalogs[locale][key].trim(),`${locale}:${key}`);
  }
});
test('all explicit static and literal dynamic translation keys exist',() => {
  const keys = [...html.matchAll(/data-i18n(?:-[\w-]+)?="([^"]+)"/g),...(source+mediaSource).matchAll(/\bt\('([^']+)'/g)].map(m=>m[1]);
  for(const key of keys) if(!key.endsWith('_')) assert.ok(Object.hasOwn(i18n.catalogs.es,key),key);
  for(const view of ['discover','queue','library','history','settings']) assert.ok(i18n.catalogs.en[`nav_${view}`]);
});
test('locale defaults and persistence payload use only es and en',() => {
  assert.equal(i18n.getLocale(),'es');
  assert.equal(ui.preferenceDefaults().locale,'en');
  assert.equal(ui.preferenceDefaults({locale:'en'}).locale,'en');
  for(const locale of ['fr','EN',null,{},1]) assert.equal(ui.preferenceDefaults({locale}).locale,'en');
  assert.match(html,/select id="settings-language"/);
  assert.match(source,/locale:\$\('settings-language'\)\.value/);
  assert.match(source,/setLocale\(preferences.locale\)/);
});
test('switching locale updates states, verification, sizes, dates, waits and batch validation',() => {
  i18n.setLocale('en');
  assert.equal(ui.stateLabel({state:'paused'}),'Paused');
  assert.equal(ui.verificationLabels['source-md5'],'Source MD5 verified');
  assert.equal(ui.formatBytes(1536),'1.5 KiB');
  assert.equal(ui.formatBytes(null),'Unknown');
  assert.match(ui.retryNotice({state:'running',retry_at:2000,active:[]},1000),/automatic retry:.*You can pause/);
  assert.throws(()=>ui.batchPayload([]),/between 1 and 50/);
  assert.equal(ui.folderBreadcrumbs('Álbum')[0].name,'Root');
  i18n.setLocale('es');
  assert.equal(ui.stateLabel({state:'paused'}),'En pausa');
  assert.equal(ui.verificationLabels['source-md5'],'MD5 de origen verificado');
  assert.equal(ui.formatBytes(1536),'1,5 KiB');
});
test('counts and notices handle singular, plural, zero, and local number formatting',() => {
  for(const locale of ['es','en']) {
    i18n.setLocale(locale);
    assert.equal(i18n.plural('items',1),locale==='en'?'1 item':'1 elemento');
    assert.equal(i18n.plural('items',2),locale==='en'?'2 items':'2 elementos');
    assert.equal(i18n.plural('items',0),locale==='en'?'0 items':'0 elementos');
    const summary=ui.selectionSummary({selected_count:1,total_count:1,selected_known_bytes:0,selected_unknown_count:0,index_complete:true});
    assert.match(summary,locale==='en'?/1 selected out of 1 file ·/:/1 seleccionado de 1 archivo ·/);
    const notice=ui.groupActionNotice({items:[{status:'skipped',state:'cancelled'}]},'start');
    assert.match(notice.message,locale==='en'?/Project still cancelled: 1/:/Proyecto que sigue cancelado: 1/);
  }
  i18n.setLocale('en');assert.equal(i18n.formatNumber(12345),'12,345');
  i18n.setLocale('es');assert.equal(i18n.formatNumber(12345),'12.345');
});
test('API errors choose explicit locale translations and preserve unknown diagnostics verbatim',() => {
  const error={error:'Spanish original',error_code:'invalid_destination',error_translations:{es:'Ruta inválida',en:'Invalid path'}};
  i18n.setLocale('en');assert.equal(i18n.errorMessage(error),'Invalid path');
  assert.equal(ui.batchItemDescription({...error,valid:false}),'Invalid path');
  i18n.setLocale('es');assert.equal(i18n.errorMessage(error),'Ruta inválida');
  for(const locale of ['es','en']) {
    i18n.setLocale(locale);
    assert.equal(i18n.errorMessage({error:'Raw provider error <404>'}),'Raw provider error <404>');
    assert.equal(i18n.errorMessage({detail:'Provider timeout: upstream'}),'Provider timeout: upstream');
  }
  const live = ui.localizedError(()=>i18n.errorMessage(error));
  i18n.setLocale('en');assert.equal(live.message,'Invalid path');
  i18n.setLocale('es');assert.equal(live.message,'Ruta inválida');
});
test('locale switching preserves untrusted filenames and source names with escaped markup',() => {
  i18n.setLocale('en');
  const markup=ui.treeRowMarkup({kind:'file',name:'Canción <img>',path:'Álbum/<img>',size:null,selected:false,state:'pending'},0,true);
  assert.match(markup,/Canción &lt;img&gt;/);assert.match(markup,/Include file/);assert.match(markup,/Excluded from download/);
  assert.doesNotMatch(markup,/<img>|Incluir archivo/);
  assert.equal(i18n.t('open_named',{name:'Proyecto español'}),'Open Proyecto español');
  assert.throws(()=>i18n.t('not_a_key'),/Unknown translation key/);
});
test('document localization changes only marked text and attributes, never inputs or HTML',() => {
  const text={dataset:{i18n:'nav_settings'},textContent:'Ajustes'};
  const attributes={'data-i18n-placeholder':'search_path'};
  const field={value:'Nombre español <script>',getAttribute:key=>attributes[key],setAttribute:(key,value)=>attributes[key]=value};
  const slot={nodeType:3,textContent:'Descargas'}, counter={nodeType:1,textContent:'42'};
  const mixed={dataset:{i18nText:'nav_queue'},childNodes:[{nodeType:1},slot,counter]};
  const doc={documentElement:{lang:'es'},querySelectorAll:selector=>selector==='[data-i18n]'?[text]:selector==='[data-i18n-text]'?[mixed]:selector==='[data-i18n-placeholder]'?[field]:[]};
  i18n.setLocale('en');i18n.localizeDocument(doc);
  assert.equal(doc.documentElement.lang,'en');assert.equal(text.textContent,'Settings');assert.equal(attributes.placeholder,'Search by name or path');assert.equal(field.value,'Nombre español <script>');assert.equal(slot.textContent,'Downloads');assert.equal(counter.textContent,'42');
  assert.doesNotMatch(catalogSource,/innerHTML|replaceAll/);
});
test('live locale refresh preserves selection intent and performs only read operations',() => {
  const refresh=source.slice(source.indexOf('  function refreshLocale()'),source.indexOf('  function showPreferences'));
  assert.match(refresh,/const jobId = selected, savedOffset = offset/);
  assert.match(refresh,/fileSearch/);assert.match(refresh,/fileState/);
  assert.doesNotMatch(refresh,/method:|action\(|sourceChanged|\.reset\(|selectionGeneration\+\+|jobs =/);
});

 test('persisted diagnostics select current locale and preserve original fallback',() => {
  const row={warning:'original <tag>',warning_translations:{es:'Aviso <tag>',en:'Warning <tag>'},error:'opaque error'};
  i18n.setLocale('en');assert.equal(i18n.diagnosticMessage(row,'warning'),'Warning <tag>');
  assert.equal(i18n.diagnosticMessage(row),'opaque error');
  i18n.setLocale('es');assert.equal(i18n.diagnosticMessage(row,'warning'),'Aviso <tag>');
  assert.equal(i18n.diagnosticMessage({check_error:'upstream raw'},'check_error'),'upstream raw');
  assert.match(source,/esc\(diagnosticMessage\(file\)\)/);
  assert.match(source,/esc\(diagnosticMessage\(file, 'check_error'\)\)/);
});

test('source SHA-256 verification has distinct localized meaning', () => {
  i18n.setLocale('es');
  assert.equal(ui.verificationLabels['source-sha256'],'SHA-256 de origen verificado');
  assert.notEqual(ui.verificationLabels['source-sha256'],ui.verificationLabels['size-only']);
  i18n.setLocale('en');
  assert.equal(ui.verificationLabels['source-sha256'],'Source SHA-256 verified');
  assert.notEqual(ui.verificationLabels['source-sha256'],ui.verificationLabels.unverified);
});
