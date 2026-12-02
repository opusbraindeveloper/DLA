# DLA · DownLoadAnything

[English](README.md) · [Español](README.es.md) · [Français](README.fr.md) · [Português](README.pt.md)

DLA is an open-source desktop app for saving **individual public YouTube videos** on **Ubuntu 24.04, 64-bit**. Paste a link, review the title and thumbnail, choose a quality and folder, and download. Completed videos stay in your local Library.

**[Download the Ubuntu installer](https://github.com/opusbraindeveloper/DLA/releases/latest)** · [Source code for this release](https://github.com/opusbraindeveloper/DLA/tree/v0.3.0-dev16-youtube4) · [Screenshots in English and Spanish](docs/capturas/README.md)

[Project vision and forks](docs/vision.md) · [Build and continue DLA](docs/continuity.md)

![DLA reviewing a public YouTube video, with thumbnail and quality selector](docs/capturas/review-en.png)

## Install on Ubuntu

Save the Debian package and `SHA256SUMS` from the release in the same folder. Open a terminal there and run:

```sh
sha256sum -c SHA256SUMS
sudo apt install ./downloadanything_0.3.0-dev16+youtube4_amd64.deb
```

Open **DownLoadAnything** from the applications menu. The installer uses Ubuntu’s Python, GTK, WebKitGTK and FFmpeg packages.

## Download a video

1. Paste one public YouTube video link and select **Review**.
2. Check the title and thumbnail. Choose a quality and use **Choose folder** to pick the destination.
3. Select **Download**. Open **Library** to find completed videos or open their folders.

The quality list depends on what YouTube makes available. DLA prefers H.264 video and AAC audio when a compatible combination is available. You can switch the interface between English and Spanish in **Settings**.

## Supported links and limits

| Supported | Outside this release |
| --- | --- |
| Individual public YouTube videos, including standard links, short links and links to Shorts | Playlists, live streams, private or protected videos, galleries, multiple links and other providers |

Ubuntu 24.04 x86-64 is the tested platform. Windows and macOS builds are outside this release.

## Privacy and support

DLA runs locally and requires no DLA account. It contacts YouTube to review and download videos. Download history and preferences are stored locally. Report issues with the DLA version, the step that failed and, if shareable, a public video link. Leave out personal data, local paths and credentials. [Report an issue](https://github.com/opusbraindeveloper/DLA/issues)

Developed by **Opus Brain Developer**. [MIT license](LICENSE)
