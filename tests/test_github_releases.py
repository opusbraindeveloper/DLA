"""Offline trust-boundary tests: no public GitHub calls or quota consumption."""
import hashlib
import json
import threading
import unittest
from unittest.mock import patch

from requests.structures import CaseInsensitiveDict

from drive_downloader.github_releases import (
    API_VERSION, MAX_JSON_BYTES, GitHubReleaseProvider, github_release_source,
)
from drive_downloader.provider import ProviderError, ProviderTemporaryError


SOURCE = 'https://github.com/owner/repo/releases/latest'
API = 'https://api.github.com/repos/owner/repo'
ASSETS = API + '/releases/11/assets'
DIGEST = 'aB' * 32


def asset(ident=21, **changes):
    return dict(id=ident, name='package.zip', state='uploaded', size=7,
                digest='sha256:' + DIGEST, **changes)


class Response:
    def __init__(self, data=None, *, body=None, status=200, headers=None):
        self.status_code = status
        self.headers = CaseInsensitiveDict({'Content-Type': 'application/json', **(headers or {})})
        self.body = body if body is not None else json.dumps(data).encode('utf-8')
        self.closed = False
        self.bytes_read = 0

    def iter_content(self, chunk_size):
        for offset in range(0, len(self.body), chunk_size):
            part = self.body[offset:offset + chunk_size]
            self.bytes_read += len(part)
            yield part

    def close(self):
        self.closed = True


class Client:
    def __init__(self, *responses, lock=None):
        self.responses = list(responses)
        self.calls = []
        self.lock = lock

    def open(self, url, headers=None):
        if self.lock is not None:
            assert self.lock.locked(), 'API initialization escaped shared lock'
        self.calls.append((url, headers))
        if not self.responses:
            raise AssertionError('Unexpected request: ' + url)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def release_response(**changes):
    return Response(dict(id=11, tag_name='v1', name='Version 1', **changes))


