"""Owned local experiments: compare decoded content, not container duration.

This is a bounded research fixture, not the production trimming implementation.
No provider URLs, existing user files, or mandatory transcoding are involved.
"""
import argparse
from array import array
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import subprocess
import os
import struct
import sys
import tempfile

WIDTH, HEIGHT, RATE, SAMPLE_RATE, SECONDS = 160, 90, 30, 48000, 4
START, END = Fraction(37,100), Fraction(243,100)


def run(argv):
    return subprocess.run(argv,check=True,capture_output=True,timeout=30).stdout


def decode(path,kind,visible_duration=None):
    options=(['-fps_mode','passthrough','-pix_fmt','yuv420p','-f','rawvideo'] if kind=='v'
             else ['-c:a','pcm_f32le','-f','f32le'])
    limit=[] if visible_duration is None else ['-t',str(float(visible_duration))]
    return run(['ffmpeg','-v','error','-i',str(path),'-map',f'0:{kind}:0',*limit,*options,'-'])


def hashes(raw):
    frame_size=WIDTH*HEIGHT*3//2
    assert len(raw)%frame_size==0
    return [hashlib.sha256(raw[i:i+frame_size]).hexdigest() for i in range(0,len(raw),frame_size)]


def edit_fixture_window(source,output,start,end,*,clamp_discarded=False,discard_before=False,minimum_edit_version=0):
    """Research metadata preparer using the shared bounded relocation writer."""
    sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
    from drive_downloader.media_mp4 import inspect_movie,_Reader
    from drive_downloader.media_mp4_plan import plan_window
    from drive_downloader.media_mp4_boundary import transform_boundary
    from drive_downloader.media_mp4_tables import rescale_sample_table,rescale_composition_shift,rewrite_timing_header,rewrite_edit_list,serialize_edit_list
    from drive_downloader.media_mp4_relocate import inspect_relocation_source,relocate_movie
    from drive_downloader.media_mp4_layout import KINDS,validate_sample_layout
    from drive_downloader.media_mp4_descriptions import inspect_local_descriptions
    from drive_downloader.media_mp4_avc import inspect_avc_configuration
    from drive_downloader.media_mp4_esds import inspect_es_configuration
    from drive_downloader.media_mp4_decode import verify_mp4_decode
    from drive_downloader.media_mp4_composition import composition_bounds
    from drive_downloader.media_merge import MergeBackend
    import shutil
    fd=os.open(source,os.O_RDONLY)
    box_replacements={};box_appendices={};edits=[];layouts=[]
    try:
        backend=MergeBackend(Path(shutil.which('ffmpeg')),Path(shutil.which('ffprobe')))
        source_decode=verify_mp4_decode(backend,fd)
        relocation_source=inspect_relocation_source(fd)
        movie=inspect_movie(fd);plan=plan_window(movie,start,end)
        reader=_Reader(fd,30,None)
        top=tuple(reader.boxes(0,reader.size,top=True))
        children=reader.children(reader.one(top,b'moov'))
        def payload(box):return reader.read(box.payload,box.end-box.payload)
        def replace_box(box,data):
            box_replacements[box.start]=data
        mvhd=reader.one(children,b'mvhd')
        replace_box(mvhd,rewrite_timing_header(b'mvhd',payload(mvhd),duration=plan.duration,timescale=plan.movie_timescale))
        track_boxes=[b for b in children if b.kind==b'trak']
        for box,track,planned in zip(track_boxes,movie.tracks,plan.tracks):
            if len(track.edits)>1 or len(planned.edits)!=1:
                raise ValueError('research editor requires one continuous visible edit per track')
            new_edit=planned.edits[0]
            if (new_edit.rate!=1 or new_edit.media_time<0 or
                    any(edit.rate!=1 or edit.media_time.value<0 for edit in track.edits)):
                raise ValueError('research editor requires a nonempty unit-rate edit')
            original_media_time=track.edits[0].media_time.value if track.edits else 0
            original_duration=track.edits[0].duration.value if track.edits else track.movie_duration.value
            elements=reader.children(box);tkhd=reader.one(elements,b'tkhd')
            replace_box(tkhd,rewrite_timing_header(b'tkhd',payload(tkhd),duration=planned.movie_duration))
            media=reader.children(reader.one(elements,b'mdia'));mdhd=reader.one(media,b'mdhd')
            replace_box(mdhd,rewrite_timing_header(b'mdhd',payload(mdhd),duration=planned.media_duration,timescale=planned.timescale))
            edts=reader.one(elements,b'edts',optional=True)
            if edts is None:
                edit_payload=serialize_edit_list(planned.edits,minimum_version=minimum_edit_version)
                elst_bytes=struct.pack('>I4s',8+len(edit_payload),b'elst')+edit_payload
                box_appendices[box.start]=struct.pack('>I4s',8+len(elst_bytes),b'edts')+elst_bytes
            else:
                elst=reader.one(reader.children(edts),b'elst')
                edit_payload=rewrite_edit_list(payload(elst),planned.edits,minimum_version=minimum_edit_version)
                replace_box(elst,edit_payload)
            minf=reader.children(reader.one(media,b'minf'))
            sample_table=reader.one(minf,b'stbl');stbl=reader.children(sample_table)
            selected=[entry for entry in stbl if entry.kind in KINDS]
            assert len({entry.kind for entry in selected})==len(selected),'Duplicate sample table'
            original_tables={entry.kind:payload(entry) for entry in selected}
            original_composition=composition_bounds(original_tables[b'stts'],original_tables.get(b'ctts'))
            if clamp_discarded and any(entry.kind==b'cslg' for entry in stbl):
                raise ValueError('research cslg rewrite requires explicit presentation-end and codec buffer-shift policy')
            handler=reader.one(media,b'hdlr');handler_kind=reader.field(handler,8,4).value.to_bytes(4,'big')
            dref=reader.one(reader.children(reader.one(minf,b'dinf')),b'dref')
            stsd_payload=payload(reader.one(stbl,b'stsd'))
            descriptions=inspect_local_descriptions(stsd_payload,payload(dref),handler_kind)
            avc_configurations=[];es_configurations=[]
            for description in descriptions.entries:
                if description.entry.kind in (b'avc1',b'avc3'):
                    configs=[child for child in description.extensions if child.kind==b'avcC']
                    assert len(configs)==1, 'AVC entry must contain one configuration record'
                    config=configs[0]
                    framed=inspect_avc_configuration(stsd_payload[config.payload:config.end])
                    avc_configurations.append({'sha256':framed.sha256,
                        'nal_length_bytes':framed.nal_length_bytes,
                        'sps_count':len(framed.sequence_parameters),
                        'pps_count':len(framed.picture_parameters),
                        'parameter_set_syntax_validated':False})
                if description.entry.kind==b'mp4a':
                    configs=[child for child in description.extensions if child.kind==b'esds']
                    assert len(configs)==1, 'MPEG-4 audio entry must contain one ES descriptor'
                    config=configs[0]
                    framed=inspect_es_configuration(stsd_payload[config.payload:config.end])
                    es_configurations.append({'sha256':framed.sha256,
                        'object_type':framed.object_type,'stream_type':framed.stream_type,
                        'depends_on_es_id':framed.depends_on_es_id,'ocr_es_id':framed.ocr_es_id,
                        'decoder_specific_bytes':None if framed.decoder_specific is None else
                            framed.decoder_specific[1]-framed.decoder_specific[0],
                        'decoder_specific_syntax_validated':False})
            description_count=len(descriptions.entries)
            media_ranges=tuple((entry.payload,entry.end) for entry in movie.media_boxes)
            original_layout=validate_sample_layout(original_tables,media_ranges,
                description_count=description_count,expected_duration=track.media_duration.value)
            output_duration=planned.media_duration;added_ctts=None
            for entry in stbl:
                if entry.kind in (b'stts',b'ctts'):
                    replace_box(entry,rescale_sample_table(entry.kind,payload(entry),planned.scale_factor))
                elif entry.kind==b'cslg':
                    replace_box(entry,rescale_composition_shift(payload(entry),planned.scale_factor))
            if clamp_discarded and handler_kind==b'vide':
                # Research-only sample timeline: preserve decode order and coded
                # bytes, expose the initial intersecting frame, and put hidden
                # post-window presentation timestamps at the excluded endpoint.
                stts=reader.one(stbl,b'stts');ctts=reader.one(stbl,b'ctts',optional=True)
                timing=box_replacements[stts.start]
                composition=None if ctts is None else box_replacements[ctts.start]
                first=new_edit.media_time;last=first+int((end-start)*planned.timescale)
                assert (end-start)*planned.timescale==last-first
                if not discard_before:
                    raise ValueError('endpoint-clamp experiment superseded by bounded boundary transform')
                terminal=(original_media_time*planned.scale_factor+
                          Fraction(original_duration*planned.timescale,movie.timescale.value))
                assert terminal.denominator==1
                boundary=transform_boundary(timing,composition,first,last,presentation_end=int(terminal))
                if ctts is None:
                    box_appendices[sample_table.start]=struct.pack('>I4s',8+len(boundary.ctts),b'ctts')+boundary.ctts
                    added_ctts=boundary.ctts
                else:replace_box(ctts,boundary.ctts)
                replace_box(stts,boundary.stts)
                replace_box(mdhd,rewrite_timing_header(b'mdhd',payload(mdhd),duration=boundary.media_duration,timescale=planned.timescale))
                output_duration=boundary.media_duration
            output_tables={entry.kind:box_replacements.get(entry.start,original_tables[entry.kind]) for entry in selected}
            if added_ctts is not None:output_tables[b'ctts']=added_ctts
            output_layout=validate_sample_layout(output_tables,media_ranges,
                description_count=description_count,expected_duration=output_duration)
            output_composition=composition_bounds(output_tables[b'stts'],output_tables.get(b'ctts'))
            assert original_layout.packed_ranges==output_layout.packed_ranges
            layouts.append({'track_id':track.track_id,'samples':output_layout.samples,'chunks':output_layout.chunks,
                'media_bytes':output_layout.media_bytes,'overlapping_chunks':output_layout.overlapping_chunks,
                'original_tables_sha256':original_layout.tables_sha256,'output_tables_sha256':output_layout.tables_sha256,
                'sample_ranges_retained':True,'description_count':description_count,
                'composition_bounds':{'source':vars(original_composition),'output':vars(output_composition)},
                'local_reference_count':descriptions.data_reference_count,
                'formats':[description.entry.kind.decode('ascii',errors='replace') for description in descriptions.entries],
                'description_extensions':[[child.kind.decode('ascii',errors='replace') for child in description.extensions]
                                          for description in descriptions.entries],
                'stsd_sha256':descriptions.stsd_sha256,'dref_sha256':descriptions.dref_sha256,
                'avc_configuration_framing':avc_configurations,
                'es_configuration_framing':es_configurations,
                'codec_payloads_validated':False})
            edits.append({'timescale':planned.timescale,'scale_factor':planned.scale_factor,
                          'original_media_time':original_media_time,'implicit_source_edit':not bool(track.edits),'new_media_time':new_edit.media_time,
                          'edit_list_version':edit_payload[0]})
        reader.unchanged()
        containers={b'moov',b'trak',b'edts',b'mdia',b'minf',b'stbl'}
        def rebuild(box):
            assert box.kind!=b'uuid', 'UUID metadata not supported in this owned fixture editor'
            if box.start in box_replacements:body=box_replacements[box.start]
            elif box.kind in containers:body=b''.join(rebuild(child) for child in reader.children(box))+box_appendices.get(box.start,b'')
            else:
                body=reader.read(box.payload,box.end-box.payload)
            assert len(body)<8*1024*1024
            return struct.pack('>I4s',8+len(body),box.kind)+body
        moov=reader.one(top,b'moov');replacement=rebuild(moov)
        reader.unchanged()
        output_fd=os.open(output,os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            receipt=relocate_movie(fd,output_fd,relocation_source,replacement,
                                   max_output_bytes=relocation_source.identity[2]+len(replacement))
        finally:os.close(output_fd)
        readback_fd=os.open(output,os.O_RDONLY|os.O_NOFOLLOW)
        try:output_decode=verify_mp4_decode(backend,readback_fd)
        finally:os.close(readback_fd)
        return {'source_decode':source_decode,'output_decode':output_decode,'edits':edits,'all_media_bytes_retained':True,'metadata_bytes_read':movie.bytes_read,
                'movie_timescale':plan.movie_timescale,'tables_transformed':True,
                'clamp_discarded_presentation':clamp_discarded,'discard_before':discard_before,
                'boundary_sample_durations_clipped':clamp_discarded,'moov_relocated':True,
                'relocation_receipt':receipt,'sample_layouts':layouts}
    except (ValueError,OverflowError) as error:
        return {'skipped':str(error)}
    finally:os.close(fd)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--work-dir',type=Path,required=True)
    parser.add_argument('--start',default='0.37')
    parser.add_argument('--end',default='2.43')
    parser.add_argument('--clamp-discarded',action='store_true')
    parser.add_argument('--discard-before',action='store_true')
    args=parser.parse_args()
    global START,END
    START,END=Fraction(args.start),Fraction(args.end)
    assert 0<=START<END<=SECONDS
    args.work_dir.mkdir(parents=True,exist_ok=True)
    result={'scope':'Decoded-content research; no production cut enabled',
            'ffmpeg':run(['ffmpeg','-version']).decode().splitlines()[0],
            'window':{'start':[START.numerator,START.denominator],'end':[END.numerator,END.denominator]},
            'video_semantics':'Report both half-open frame-interval intersections and PTS-inside subsets; neither is silently adopted as product policy.',
            'audio_semantics':'Compare decoded PCM with the exact source sample slice; report length and error separately.',
            'sources':['https://www.ffmpeg.org/ffmpeg.html','https://www.ffmpeg.org/ffmpeg-formats.html'],
            'cases':{}}
    with tempfile.TemporaryDirectory(prefix='cut-decode-',dir=args.work_dir) as temporary:
        root=Path(temporary);source=root/'source.mp4'
        create=['ffmpeg','-v','error','-f','lavfi','-i',f'testsrc2=size={WIDTH}x{HEIGHT}:rate={RATE}:duration={SECONDS},noise=alls=12:allf=t:all_seed=1234',
                '-f','lavfi','-i',f'anoisesrc=color=pink:sample_rate={SAMPLE_RATE}:duration={SECONDS}:seed=1234',
                '-c:v','libx264','-preset','ultrafast','-g','30','-keyint_min','30','-sc_threshold','0','-bf','3',
                '-c:a','aac','-b:a','96k','-shortest',str(source)]
        run(create);result['fixture_command']=create[:-1]+['SOURCE.mp4']
        source_video=hashes(decode(source,'v'));assert len(source_video)==RATE*SECONDS
        assert len(set(source_video))==len(source_video),'Fixture needs unique decoded frames'
        source_audio=decode(source,'a')
        start_sample=int(START*SAMPLE_RATE);end_sample=int(END*SAMPLE_RATE)
        assert Fraction(start_sample,SAMPLE_RATE)==START and Fraction(end_sample,SAMPLE_RATE)==END
        expected_audio=source_audio[start_sample*4:end_sample*4]
        intersects=[i for i in range(len(source_video)) if Fraction(i,RATE)<END and Fraction(i+1,RATE)>START]
        pts_inside=[i for i in range(len(source_video)) if START<=Fraction(i,RATE)<END]
        result['expected']={'intersecting_frame_indices':intersects,'pts_inside_frame_indices':pts_inside,
                            'audio_start_sample':start_sample,'audio_end_sample':end_sample,
                            'audio_samples':len(expected_audio)//4}
        index={value:i for i,value in enumerate(source_video)}
        cases={'copy_control':(['-i',str(source)],['-c','copy'],'.mp4'),
               'output_seek_mp4':(['-i',str(source),'-ss',args.start,'-t',str(float(END-START))],['-c','copy','-use_editlist','1'],'.mp4'),
               'input_seek_mp4':(['-ss',args.start,'-i',str(source),'-t',str(float(END-START))],['-c','copy','-use_editlist','1'],'.mp4'),
               'output_seek_mkv':(['-i',str(source),'-ss',args.start,'-t',str(float(END-START))],['-c','copy'],'.mkv')}
        cases['metadata_editlist']=([],[],'.mp4')
        for name,(inputs,options,suffix) in cases.items():
            output=root/(name+suffix)
            command=['ffmpeg','-v','error',*inputs,'-map','0',*options,str(output)]
            edit=None
            if name=='metadata_editlist':
                edit=edit_fixture_window(source,output,START,END,clamp_discarded=args.clamp_discarded,discard_before=args.discard_before)
                if 'skipped' in edit:
                    result['cases'][name]=edit
                    continue
                command=['research-only-v0-elst-edit']
            else:run(command)
            try:
                video=hashes(decode(output,'v'));audio=decode(output,'a')
            except subprocess.CalledProcessError as error:
                if name=='copy_control':raise
                result['cases'][name]={'decode_failed':True,'exit_code':error.returncode,
                    'diagnostic':error.stderr.decode(errors='replace')[:1024].replace(str(root),'FIXTURE')}
                continue
            actual=[index.get(value) for value in video]
            expected_indices=list(range(len(source_video))) if name=='copy_control' else intersects
            target_audio=source_audio if name=='copy_control' else expected_audio
            left=array('f');left.frombytes(audio);right=array('f');right.frombytes(target_audio)
            # Length is checked independently: zip must not hide missing/excess samples.
            overlap=min(len(left),len(right));error=sum((left[i]-right[i])**2 for i in range(overlap))
            record={'command':[arg.replace(str(root),'FIXTURE') for arg in command],
                    'decoded_frame_indices':actual,'unmatched_frames':actual.count(None),
                    'missing_intersecting_frames':sorted(set(expected_indices)-set(actual)),
                    'extra_frames':sorted(x for x in set(actual)-set(expected_indices) if x is not None),
                    'exact_frame_sequence':actual==expected_indices,
                    'exact_pts_inside_sequence':actual==(expected_indices if name=='copy_control' else pts_inside),
                    'audio_samples':len(left),'expected_audio_samples':len(right),
                    'exact_audio_length':len(left)==len(right),'pcm_bytes_equal':audio==target_audio,
                    'audio_rmse_at_requested_offset':(error/overlap)**.5 if overlap else None}
            record['expected_pcm_is_exact_prefix']=audio[:len(target_audio)]==target_audio
            record['container_timing']=json.loads(run(['ffprobe','-v','error','-show_entries',
                'stream=codec_type,time_base,start_time,duration,has_b_frames:format=start_time,duration',
                '-of','json',str(output)]))
            if name!='copy_control':
                record['explicit_visible_duration_pcm_equal']=decode(output,'a',END-START)==target_audio
            if edit:record['metadata_edit']=edit
            if name=='copy_control':
                assert record['exact_frame_sequence'] and record['pcm_bytes_equal'],'Decode oracle control failed'
            result['cases'][name]=record
    result['temporary_media_removed']=not root.exists()
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({name:{key:case.get(key) for key in ('skipped','decode_failed','exact_frame_sequence','missing_intersecting_frames','extra_frames','audio_samples','expected_audio_samples','pcm_bytes_equal')} for name,case in result['cases'].items()}))


if __name__=='__main__':main()
