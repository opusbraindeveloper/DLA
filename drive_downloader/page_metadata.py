"""Extract declared media references from inert page data."""
import json


MEDIA_OBJECTS = {'ImageObject': 'image', 'VideoObject': 'video',
                 'AudioObject': 'audio', 'MediaObject': 'file'}
MEDIA_PROPERTIES = {'image': 'image', 'imageUrl': 'image', 'thumbnailUrl': 'image', 'posterUrl': 'image',
                    'videoUrl': 'video', 'audioUrl': 'audio', 'embedUrl': 'embed'}


def _media_type(types):
    if isinstance(types, str):
        types = [types]
    if not isinstance(types, list):
        return None
    for name, kind in MEDIA_OBJECTS.items():
        if any(value in (name, f'https://schema.org/{name}', f'http://schema.org/{name}', f'schema:{name}')
               for value in types):
            return kind
    return None


def _urls(value):
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict):
            item = item.get('@id')
        if isinstance(item, str):
            yield item


def script_asset_refs(tag):
    mime = str(tag.get('type', '')).partition(';')[0].strip().lower()
    if mime not in ('application/ld+json', 'application/json') or not tag.string:
        return
    try:
        root = json.loads(tag.string)
    except (ValueError, RecursionError):
        return
    pending = [root]
    structured = mime == 'application/ld+json'
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(reversed(node))
        elif isinstance(node, dict):
            kind = _media_type(node.get('@type')) if structured else None
            for key, value in node.items():
                if key in MEDIA_PROPERTIES:
                    for reference in _urls(value):
                        yield reference, MEDIA_PROPERTIES[key]
                elif key == 'contentUrl' or (key in ('downloadUrl', 'src', 'url') and (kind or not structured)):
                    for reference in _urls(value):
                        yield reference, kind if key == 'contentUrl' else None
            pending.extend(reversed(list(node.values())))


def microdata_asset_refs(tag):
    fields = str(tag.get('itemprop', '')).split()
    reference = tag.get('content') or tag.get('href') or tag.get('src')
    if not fields or not reference:
        return
    for field in fields:
        if field in MEDIA_PROPERTIES:
            yield reference, MEDIA_PROPERTIES[field]
        elif field == 'contentUrl':
            scope = tag.find_parent(attrs={'itemscope': True})
            if scope is not None:
                if kind := _media_type(str(scope.get('itemtype', '')).split()):
                    yield reference, kind