class GitHubReleaseTests(unittest.TestCase):
    def inventory(self, *responses, source=SOURCE, lock=None):
        client = Client(*responses, lock=lock)
        provider = GitHubReleaseProvider(source, client, metadata_lock=lock)
        return provider, client

    def assert_code(self, code, call):
        with self.assertRaises(ProviderError) as caught:
            call()
        self.assertEqual(caught.exception.diagnostic.code, 'provider_github_' + code)
        return caught.exception

    def test_parse_is_local_and_canonical_with_encoded_slash(self):
        source = 'https://github.com:443/Owner/Repo/releases/tag/feature%2fv1'
        provider, client = self.inventory(source=source)
        info = provider.parse('https://github.com/owner/repo/releases/tag/feature%2Fv1')
        canonical = 'https://github.com/owner/repo/releases/tag/feature%2Fv1'
        self.assertEqual(provider.source, canonical)
        self.assertEqual(info, {'id': hashlib.sha256(canonical.encode()).hexdigest(),
                                'resource_key': None, 'provider': 'github-release', 'kind': 'folder'})
        self.assertFalse(client.calls)
        self.assert_code('source_mismatch', lambda: provider.parse(SOURCE))

    def test_strict_source_boundary(self):
        rejected = [
            '', 'owner/repo', SOURCE + '/', SOURCE + '?', SOURCE + '#', SOURCE + '?x=1',
            SOURCE.replace('https:', 'http:'), SOURCE.replace('github.com', 'github.com.evil'),
            SOURCE.replace('github.com', 'github.com.'), SOURCE.replace('github.com', 'github.com:444'),
            SOURCE.replace('github.com', 'u@github.com'), SOURCE.replace('github.com', 'github.com:'),
            SOURCE.replace('latest', 'tag/v1/child'), SOURCE.replace('latest', 'tag/%2E%2E'),
            SOURCE.replace('latest', 'tag/%ZZ'), SOURCE.replace('latest', 'tag/%FF'),
            SOURCE.replace('latest', 'tag/a%2F..%2Fb'), SOURCE.replace('latest', 'tag/%0A'),
            SOURCE.replace('owner', '-owner'), SOURCE.replace('repo', '..'),
            SOURCE.replace('/releases/', '/RELEASES/'), SOURCE.replace('latest', 'tag/'),
            ' ' + SOURCE, SOURCE + '\n', SOURCE.replace('latest', 'tag/a%5Cb'),
        ]
        for source in rejected:
            with self.subTest(source=source):
                self.assert_code('source_invalid', lambda: github_release_source(source))

    def test_complete_inventory_only_reads_metadata_and_uploaded_assets(self):
        first = release_response()
        # Source archives, inline assets and browser URLs are deliberately ignored.
        first.body = json.dumps(dict(id=11, tag_name='v1', name='Version 1',
                                    assets=[asset(99)], zipball_url='https://evil.invalid/source.zip',
                                    assets_url='https://evil.invalid/assets')).encode()
        page1 = Response([asset(), dict(state='starter')], headers={
            'Link': f'<{ASSETS}?per_page=100&page=2>; rel="next", '
                    f'<{ASSETS}?per_page=100&page=2>; rel="last"'})
        page2 = Response([dict(asset(22), name='empty', size=0, digest=None)])
        lock = threading.Lock()
        provider, client = self.inventory(first, page1, page2, lock=lock)
        result = provider.list_folder(provider.identity)
        self.assertTrue(result['complete'])
        self.assertIsNone(result['warning'])
        self.assertEqual(result['name'], 'Version 1')
        self.assertEqual(result['entries'], [
            {'id': '21', 'name': 'package.zip', 'kind': 'file', 'size': 7,
             'source_sha256': DIGEST.lower(), 'md5': None, 'resource_key': None},
            {'id': '22', 'name': 'empty', 'kind': 'file', 'size': 0,
             'source_sha256': None, 'md5': None, 'resource_key': None}])
        self.assertEqual([url for url, _ in client.calls], [API + '/releases/latest',
                         ASSETS + '?per_page=100&page=1', ASSETS + '?per_page=100&page=2'])
        for _, headers in client.calls:
            self.assertEqual(headers, {'Accept': 'application/vnd.github+json', 'User-Agent': 'DLA',
                                      'X-GitHub-Api-Version': API_VERSION, 'Accept-Encoding': 'identity'})
        self.assertTrue(all(response.closed for response in (first, page1, page2)))
        self.assertFalse(lock.locked())

    def test_tag_uses_encoded_api_endpoint_and_empty_inventory_is_known(self):
        provider, client = self.inventory(release_response(), Response([]),
            source='https://github.com/owner/repo/releases/tag/group%2Fv1')
        result = provider.list_folder(provider.identity)
        self.assertEqual(result['entries'], [])
        self.assertTrue(result['complete'])
        self.assertEqual(client.calls[0][0], API + '/releases/tags/group%2Fv1')

    def test_latest_is_resolved_once_per_inventory_and_refresh_re_resolves(self):
        provider, client = self.inventory(release_response(), Response([]),
                                           release_response(), Response([]))
        provider.list_folder(provider.identity)
        provider.list_folder(provider.identity)
        self.assertEqual(sum(url.endswith('/latest') for url, _ in client.calls), 2)

    def test_wrong_inventory_reference_never_requests(self):
        provider, client = self.inventory()
        self.assert_code('reference_invalid', lambda: provider.list_folder('wrong'))
        self.assert_code('reference_invalid', lambda: provider.list_folder(provider.identity, 'secret'))
        self.assertFalse(client.calls)

    def test_json_limit_exact_boundary_and_one_byte_over(self):
        raw = b'{"id":11,"tag_name":"v1"}'
        for extra, accepted in ((0, True), (1, False)):
            response = Response(body=raw + b' ' * (MAX_JSON_BYTES - len(raw) + extra))
            provider, _ = self.inventory(response, Response([]))
            if accepted:
                self.assertTrue(provider.list_folder(provider.identity)['complete'])
            else:
                self.assert_code('metadata_limit', lambda: provider.list_folder(provider.identity))
            self.assertTrue(response.closed)

    def test_declared_oversized_body_rejected_without_read(self):
        response = Response({}, headers={'Content-Length': str(MAX_JSON_BYTES + 1)})
        provider, _ = self.inventory(response)
        self.assert_code('metadata_limit', lambda: provider.list_folder(provider.identity))
        self.assertEqual(response.bytes_read, 0)
        self.assertTrue(response.closed)

    def test_invalid_json_mime_encoding_and_duplicate_keys_close_responses(self):
        responses = [Response(body=b'{'), Response(body=b'\xff'),
                     Response(body=b'{"id":11,"id":12,"tag_name":"v1"}'),
                     Response(body=b'{"id":NaN,"tag_name":"v1"}'),
                     Response({}, headers={'Content-Type': 'text/html'}),
                     Response({}, headers={'Content-Encoding': 'gzip'})]
        for response in responses:
            with self.subTest(body=response.body[:40], headers=response.headers):
                provider, _ = self.inventory(response)
                self.assert_code('metadata_invalid', lambda: provider.list_folder(provider.identity))
                self.assertTrue(response.closed)

    def test_release_validation(self):
        for release in ([], {}, {'id': True, 'tag_name': 'v1'},
                        {'id': 0, 'tag_name': 'v1'}, {'id': '11', 'tag_name': 'v1'},
                        {'id': 11, 'tag_name': ''}, {'id': 11, 'tag_name': '\ud800'},
                        {'id': 11, 'tag_name': 'v1', 'draft': True},
                        {'id': 11, 'tag_name': 'v1', 'draft': 'false'},
                        {'id': 11, 'tag_name': 'v1', 'name': {'secret': 1}}):
            with self.subTest(release=release):
                provider, _ = self.inventory(Response(release))
                self.assert_code('metadata_invalid', lambda: provider.list_folder(provider.identity))

    def test_assets_validate_shape_ids_names_sizes_and_missing_state(self):
        cases = [None, {}, dict(asset(), id=True), dict(asset(), id='21'), dict(asset(), id=0),
                 dict(asset(), id=2**63), dict(asset(), size=-1), dict(asset(), size=True),
                 dict(asset(), size=None), dict(asset(), name='../evil'), dict(asset(), name='a\\b'),
                 dict(asset(), name='.'), dict(asset(), name='a\x00b'), dict(asset(), name='\ud800'),
                 dict(asset(), name=''), dict(asset(), name='a' * 1025)]
        for entry in cases:
            with self.subTest(entry=entry):
                provider, _ = self.inventory(release_response(), Response([entry]))
                self.assert_code('asset_invalid', lambda: provider.list_folder(provider.identity))

    def test_digest_missing_is_unknown_but_malformed_or_unsupported_rejects(self):
        missing = asset()
        del missing['digest']
        provider, _ = self.inventory(release_response(), Response([missing]))
        self.assertIsNone(provider.list_folder(provider.identity)['entries'][0]['source_sha256'])
        for digest in ('', 'sha256:' + 'a' * 63, 'sha256:' + 'g' * 64,
                       'SHA256:' + 'a' * 64, 'sha512:' + 'a' * 128, 7):
            with self.subTest(digest=digest):
                provider, _ = self.inventory(release_response(), Response([dict(asset(), digest=digest)]))
                self.assert_code('digest_invalid', lambda: provider.list_folder(provider.identity))

    def test_duplicate_ids_reject_even_identical_and_never_return_partial_inventory(self):
        for second in (asset(), dict(asset(), size=9)):
            provider, _ = self.inventory(release_response(), Response([asset(), second]))
            self.assert_code('inventory_conflict', lambda: provider.list_folder(provider.identity))

    def test_duplicate_ids_across_pages_reject(self):
        first = Response([asset()], headers={'Link': f'<{ASSETS}?per_page=100&page=2>; rel="next"'})
        provider, _ = self.inventory(release_response(), first, Response([asset()]))
        self.assert_code('inventory_conflict', lambda: provider.list_folder(provider.identity))

    def test_unsafe_next_links_and_pagination_cycles_reject_before_next_request(self):
        targets = [
            'https://evil.invalid/repos/owner/repo/releases/11/assets?per_page=100&page=2',
            ASSETS.replace('https:', 'http:') + '?per_page=100&page=2',
            ASSETS.replace('api.github.com', 'u@api.github.com') + '?per_page=100&page=2',
            ASSETS.replace('api.github.com', 'api.github.com:444') + '?per_page=100&page=2',
            ASSETS.replace('/11/', '/12/') + '?per_page=100&page=2',
            ASSETS + '?per_page=100&page=1', ASSETS + '?per_page=100&page=3',
            ASSETS + '?per_page=10&page=2', ASSETS + '?per_page=100&page=2&x=1',
            ASSETS + '?page=2&page=2', ASSETS + '?per_page=100&page=2#',
        ]
        for target in targets:
            with self.subTest(target=target):
                page = Response([], headers={'Link': f'<{target}>; rel="next"'})
                provider, client = self.inventory(release_response(), page)
                self.assert_code('pagination_invalid', lambda: provider.list_folder(provider.identity))
                self.assertEqual(len(client.calls), 2)
                self.assertTrue(page.closed)

    def test_ambiguous_or_malformed_link_header_rejects(self):
        good = f'<{ASSETS}?per_page=100&page=2>; rel="next"'
        for link in ('', 'garbage', good + ', ' + good, good + '; rel="last"', 'x' * 16385):
            with self.subTest(link=link[:80]):
                provider, _ = self.inventory(release_response(), Response([], headers={'Link': link}))
                self.assert_code('pagination_invalid', lambda: provider.list_folder(provider.identity))

    def test_page_and_asset_count_limits_fail_closed(self):
        provider, _ = self.inventory(release_response(), Response([asset(i) for i in range(1, 102)]))
        self.assert_code('metadata_invalid', lambda: provider.list_folder(provider.identity))
        next_link = f'<{ASSETS}?per_page=100&page=2>; rel="next"'
        provider, _ = self.inventory(release_response(), Response([], headers={'Link': next_link}))
        with patch('drive_downloader.github_releases.MAX_PAGES', 1):
            self.assert_code('pagination_invalid', lambda: provider.list_folder(provider.identity))
        provider, _ = self.inventory(release_response(), Response([asset(1), asset(2)]))
        with patch('drive_downloader.github_releases.MAX_ASSETS', 1):
            self.assert_code('metadata_limit', lambda: provider.list_folder(provider.identity))

    def test_all_one_hundred_pages_and_ten_thousand_assets_are_accepted(self):
        pages = []
        for page in range(1, 101):
            entries = [dict(asset((page - 1) * 100 + i), name=f'{page}-{i}') for i in range(1, 101)]
            headers = {'Link': f'<{ASSETS}?per_page=100&page={page + 1}>; rel="next"'} if page < 100 else {}
            pages.append(Response(entries, headers=headers))
        provider, client = self.inventory(release_response(), *pages)
        self.assertEqual(len(provider.list_folder(provider.identity)['entries']), 10000)
        self.assertEqual(len(client.calls), 101)
        self.assertTrue(all(page.closed for page in pages))

    def test_rate_limit_respects_maximum_retry_after_and_reset(self):
        for status in (403, 429):
            for headers, expected in (({'Retry-After': '50', 'X-RateLimit-Reset': '1120'}, 120),
                                      ({'Retry-After': '500', 'X-RateLimit-Reset': '1120'}, 500),
                                      ({}, 3600), ({'Retry-After': 'nan'}, 3600)):
                with self.subTest(status=status, headers=headers):
                    response = Response({}, status=status, headers=headers)
                    provider, _ = self.inventory(response)
                    with patch('drive_downloader.github_releases.time.time', return_value=1000):
                        error = self.assert_code('http_deferred', lambda: provider.list_folder(provider.identity))
                    self.assertIsInstance(error, ProviderTemporaryError)
                    self.assertEqual(error.retry_after, expected)
                    self.assertTrue(response.closed)

    def test_rate_retry_after_http_date(self):
        response = Response({}, status=429, headers={'Retry-After': 'Thu, 01 Jan 1970 00:20:00 GMT'})
        provider, _ = self.inventory(response)
        with patch('drive_downloader.github_releases.time.time', return_value=1000):
            error = self.assert_code('http_deferred', lambda: provider.list_folder(provider.identity))
        self.assertEqual(error.retry_after, 200)

    def test_metadata_5xx_is_temporary_and_404_is_permanent(self):
        for status in (500, 502, 503, 504, 599, 404):
            response = Response({}, status=status)
            provider, _ = self.inventory(response)
            error = self.assert_code('http_denied' if status == 404 else 'http_deferred',
                                     lambda: provider.list_folder(provider.identity))
            self.assertEqual(isinstance(error, ProviderTemporaryError), status != 404)
            self.assertTrue(response.closed)

    def test_binary_stream_uses_stable_asset_endpoint_and_forwards_ranges(self):
        lock = threading.Lock()
        response = Response(body=b'package', status=206, headers={'Content-Type': 'application/zip'})
        provider, client = self.inventory(response, lock=lock)
        returned = provider.open_file('21', headers={'range': 'bytes=3-', 'If-Range': '"v1"',
                                                    'Accept-Encoding': 'identity'})
        self.assertIs(returned, response)
        self.assertFalse(response.closed)
        self.assertEqual(response.bytes_read, 0)
        self.assertFalse(lock.locked())
        self.assertEqual(client.calls, [(API + '/releases/assets/21', {
            'Accept': 'application/octet-stream', 'User-Agent': 'DLA',
            'X-GitHub-Api-Version': API_VERSION, 'Accept-Encoding': 'identity',
            'Range': 'bytes=3-', 'If-Range': '"v1"'})])
        self.assertEqual(b''.join(returned.iter_content(3)), b'package')
        returned.close()

    def test_binary_200_206_416_return_stream_without_read(self):
        for status in (200, 206, 416):
            response = Response(body=b'data', status=status, headers={'Content-Type': 'application/octet-stream'})
            provider, _ = self.inventory(response)
            self.assertIs(provider.open_file('21'), response)
            self.assertEqual(response.bytes_read, 0)
            self.assertFalse(response.closed)
            response.close()

    def test_binary_metadata_html_and_json_are_refused_unless_attachment(self):
        for mime in ('application/json', 'application/vnd.github+json', 'text/html', 'application/xhtml+xml'):
            for disposition in ('', 'attachment; filename="data.html"'):
                with self.subTest(mime=mime, disposition=disposition):
                    response = Response(body=b'{}', headers={'Content-Type': mime,
                                                            'Content-Disposition': disposition})
                    provider, _ = self.inventory(response)
                    if disposition:
                        self.assertIs(provider.open_file('21'), response)
                        response.close()
                    else:
                        self.assert_code('binary_expected', lambda: provider.open_file('21'))
                        self.assertTrue(response.closed)
                    self.assertEqual(response.bytes_read, 0)

    def test_binary_rate_or_service_error_closes_response(self):
        for status in (403, 429, 503):
            response = Response({}, status=status, headers={'Retry-After': '7200'})
            provider, _ = self.inventory(response)
            error = self.assert_code('http_deferred', lambda: provider.open_file('21'))
            self.assertIsInstance(error, ProviderTemporaryError)
            self.assertEqual(error.retry_after, 7200)
            self.assertTrue(response.closed)

    def test_binary_reference_and_forbidden_headers_rejected_without_requests(self):
        provider, client = self.inventory()
        for ident in ('0', '-1', '01', '1/2', '21?x=1', str(2**63), 21, True):
            self.assert_code('reference_invalid', lambda: provider.open_file(ident))
        self.assert_code('reference_invalid', lambda: provider.open_file('21', 'secret'))
        for headers in ({'Authorization': 'token secret'}, {'Cookie': 'session=x'},
                        {'User-Agent': 'other'}, {'Accept': 'application/json'},
                        {'Accept-Encoding': 'gzip'}):
            with self.assertRaises(ProviderError):
                provider.open_file('21', headers=headers)
        self.assertFalse(client.calls)

    def test_retry_scope_is_shared_between_repositories_and_sources(self):
        one = GitHubReleaseProvider(SOURCE, Client())
        two = GitHubReleaseProvider('https://github.com/other/project/releases/tag/v1', Client())
        self.assertEqual(one.retry_scope, two.retry_scope)
        self.assertNotEqual(one.identity, two.identity)


if __name__ == '__main__':
    unittest.main()
