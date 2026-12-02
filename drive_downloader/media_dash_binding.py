"""DASH provenance for the exact pinned extractor.

Two hash-checked functions receive observation callbacks in a disposable worker.
Single-period static representations retain their own observed XML identity.
Multi-period format grouping keeps the pinned extractor's original semantics.
"""
import ast
from dataclasses import dataclass, field
import hashlib
import textwrap
import xml.etree.ElementTree as ET

from .http_transport import validate_url
from .media_catalog import MediaCatalogError
from .media_dash import DASHPlanError, dash_tree_digest, parse_mpd_tree

NS = '{urn:mpeg:dash:schema:mpd:2011}'
FIELD = '_dla_dash_origins'
METHOD_HASHES = {
    '_parse_mpd_periods': '3412ef13bf1ac2a0734fe68207d0261962295090321545d6b49b157274cdcc76',
    '_merge_mpd_periods': '0ec4d98472dc677ef0e8f2720d9403b59460f225894b99b750e0f0c69c70bae4',
}


@dataclass(frozen=True)
class DASHOrigin:
    manifest_url: str = field(repr=False)
    key: tuple[int, int, int]
    period_id: str | None = field(repr=False)
    adaptation_id: str | None = field(repr=False)
    representation_id: str | None = field(repr=False)
    # Digest of canonical parser tree, NOT the original HTTP response bytes.
    tree_sha256: str


def _error(code='media_dash_backend_mismatch'):
    raise MediaCatalogError(code)


class _Observe(ast.NodeTransformer):
    def __init__(self, method):
        self.method, self.count, self.key_count = method, 0, 0

    def visit_Assign(self, node):
        if (self.method == '_merge_mpd_periods' and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == 'format_key'):
            self.key_count += 1
            key = ast.parse('format_key = __dla_key(format_key, f)').body[0]
            return [node, ast.copy_location(key, node)]
        return self.generic_visit(node)

    def visit_Expr(self, node):
        if (self.method == '_parse_mpd_periods' and
                ast.unparse(node) == "period_entry['formats'].append(f)"):
            self.count += 1
            callback = ast.parse('__dla_observe(f, mpd_doc, mpd_url, period_idx, adaptation_set, representation)').body[0]
            return [ast.copy_location(callback, node), node]
        return self.generic_visit(node)

    def visit_For(self, node):
        node = self.generic_visit(node)
        if (self.method == '_merge_mpd_periods' and isinstance(node.target, ast.Name)
                and node.target.id == 'f' and ast.unparse(node.iter) == "period['formats']"):
            self.count += 1
            callback = ast.parse('__dla_observe(formats[format_key], f)').body[0]
            node.body.append(ast.copy_location(callback, node.body[-1]))
        return node


def _compile(original, source, callback, *, merge_key=None):
    method = original.__name__
    if method not in METHOD_HASHES or hashlib.sha256(source.encode()).hexdigest() != METHOD_HASHES[method]:
        _error()
    tree = ast.parse(source)
    transformer = _Observe(method)
    tree = transformer.visit(tree)
    if transformer.count != 1 or transformer.key_count != int(merge_key is not None):
        _error()
    ast.fix_missing_locations(tree)
    namespace = dict(original.__globals__)
    namespace['__dla_observe'] = callback
    namespace['__dla_key'] = merge_key
    exec(compile(tree, '<dla-pinned-dash-observer>', 'exec'), namespace)
    return namespace[method]


