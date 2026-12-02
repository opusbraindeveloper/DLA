"""Exercise the actual native controls; database inspection is read-only.

Called only by rendered_ui.py on its owned nested display and private AT-SPI bus.
The fixed MDN sample has a previously measured local reference digest. Optional
public HLS checks its assembly receipt, streams, duration and full decode. Neither
uses a publisher-provided checksum. No app API injection or test backend is used.
"""
import hashlib
import json
import sqlite3
import time
import string
import subprocess
from pathlib import Path

PAGE = 'https://mdn.github.io/learning-area/html/multimedia-and-embedding/video-and-audio-content/simple-video.html'
REFERENCE = '074b046f0832c1c262a7a3e015b042092fa226b1550b83a7d14cca9025d34e1e'


def run_flow(find, pump, snapshot, screenshot, data_home, *, hls=False, restart=None, discontinuous=False, concat_checkpoint=None, paired=False):
    page = 'https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8' if hls else PAGE
    if discontinuous:
        assert hls
        page='https://playertest.longtailvideo.com/adaptive/boxee/playlist.m3u8'
    if paired:
        assert hls and not discontinuous
        page='https://storage.googleapis.com/shaka-demo-assets/angel-one-hls/hls.m3u8'
    database = data_home/'dla/tasks.db'
    destination = data_home/'media-download'
    destination.mkdir(mode=0o700)

    def rows(sql):
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql)]

    def wait(predicate, label, timeout=25):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pump(.1)
            result = predicate()
            if result:
                return result
        raise AssertionError('Native media fixture timed out: ' + label)

    def click(name, prefix=False, role=None):
        from gi.repository import Atspi
        def actionable():
            control = find(name, prefix=prefix, interface='Action', role=role)
            return control if control and control.get_state_set().contains(Atspi.StateType.SENSITIVE) else None
        control = wait(actionable, name, 5)
        if not control.get_action_iface().do_action(0):
            screenshot('frozen-media-action-failure.png')
            raise AssertionError('Native action failed: ' + name + ' role=' + control.get_role_name())
        pump(.15)

    def fill(name, value):
        control = wait(lambda: find(name, role='entry'), name, 5)
        assert control.get_component_iface().grab_focus(), 'Cannot focus native media input'
        from nested_x import press_nested_key
        press_nested_key('a', ('Control_L',))
        punctuation = {'/': ('slash', ()), ':': ('semicolon', ('Shift_L',)),
                       '.': ('period', ()), '-': ('minus', ()), '_': ('minus', ('Shift_L',))}
        for char in value:
            if char in string.ascii_letters + string.digits:
                key, modifiers = char.lower(), ('Shift_L',) if char.isupper() else ()
            else:
                key, modifiers = punctuation[char]
            press_nested_key(key, modifiers)
        pump(.15)
        from gi.repository import Atspi
        text = control.get_text_iface()
        try:
            wait(lambda: Atspi.Text.get_text(text, 0, Atspi.Text.get_character_count(text)) == value,
                 'keyboard input delivered', 8)
        except AssertionError:
            actual = Atspi.Text.get_text(text, 0, Atspi.Text.get_character_count(text))
            screenshot('frozen-media-input-failure.png')
            raise AssertionError('Native fixture input differs: ' + repr(actual))

    click('Descubrir')
    fill('Página multimedia pública', page)
    click('Previsualizar')
    draft = wait(lambda: next(iter(rows('SELECT id,catalog,selection FROM media_drafts')), None), 'preview')
    catalog = json.loads(draft['catalog'])
    if hls:
        assert catalog['extractor']=='Generic'
        fmt=min(catalog['formats'],key=lambda f:(f['height'] or 10**6,f['width'] or 10**6))
        assert fmt['format_id']==('482' if paired else '0' if discontinuous else '240') and fmt['protocol']=='m3u8_native'
    else:
        assert catalog['extractor'] == 'HTML5MediaEmbed'
        assert len(catalog['formats']) == 1
        fmt = catalog['formats'][0]
    if paired:
        audio=next(f for f in catalog['formats'] if f['format_id']=='default-audio-group-stream_5')
        assert audio['video_codec']=='none' and audio['audio_codec']=='mp4a.40.2'
        mode=wait(lambda:find('Modo'),'mode control',5)
        assert mode.get_component_iface().grab_focus()
        from nested_x import press_nested_key
        press_nested_key('End');pump(.2)
    click(fmt['format_id'] + ' ·', prefix=True)
    if paired:click(audio['format_id'] + ' ·',prefix=True)
    click('Guardar selección')
    draft = wait(lambda: next((r for r in rows('SELECT id,selection FROM media_drafts') if r['selection']), None), 'saved selection')
    selection = json.loads(draft['selection'])
    assert selection['mode'] == ('combined' if paired else 'original')
    assert set(selection['format_ids']) == ({fmt['format_id'],audio['format_id']} if paired else {fmt['format_id']})
    assert not rows('SELECT id FROM jobs'), 'Saving a selection unexpectedly created a job'
    fill('Carpeta de destino', str(destination))
    click('Añadir a Descargas')
    job = wait(lambda: next(iter(rows('SELECT id,name,state,destination FROM jobs')), None), 'ready job')
    assert job['state'] == 'ready', 'Activation must not start downloading'
    click('Añadir a Descargas')
    pump(.4)
    assert len(rows('SELECT id FROM jobs')) == 1
    merge_help_visible = any('Matroska' in r['name'] or 'Matroska' in r.get('text', '') for r in snapshot())
    screenshot('frozen-media-selection.png')
    click('Descargas', prefix=True)
    click(job['name'], prefix=True)
    click('Descargar pendientes', role='push button')
    crash_evidence=None;unfinished={};receipted=[];pair_part_inode=None
    if restart is not None:
        assert hls
        def checkpoint():
            if not rows("SELECT name FROM sqlite_master WHERE type='table' AND name='media_segments'"):return None
            completed=rows("SELECT id,path,bytes,local_hash FROM media_segments WHERE state='completed' ORDER BY ordinal")
            return completed if 3<=len(completed)<64 else None
        if concat_checkpoint is not None:
            # A small pair merge can complete between ordinary UI polling ticks.
            # Observe only this owned app's children; no pacing/instrumentation.
            deadline=time.monotonic()+40
            observed=None
            while not observed and time.monotonic()<deadline:
                observed=concat_checkpoint()
                if not observed:time.sleep(.001)
            assert observed,'No owned native assembly process observed'
            completed=rows("SELECT id,path,bytes,local_hash FROM media_segments WHERE state='completed' ORDER BY ordinal")
            assert completed and all(row['state']!='completed' for row in rows('SELECT state FROM files'))
            receipted=rows('SELECT path FROM media_staging_receipts')
            known={r['path'] for r in receipted}
            for path in Path(job['destination']).glob('.gdd-hls-output-*'):
                if path.name not in known:unfinished[path.name]=path.stat().st_ino
            if paired:
                file_id=rows('SELECT id FROM files')[0]['id']
                pair_part_inode=(Path(job['destination'])/f'.gdd-{file_id}.part').stat().st_ino
                assert not unfinished,'Pair input staging should already have receipts'
            else:
                assert unfinished,'Expected unfinished, unreceipted concat output'
        else:
            observed=None
            completed=wait(checkpoint,'segments completed before SIGKILL',40)
        identities={r['id']:(Path(job['destination'])/r['path']).stat().st_ino for r in completed}
        crash_evidence=restart()
        if observed is not None:crash_evidence.update(concat_checkpoint=observed,unreceipted_hls_artifacts_at_crash=len(unfinished))
        retained=rows("SELECT id,path,bytes,local_hash FROM media_segments WHERE state='completed'")
        by_id={r['id']:r for r in retained}
        assert all(by_id.get(r['id'])==r for r in completed),'Completed segment receipts changed on reopen'
        assert all((Path(job['destination'])/r['path']).stat().st_ino==identities[r['id']] for r in completed),'Completed files replaced on reopen'
        crash_evidence.update(completed_segments_before_crash=len(completed),
            completed_receipts_and_inodes_preserved=True,explicit_start_after_reopen=False)
    wait(lambda: any(r['state'] == 'completed' for r in rows('SELECT state FROM jobs')), 'completed transfer', 180 if hls else 30)
    files = rows('SELECT path,local_hash,state FROM files')
    assert len(files) == 1 and files[0]['state'] == 'completed'
    saved = Path(job['destination'])/files[0]['path']
    if pair_part_inode is not None:
        assert saved.stat().st_ino==pair_part_inode,'Owned final staging inode was unexpectedly replaced'
        crash_evidence.update(pair_output_inode_reused=True,staging_receipt_rows_at_crash=len(receipted))
    digest = hashlib.sha256(saved.read_bytes()).hexdigest()
    assert digest == files[0]['local_hash'], 'Output receipt mismatch'
    hls_evidence=None
    if hls:
        segments=rows('SELECT state,count(*) n FROM media_segments GROUP BY state')
        assert segments==[{'state':'completed','n':32 if paired else 1 if discontinuous else 64}]
        timeline_rows=rows('SELECT discontinuity FROM media_segment_order ORDER BY ordinal')
        timeline_count=len({row['discontinuity'] for row in timeline_rows})
        assert len(timeline_rows)==(30 if paired else 7 if discontinuous else 64)
        if paired:
            assert rows('PRAGMA user_version')==[{'user_version':8}]
            assert {r['track_key'] for r in rows('SELECT track_key FROM media_segment_plans')}==set(selection['format_ids'])
        assert timeline_count==(7 if discontinuous else 1)
        probe=json.loads(subprocess.check_output(['/usr/bin/ffprobe','-v','error','-count_frames',
            '-show_entries','format=duration:stream=codec_name,codec_type,width,height,nb_read_frames',
            '-of','json',str(saved)],timeout=60))
        assert abs(float(probe['format']['duration'])-(60.0 if paired else 42.042 if discontinuous else 634.634))<1
        assert {s['codec_name'] for s in probe['streams']}=={'h264','aac'}
        decoded=subprocess.run(['/usr/bin/ffmpeg','-v','error','-xerror','-i',str(saved),'-f','null','-'],capture_output=True,timeout=60)
        assert decoded.returncode==0,decoded.stderr.decode()[:1000]
        def cleanup_complete():
            paths=list(Path(job['destination']).glob('.gdd-*'))
            return {p.name for p in paths}==set(unfinished)
        wait(cleanup_complete,'verified resource cleanup',10)
        assert all((Path(job['destination'])/name).stat().st_ino==inode for name,inode in unfinished.items())
        assert all(not (Path(job['destination'])/row['path']).exists() for row in receipted)
        if crash_evidence is not None and unfinished:
            crash_evidence.update(unreceipted_artifacts_preserved=True,receipted_artifacts_cleaned=True)
        hls_evidence={'segments':len(timeline_rows),'unique_resources':segments[0]['n'],
            'timelines':timeline_count,'paired':paired,'probe':probe,'full_decode_passed':True,'private_leftovers':len(unfinished),
            'private_leftovers_scope':'Preserved unreceipted crash artifacts only' if unfinished else 'None'}
        if discontinuous:
            import importlib.util
            helper=Path(__file__).resolve().parents[2]/'research/media/public_hls_probe.py'
            spec=importlib.util.spec_from_file_location('public_hls_probe',helper)
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            count=module.verify_repeated_video('/usr/bin/ffmpeg',saved,7)
            assert count==181
            hls_evidence.update(repetitions_frame_hash_equal=True,frames_each=count)
    else:
        assert saved.stat().st_size == 330618, 'Public sample size changed'
        assert digest == REFERENCE, 'Public sample bytes differ from local reference'
    click('Biblioteca', prefix=True)
    wait(lambda: any(job['name'] in r['name'] or job['name'] in r.get('text', '') for r in snapshot()), 'library item', 5)
    assert any('Multimedia' in r['name'] or 'Multimedia' in r.get('text', '') for r in snapshot())
    screenshot('frozen-media-library.png')
    return dict(passed=True, actual_native_controls=True, actual_frozen_worker=True,
                public_page=page, hls=hls_evidence, crash_recovery=crash_evidence, selected_format=fmt['format_id'],selected_formats=selection['format_ids'],
                selection_did_not_create_job=True, activation_ready_without_transfer=True,
                activation_idempotent=True, explicit_start_completed=True,
                bytes=saved.stat().st_size, local_reference_sha256=digest,
                source_hash_claimed=False, library_media_label=True,
                database_only_inspected_readonly=True, merge_help_visible=merge_help_visible)
