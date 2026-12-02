from dataclasses import replace
from fractions import Fraction
import hashlib
import os
import json
import shutil
import subprocess
from urllib.parse import urlsplit
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from drive_downloader.media_dash import DASHPlan,DASHSegment,DASHResource,DASHPlanError
from drive_downloader.media_dash_timeline import TimelineSegment
from drive_downloader.media_dash_assembly import DASHAssemblyGroup,split_dash_groups,stage_dash_group
from drive_downloader.media_dash_final import _packet_receipt
from drive_downloader.media_process import WorkerError


def segment(number,start,end,visible_start=None,visible_end=None,init=None):
    start,end=Fraction(start),Fraction(end)
    scale=(end-start).denominator
    timing=TimelineSegment(number,number,((end-start)*scale).numerator,scale,start,end,
        start if visible_start is None else Fraction(visible_start),end if visible_end is None else Fraction(visible_end))
    return DASHSegment(timing,DASHResource(f'https://cdn.example/{number}?SECRET'),init)


class DASHAssemblyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.fds=[];self.addCleanup(lambda:[os.close(fd) for fd in self.fds])
        self.output=os.open(self.root/'output',os.O_CREAT|os.O_RDWR,0o600);self.fds.append(self.output)
    def descriptors(self,resources):
        result={}
        for n,resource in enumerate(dict.fromkeys(resources)):
            path=self.root/f'input-{n}';body=f'bytes-{n};'.encode();path.write_bytes(body)
            fd=os.open(path,os.O_RDONLY);self.fds.append(fd)
            result[resource]=(fd,hashlib.sha256(body).hexdigest())
        return result

    def test_nominal_packet_proof_rejects_gaps_and_overlaps_with_valid_outer_bounds(self):
        resource = DASHResource('https://cdn.example/input')
        fd, _ = self.descriptors([resource])[resource]

        def probe(positions):
            def run_worker(argv, _, **options):
                if '-show_packets' not in argv:
                    return json.dumps({'format': {'format_name': 'mov,mp4,m4a,3gp,3g2,mj2'},
                                       'streams': [{'index': 0, 'codec_type': 'video', 'time_base': '1/1'}]}).encode()
                lines = [f'stream_index=0|pts={pts}|dts={ordinal}|duration={duration}|data_hash=SHA256:{"0"*64}\n'
                         for ordinal, (pts, duration) in enumerate(positions)]
                options['stdout_handler'](''.join(lines).encode())

            with patch('drive_downloader.media_dash_final.run_worker', side_effect=run_worker):
                return _packet_receipt(type('Backend', (), {'ffprobe': 'ffprobe'})(), fd, 3, None,
                                       hashlib.sha256(), hashlib.sha256(), Fraction(0), Fraction(4),
                                       verify_coverage=True)

        self.assertEqual(probe([(0, 1), (2, 1), (1, 1), (3, 1)]).packets, 4)
        for positions in ([(0, 1), (2, 2)], [(0, 2), (1, 1), (2, 2)]):
            with self.subTest(positions=positions), self.assertRaisesRegex(
                    DASHPlanError, 'dash_final_schedule_packet_mismatch'):
                probe(positions)

    def test_exact_outer_clipping_and_raw_stage_sequence(self):
        init=DASHResource('https://cdn.example/init?SECRET')
        a=segment(1,0,Fraction(1,3),visible_start=Fraction(1,9),init=init)
        b=segment(2,Fraction(1,3),Fraction(2,3),visible_end=Fraction(1,2),init=init)
        groups=split_dash_groups((DASHPlan((0,0,0),(a,b)),))
        self.assertEqual(len(groups),1);g=groups[0]
        self.assertEqual(g.trim_start,Fraction(1,9));self.assertEqual(g.trim_end,Fraction(1,6))
        self.assertTrue(g.requires_clipping)
        descriptors=self.descriptors([init,a.resource,b.resource])
        result=stage_dash_group(g,descriptors,self.output,max_bytes=100)
        self.assertEqual(os.pread(self.output,100,0),b'bytes-0;bytes-1;bytes-2;')
        self.assertEqual(result['bytes'],24)
        self.assertEqual(g.visible_end,Fraction(1,2))  # Staging does not claim to apply this cut.

    def test_period_init_gap_overlap_and_visible_gap_split(self):
        a=segment(1,0,1);b=segment(2,1,2)
        cases=[replace(b,initialization=DASHResource('https://cdn.example/new-init')),
               segment(2,2,3),segment(2,Fraction(1,2),Fraction(3,2)),segment(2,1,2,visible_start=Fraction(3,2))]
        for next_segment in cases:
            with self.subTest(segment=next_segment):
                self.assertEqual(len(split_dash_groups((DASHPlan((0,0,0),(a,next_segment)),))),2)
        plans=(DASHPlan((0,0,0),(a,)),DASHPlan((1,0,0),(b,)))
        self.assertEqual([g.plan.representation_key for g in split_dash_groups(plans)],[(0,0,0),(1,0,0)])

    def test_program_metadata_and_nonempty_service_extension(self):
        from drive_downloader.media_dash import parse_mpd
        from tests.test_media_dash import mpd,BASE
        # Insert common metadata without touching addressing or remote resources.
        original=mpd()
        body=original.replace(b'<Period',b'<ProgramInformation moreInformationURL="https://metadata.example/"><Title>Title</Title></ProgramInformation><ServiceDescription id="0"/><Period',1)
        self.assertEqual(len(parse_mpd(body,BASE).representations),len(parse_mpd(original,BASE).representations))
        unsupported=body.replace(b'<ServiceDescription id="0"/>',b'<ServiceDescription id="0"><Latency target="1000"/></ServiceDescription>')
        with self.assertRaisesRegex(DASHPlanError,'dash_feature_pending'):parse_mpd(unsupported,BASE)

    def test_repeated_resources_remain_ordered(self):
        a=segment(1,0,1);b=replace(segment(2,1,2),resource=a.resource)
        group=split_dash_groups((DASHPlan((0,0,0),(a,b)),))[0]
        stage_dash_group(group,self.descriptors([a.resource]),self.output,max_bytes=100)
        self.assertEqual(os.pread(self.output,100,0),b'bytes-0;bytes-0;')

    def test_changed_hash_clears_unpublished_output(self):
        a=segment(1,0,1);group=split_dash_groups((DASHPlan((0,0,0),(a,)),))[0]
        descriptors=self.descriptors([a.resource]);fd,_=descriptors[a.resource]
        descriptors[a.resource]=(fd,'0'*64)
        with self.assertRaisesRegex(DASHPlanError,'dash_assembly_resource_changed'):
            stage_dash_group(group,descriptors,self.output,max_bytes=100)
        self.assertEqual(os.fstat(self.output).st_size,0)

    def test_limits_cancellation_and_invalid_group_do_not_write(self):
        a=segment(1,0,1);group=split_dash_groups((DASHPlan((0,0,0),(a,)),))[0]
        descriptors=self.descriptors([a.resource]);cancel=threading.Event();cancel.set()
        with self.assertRaises(WorkerError):stage_dash_group(group,descriptors,self.output,max_bytes=100,cancel_event=cancel)
        with self.assertRaises(DASHPlanError):stage_dash_group(group,descriptors,self.output,max_bytes=1)
        forged=DASHAssemblyGroup(DASHPlan((0,0,0),(a,segment(2,2,3))))
        with self.assertRaisesRegex(DASHPlanError,'invalid_group'):stage_dash_group(forged,descriptors,self.output,max_bytes=100)
        self.assertEqual(os.fstat(self.output).st_size,0)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'Local FFmpeg dependency absent')
