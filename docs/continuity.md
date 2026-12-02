# Build and continue DLA

[Español](continuidad.es.md) · [Home](../README.md) · [Original vision](vision.md)

The published edition reviews and saves one public YouTube video at a time on Ubuntu 24.04 x86-64. Start from that edition and preserve its tested workflow as you expand coverage. [Published release](https://github.com/opusbraindeveloper/DLA/releases/tag/v0.3.0-dev16-youtube4)

## Build the published Debian package

Use 64-bit Ubuntu 24.04, Python 3.12 and Debian package tools. The commands work inside the clone and place the result in `build/`.

```sh
sudo apt update
sudo apt install git curl python3 dpkg
git clone --branch v0.3.0-dev16-youtube4 --single-branch https://github.com/opusbraindeveloper/DLA.git dla
cd dla
```

The release extractor is derived from the official **yt-dlp 2026.10.26** wheel. The recipe checks the input digest and produces the YouTube-focused `2dla` variant. Keep its exact output filename.

```sh
mkdir -p build/tmp
export TMPDIR="$PWD/build/tmp"
upstream='build/yt_dlp-2026.10.26-py3-none-any.whl'
media='build/yt_dlp-2026.10.26-2dla-py3-none-any.whl'
deb='build/downloadanything_0.3.0-dev16+youtube4_amd64.deb'

curl --fail --location --output "$upstream" \
  'https://files.pythonhosted.org/packages/7f/3d/16ea7d5638cf585991f2c5705e8083688dde633d32d0871f2404e0f4d827/yt_dlp-2026.10.26-py3-none-any.whl'
python3 -B packaging/native-linux/prepare_media_wheel.py "$upstream" "$media"
python3 -B packaging/native-linux/make_system_deb.py \
  --repo . --commit v0.3.0-dev16-youtube4 \
  --media-wheel "$media" --version 0.3.0-dev16+youtube4 --output "$deb"

curl --fail --location --output build/SHA256SUMS \
  'https://github.com/opusbraindeveloper/DLA/releases/download/v0.3.0-dev16-youtube4/SHA256SUMS'
(cd build && sha256sum -c SHA256SUMS)
```

The final check compares the package to the published bytes. When building modified source, choose a new output name and record its new digest. The installer uses Ubuntu packages for its dependencies. To try it in a separate Ubuntu environment, run `sudo apt install ./build/downloadanything_0.3.0-dev16+youtube4_amd64.deb` from the clone and open **DownLoadAnything**. Verify the complete desktop workflow from **Review** through quality and folder selection, **Download**, and **Library**. Check audio and video playback and reopen DLA to verify that Library retained the file.

For a short source check, make Ubuntu’s `python3-requests`, `python3-urllib3`, and `python3-bs4` packages available:

```sh
python3 -B -m unittest discover -s tests -p 'test_media_merge_backend.py'
python3 -B -m unittest discover -s tests -p 'test_media_backend.py'
python3 -B -m unittest discover -s tests -p 'test_desktop_policy.py'
```

The release tag checks out an exact revision. Create a branch with `git switch -c my-continuation` before making changes. You can then push that branch to your own fork.

## Where to start in the code

| Area | Starting point |
| --- | --- |
| Single link field, review and download options | `index.html`, `app.js` and `media.js` under `drive_downloader/static/` |
| Release scope and local API | `drive_downloader/server.py` and `drive_downloader/__main__.py` |
| Link classification and providers | `drive_downloader/source_review.py`, `drive_downloader/providers.py` and `drive_downloader/http_transport.py` |
| Media catalogue, download and Library | `drive_downloader/media_catalog.py`, `drive_downloader/media_worker.py` and `drive_downloader/engine.py` |
| Ubuntu packaging | `prepare_media_wheel.py`, `requirements-media.lock` and `make_system_deb.py` under `packaging/native-linux/` |

## What remains from the original vision

1. **Expand link review.** Start with direct links and public pages with discoverable files. Add a testable contract for each source and use the same review screen to show a file, media formats or a selectable list of resources.
2. **Finish galleries.** Detect supported photos, GIFs, audio, video and attachments. Test static and JavaScript-rendered pages, individual selection, previews and failures when resources become unavailable.
3. **Validate folders and batches.** Integrate public folder providers, including Drive, and a queue for multiple items. Test pagination, access restrictions, expiring links, duplicate names and resuming transfers. Compare saved results with a known fixture.
4. **Expand video and file formats.** Add providers and formats one at a time. Verify the selected quality and saved container, complete audio and video, and separate tracks. Keep clear errors for private links and protected media.
5. **Verify each platform.** If Windows and macOS are taken up again, build portable packages and verify launch, folder selection, download, playback and Library reopening on real systems.

The published tree includes review and transfer components that can serve as starting points. Verify each new feature end to end using public fixtures and an installed package before advertising support. Publish screenshots and logs with personal data and private paths removed. You can continue DLA or publish your own version by retaining the notices required by the [MIT license](../LICENSE). Dependencies and downloaded material retain their own terms.