class DASHCapture:
    """Bounded sidecar; raw rows remain alive to prevent Python id reuse."""
    def __init__(self):
        self.trees = {}
        self.rows = {}
        self.groups = {}
        self.responses = {}
        self.aliases = {}

    def remember_response(self, requested_url, response_url, body, status=200):
        """Correlate actual owned responses; invalidate old redirect aliases."""
        requested_url, response_url = validate_url(requested_url), validate_url(response_url)
        family = {requested_url, response_url}
        family.update(self.aliases.get(requested_url, set()))
        family.update(self.aliases.get(response_url, set()))
        if len(set(self.aliases) | family) > 128:
            _error('media_dash_binding_limit')
        for url in family:
            self.aliases[url] = family
            self.responses.pop(url, None)
        if status != 200:
            return
        try:
            digest = dash_tree_digest(parse_mpd_tree(body))
        except DASHPlanError:
            return  # HTML, HLS, unsupported XML etc. never become MPD authority.
        for url in {requested_url, response_url}:
            self.responses[url] = (digest, response_url)

    def observe_row(self, row, root, url, period_index, adaptation, representation):
        if len(self.rows) >= 512:
            _error('media_dash_binding_limit')
        if root.tag != NS + 'MPD' or not isinstance(url, str):
            _error('media_dash_binding_unavailable')
        url = validate_url(url)
        response = self.responses.get(url)
        if response is None:
            _error('media_dash_binding_unavailable')
        tree_key = (id(root), url, response)
        if tree_key not in self.trees:
            body = ET.tostring(root, encoding='utf-8')
            if len(body) > 2 * 1024 * 1024:
                _error('media_dash_binding_limit')
            digest = dash_tree_digest(root)
            if digest != response[0]:
                _error('media_dash_binding_unavailable')
            nodes = {}
            periods = root.findall(NS + 'Period')
            for pi, period in enumerate(periods):
                if pi >= 128:
                    _error('media_dash_binding_limit')
                for ai, aset in enumerate(period.findall(NS + 'AdaptationSet')):
                    for ri, rep in enumerate(aset.findall(NS + 'Representation')):
                        if len(nodes) >= 512:
                            _error('media_dash_binding_limit')
                        origin = DASHOrigin(response[1], (pi, ai, ri), period.get('id'),
                                            aset.get('id'), rep.get('id'), digest)
                        nodes[id(rep)] = (aset, origin)
            single_static = len(periods) == 1 and root.get('type', 'static') == 'static'
            self.trees[tree_key] = (root, nodes, single_static)
        _, nodes, single_static = self.trees[tree_key]
        match = nodes.get(id(representation))
        if match is None or match[0] is not adaptation or match[1].key[0] != period_index:
            _error()
        self.rows[id(row)] = (row, match[1], single_static)

    def _row(self, row):
        entry = self.rows.get(id(row))
        if entry is None or entry[0] is not row:
            _error()
        return entry

    def merge_key(self, upstream_key, row):
        _, origin, single_static = self._row(row)
        return (upstream_key, origin.key if single_static else None)

    def observe_merge(self, retained, incoming):
        _, origin, _ = self._row(incoming)
        group = self.groups.setdefault(id(retained), [])
        if group and (group[-1].manifest_url != origin.manifest_url or
                      group[-1].tree_sha256 != origin.tree_sha256 or
                      group[-1].key[0] >= origin.key[0]):
            # A same-Period merge would silently collapse distinct choices.
            _error('media_dash_binding_ambiguous')
        group.append(origin)

    def attach(self, formats):
        for row in formats:
            origins = self.groups.get(id(row))
            if not origins:
                _error()
            row[FIELD] = tuple(origins)


def install_dash_capture(extractor_class, verified_common_source):
    """Install only after the caller has verified the entire backend wheel.

    Method hashes additionally bind the observation points to reviewed code.
    This is an in-memory adaptation; the installed wheel is never rewritten.
    """
    if not isinstance(verified_common_source, str) or len(verified_common_source) > 2 * 1024 * 1024:
        _error()
    module = ast.parse(verified_common_source)
    classes = [node for node in module.body if isinstance(node, ast.ClassDef) and node.name == 'InfoExtractor']
    if len(classes) != 1:
        _error()
    lines = verified_common_source.splitlines(keepends=True)
    snippets = {}
    for node in classes[0].body:
        if isinstance(node, ast.FunctionDef) and node.name in METHOD_HASHES:
            snippets[node.name] = textwrap.dedent(''.join(lines[node.lineno - 1:node.end_lineno]))
    if set(snippets) != set(METHOD_HASHES):
        _error()
    capture = DASHCapture()
    parser = _compile(extractor_class._parse_mpd_periods, snippets['_parse_mpd_periods'], capture.observe_row)
    merge = _compile(extractor_class._merge_mpd_periods, snippets['_merge_mpd_periods'],
                     capture.observe_merge, merge_key=capture.merge_key)

    def observed_merge(self, periods):
        result = merge(self, periods)
        capture.attach(result[0])
        return result

    extractor_class._parse_mpd_periods = parser
    extractor_class._merge_mpd_periods = observed_merge
    return capture


def classify_dash_rows(info):
    """Classify MPD-backed media accurately; this does not enable transfers."""
    for row in info.get('formats', ()):
        if FIELD in row and not (row.get('vcodec') == 'none' and row.get('acodec') == 'none'):
            origins = row[FIELD]
            if not isinstance(origins, tuple) or not origins or any(not isinstance(origin, DASHOrigin) for origin in origins):
                _error()
            # Even a BaseURL-only fallback belongs to DASH. The planner must
            # reject unsupported addressing, not open it as a direct download.
            row['protocol'] = 'dash'