class DASHRealAssemblyTests(unittest.TestCase):
    def test_generated_dash_manifest_to_staged_fragments_preserves_frames(self):
        from drive_downloader.media_dash import parse_mpd,plan_representation
        from drive_downloader.media_merge import MergeBackend,remux_track
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i',
                'color=c=blue:s=32x24:r=4','-t','4','-c:v','libx264','-g','4',
                '-f','dash','-seg_duration','1',str(root/'manifest.mpd')],check=True,capture_output=True,timeout=20)
            manifest=parse_mpd((root/'manifest.mpd').read_bytes(),'https://fixture.example/manifest.mpd')
            plan=plan_representation(manifest.representations[0])
            groups=split_dash_groups((plan,));self.assertEqual(len(groups),1)
            self.assertFalse(groups[0].requires_clipping)
            fds=[]
            try:
                descriptors={}
                for segment in plan.segments:
                    for resource in (segment.initialization,segment.resource):
                        if resource is None or resource in descriptors:continue
                        path=root/Path(urlsplit(resource.url).path).name
                        fd=os.open(path,os.O_RDONLY);fds.append(fd)
                        descriptors[resource]=(fd,hashlib.sha256(path.read_bytes()).hexdigest())
                output=os.open(root/'stage',os.O_CREAT|os.O_RDWR,0o600);fds.append(output)
                stage_dash_group(groups[0],descriptors,output,max_bytes=1024*1024)
                source=os.open(root/'stage',os.O_RDONLY);fds.append(source)
                final=os.open(root/'result.mkv',os.O_CREAT|os.O_RDWR,0o600);fds.append(final)
                receipt=remux_track(MergeBackend(Path(shutil.which('ffmpeg')),Path(shutil.which('ffprobe'))),
                    source,final,max_output_bytes=1024*1024)
                self.assertFalse(receipt['transcoded'])
                result=json.loads(subprocess.check_output(['ffprobe','-v','error','-count_frames',
                    '-show_entries','stream=nb_read_frames','-of','json',str(root/'result.mkv')]))
                self.assertEqual(result['streams'][0]['nb_read_frames'],'16')
            finally:
                for fd in fds:os.close(fd)
