# The original vision for DLA

[English](vision.md) · [Español](vision.es.md) · [Français](vision.fr.md) · [Português](vision.pt.md)

## A single link field for many kinds of downloads

DLA started with the idea of a modern desktop download manager in the spirit of JDownloader. The workflow would always start in the same place. Paste one URL, press **Review**, and let DLA show choices that fit the link.

A video page could offer a title, thumbnail and choices for quality and file type. A public page with photos, GIFs, audio or attachments could show a gallery where you select individual items. Direct file links and publicly accessible shared folders could show the files they contain. The user would choose what to save and where, and find completed work in one local Library.

## Why the first release focuses on YouTube

A single interface still needs separate, reliable discovery and download rules for each kind of source. Some pages load files through JavaScript. Some file URLs expire between review and download. Providers can restrict access, change their pages or deliver audio and video separately. Each supported workflow needs tests that verify the actual saved file.

After a basic YouTube download failed in testing, the project prioritized completing the simplest useful workflow end to end. The published Ubuntu 24.04 release covers one public YouTube video at a time, with title, thumbnail, quality selection, destination folder, download and local Library. The installed release completed two public test downloads and recovered both entries after restarting. Gallery, batch, other provider and cross-platform work would require its own verification. [Published release](https://github.com/opusbraindeveloper/DLA/releases/tag/v0.3.0-dev16-youtube4)

## Anyone can continue the project

You are welcome to fork DLA, finish the original vision, take it in a different direction, or publish your own version. The **MIT license** grants permission to use, modify and redistribute the project, including commercially, with the copyright and license notices preserved in copies or substantial portions. That permission is already granted by the license. Third-party components and downloaded material keep their own terms. [Project license](../LICENSE) · [Source for the published release](https://github.com/opusbraindeveloper/DLA/tree/v0.3.0-dev16-youtube4)

[Build and continuation guide](continuity.md)
