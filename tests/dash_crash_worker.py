"""Owned child fixture: stop after the real writer has fsynced a checkpoint."""
import json
from pathlib import Path
import sys
import time

from drive_downloader.engine import Engine
from drive_downloader.http_transport import PinnedHTTPClient
from tests.test_media_dash_writer import make_loaded


def main():
    request=json.loads(sys.stdin.readline())
    engine=Engine(Path(request['root'])/'jobs.db')
    job=engine.get(request['job_id'])
    file=engine.db.rows('SELECT * FROM files WHERE id=?',(request['file_id'],))[0]
    transport=PinnedHTTPClient(allow_private=True,allowed_ports=(request['port'],))
    class Client:
        def open(self,url,headers=None):
            response=transport.open(url.replace('http://127.0.0.1/',f"http://127.0.0.1:{request['port']}/"),headers=headers)
            response.url=url
            original=response.iter_content
            def chunks(chunk_size=8192):
                for n,chunk in enumerate(original(128)):
                    if n==0:
                        # Let the production writer's one-second checkpoint interval elapse.
                        time.sleep(1.1)
                    if n==(2 if request.get('tail') else 1):
                        row=engine.db.rows('SELECT bytes FROM media_segments')[0]
                        assert row['bytes']==128
                        print(json.dumps({'checkpoint':row['bytes']}),flush=True)
                        sys.stdin.read(1)  # Parent owns this pipe and kills this exact child.
                        raise AssertionError('Fixture must be killed')
                    yield chunk
            response.iter_content=chunks
            return response
    engine.db.execute("UPDATE jobs SET state='running' WHERE id=?",(job['id'],))
    engine.active[file['id']]={}
    engine._download_dash_track(job,file,make_loaded(request['payload_size'],'"v1"'),'video',Client())
    raise AssertionError('Fixture completed before kill')

if __name__=='__main__':main()
