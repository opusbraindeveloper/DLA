"""Conservative codec metadata from already-fetched HLS master declarations.

Never authorizes URLs, fetches resources, or replaces known extractor metadata.
A missing/ambiguous declaration remains unknown; no codec is inferred from a
filename, format ID, container, or absence of the opposite media type.
"""
import re
from .media_hls import _attributes, _quoted, _url, HLSPlanError

_AUDIO=re.compile(r'(?:mp4a(?:\.[0-9a-fA-F]+){1,2}|ac-3|ec-3|opus|flac|alac)\Z')
_VIDEO=re.compile(r'(?:avc[13]|hev1|hvc1|av01|vp09)(?:\.[A-Za-z0-9]+)+\Z')


def declared_audio_codecs(body,base):
    """Return absolute rendition URL -> set(codec or None), bounded by transport."""
    if not isinstance(body,bytes) or len(body)>2*1024*1024:return {}
    try:
        lines=body.decode('utf-8-sig').splitlines()
        if not lines or lines[0].strip()!='#EXTM3U' or len(lines)>20000:return {}
        groups={};renditions=[]
        for line in lines:
            if len(line)>16384:return {}
            line=line.strip()
            if line.startswith('#EXT-X-MEDIA:'):
                attrs=_attributes(line.partition(':')[2])
                if attrs.get('TYPE')=='AUDIO' and 'URI' in attrs:
                    renditions.append((_quoted(attrs['GROUP-ID']),_url(base,_quoted(attrs['URI']))))
            elif line.startswith('#EXT-X-STREAM-INF:'):
                attrs=_attributes(line.partition(':')[2])
                if 'AUDIO' not in attrs:continue
                group=_quoted(attrs['AUDIO'])
                codecs=_quoted(attrs['CODECS']).split(',') if 'CODECS' in attrs else []
                audio=[codec for codec in codecs if _AUDIO.fullmatch(codec)]
                codec=(audio[0] if len(audio)==1 and all(_AUDIO.fullmatch(c) or _VIDEO.fullmatch(c) for c in codecs) else None)
                groups.setdefault(group,set()).add(codec)
        result={}
        for group,url in renditions:
            result.setdefault(url,set()).update(groups.get(group,{None}))
        return result
    except (UnicodeError,KeyError,HLSPlanError,ValueError):
        return {}


def remember_audio_codecs(hints,aliases,body,response_url,requested_url):
    """Replace hints for a response and its redirect alias; never retain stale hints."""
    declared=declared_audio_codecs(body,response_url)
    # Invalidate the whole known redirect family, including a later request
    # made directly to a prior target. Sets are shared, bounded by request count.
    family={response_url,requested_url}
    family.update(aliases.get(response_url,set()))
    family.update(aliases.get(requested_url,set()))
    for url in family:aliases[url]=family
    for key in tuple(hints):
        if key[0] in family:del hints[key]
    for manifest in {response_url,requested_url}:
        for rendition,codecs in declared.items():
            hints[(manifest,rendition)]=set(codecs)


def apply_audio_codecs(info,hints):
    """Fill only unknown audio codecs of explicitly audio-only HLS format rows."""
    if not isinstance(info,dict) or not isinstance(info.get('formats'),list):return
    for row in info['formats']:
        if (not isinstance(row,dict) or row.get('protocol') not in ('m3u8','m3u8_native')
                or row.get('vcodec')!='none' or row.get('acodec') is not None):continue
        manifest,url=row.get('manifest_url'),row.get('url')
        if not isinstance(manifest,str) or not isinstance(url,str):continue
        codecs=hints.get((manifest,url),set())
        if len(codecs)==1 and None not in codecs:row['acodec']=next(iter(codecs))
