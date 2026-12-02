"""Complete public HLS source-engine probe; no mocked discovery or transport."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
SOURCE='https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8'
SOURCE_REFERENCE='https://github.com/video-dev/hls.js/blob/master/demo/basic-usage.html'


def verify_repeated_video(ffmpeg, final, count):
    raw=subprocess.check_output([str(ffmpeg),'-v','error','-i',str(final),
        '-map','0:v:0','-f','framemd5','-'],timeout=90).decode()
    hashes=[line.rsplit(',',1)[-1].strip() for line in raw.splitlines() if line and not line.startswith('#')]
    assert hashes and len(hashes)%count==0
    length=len(hashes)//count
    assert all(hashes[offset:offset+length]==hashes[:length] for offset in range(0,len(hashes),length))
    return length


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wheel',type=Path,required=True)
    parser.add_argument('--work-dir',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--source',default=SOURCE)
    parser.add_argument('--source-reference',default=SOURCE_REFERENCE)
    parser.add_argument('--require-discontinuities',action='store_true')
    parser.add_argument('--paired',action='store_true')
    args=parser.parse_args()
    work=args.work_dir.resolve();work.mkdir(parents=True,exist_ok=False)
    from drive_downloader.engine import Engine
    from drive_downloader.media_catalog import MediaItem,MediaSelection
    from drive_downloader.media_discovery import resolve_hls
    from drive_downloader.media_service import MediaBackend
    from drive_downloader.media_merge import MergeBackend
    from drive_downloader.media_merge_backend import verify_merge_executable
    backend=MergeBackend(*(verify_merge_executable(Path('/usr/bin')/name,name) for name in ('ffmpeg','ffprobe')))
    wheel=args.wheel.resolve()
    engine=Engine(work/'jobs.db',media_backend=MediaBackend(wheel),media_merge_backend=backend)
    started=time.monotonic()
    try:
        draft=engine.media.preview(args.source)
        catalog=MediaItem.from_dict(draft['catalog'])
        if args.paired:
            selected=min((f for f in catalog.formats if f.delivery=='hls' and f.has_video is True and f.has_audio is False and not f.drm),
                         key=lambda f:(f.height or 10**6,f.width or 10**6,f.format_id))
            audio=min((f for f in catalog.formats if f.delivery=='hls' and f.has_video is False and f.has_audio is True
                       and not f.drm and f.audio_codec.startswith(('mp4a','aac'))),
                      key=lambda f:(f.language not in ('en','eng'),f.format_id))
            selection=MediaSelection(catalog.extractor,catalog.media_id,'combined',(selected.format_id,audio.format_id))
            plans=[resolve_hls(args.source,selection,format_id=ident,backend_wheel=wheel).load_plan()
                   for ident in selection.format_ids]
        else:
            selected=min((f for f in catalog.formats if f.delivery=='hls' and f.has_video is not False and f.has_audio is not False and not f.drm),
                         key=lambda f:(f.height or 10**6,f.width or 10**6,f.format_id))
            selection=MediaSelection(catalog.extractor,catalog.media_id,'original',(selected.format_id,))
            plans=[resolve_hls(args.source,selection,backend_wheel=wheel).load_plan()]
        plan=plans[0]
        timelines=sum(len({segment.discontinuity for segment in track.segments}) for track in plans)
        if args.require_discontinuities:assert any(len({s.discontinuity for s in track.segments})>1 for track in plans)
        expected_durations=[float(sum(s.duration for s in track.segments)) for track in plans]
        expected_duration=max(expected_durations)
        draft=engine.media.select(draft['id'],selection.to_dict(),draft['revision'])
        job=engine.activate_media(draft['id'],draft['revision'],str(work))
        assert job['state']=='ready'
        engine.start();engine.action(job['id'],'start')
        last_report=0
        while True:
            state=engine.get(job['id'])['state']
            if state in ('completed','failed','cancelled','paused'):break
            elapsed=time.monotonic()-started
            network=engine.network.get(job['id'],0)
            if elapsed>600 or network>128*1024*1024:
                engine.action(job['id'],'pause');raise AssertionError('Probe budget exceeded; isolated job paused')
            if elapsed-last_report>15:
                print(json.dumps({'state':state,'seconds':round(elapsed,1),'network_bytes':network}),flush=True)
                last_report=elapsed
            time.sleep(.2)
        assert state=='completed',engine.db.rows('SELECT state,error FROM files')
        while engine.active:time.sleep(.05)
        row=engine.db.rows('SELECT * FROM files')[0]
        final=Path(job['destination'])/row['path']
        digest=hashlib.sha256()
        with final.open('rb') as stream:
            while chunk:=stream.read(1024*1024):digest.update(chunk)
        assert digest.hexdigest()==row['local_hash']
        streams=json.loads(subprocess.check_output([str(backend.ffprobe),'-v','error','-count_frames',
            '-show_entries','format=duration:stream=codec_name,codec_type,width,height,nb_read_frames',
            '-of','json',str(final)],timeout=90))
        duration=float(streams['format']['duration'])
        assert abs(duration-expected_duration)<1,(duration,expected_duration)
        video=[s for s in streams['streams'] if s['codec_type']=='video']
        audio=[s for s in streams['streams'] if s['codec_type']=='audio']
        assert len(video)==len(audio)==1 and video[0]['codec_name']=='h264' and audio[0]['codec_name']=='aac'
        if selected.width is not None:assert video[0]['width']==selected.width
        if selected.height is not None:assert video[0]['height']==selected.height
        decoded=subprocess.run([str(backend.ffmpeg),'-v','error','-xerror','-i',str(final),'-f','null','-'],capture_output=True,timeout=90)
        assert decoded.returncode==0,decoded.stderr.decode()[:1000]
        segments=engine.db.rows('SELECT state,count(*) n FROM media_segments GROUP BY state')
        leftovers=list(Path(job['destination']).glob('.gdd-*'))
        assert not leftovers
        result={'scope':__doc__,'source':args.source,'source_reference':args.source_reference,'timelines':timelines,
            'selection':selection.to_dict(),'format':selected.to_dict(),'segments':sum(len(track.segments) for track in plans),'paired':args.paired,
            'track_manifest_durations':expected_durations,'track_segment_counts':[len(track.segments) for track in plans],
            'track_initializations':[len({s.initialization for s in track.segments if s.initialization}) for track in plans],
            'segment_states':segments,'manifest_duration_seconds':expected_duration,'output_duration_seconds':duration,
            'output_bytes':final.stat().st_size,'local_sha256':digest.hexdigest(),'verification':row['verification'],
            'publisher_hash_available':False,'network_bytes':engine.network.get(job['id'],0),
            'network_counter_scope':'Engine segment/revalidation body bytes; excludes extractor/manifest traffic and protocol overhead',
            'probe':streams,'full_decode_passed':True,'private_leftovers':len(leftovers),
            'seconds':round(time.monotonic()-started,3),'frozen_binary':False,'native_ui':False}
        result['unique_resources']=sum(len({(segment.resource,segment.initialization) for segment in track.segments}) for track in plans)
        if not args.paired and result['unique_resources']==1 and timelines==len(plan.segments)>1:
            result['decoded_video_frames_per_repeated_resource']=verify_repeated_video(backend.ffmpeg,final,timelines)
            result['repetitions_frame_hash_equal']=True
        args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result),flush=True)
    finally:engine.close()
    return 0


if __name__=='__main__':raise SystemExit(main())
