# DLA · DownLoadAnything

[English](README.md) · [Español](README.es.md) · [Français](README.fr.md) · [Português](README.pt.md)

DLA est une application libre pour télécharger **des vidéos YouTube publiques individuelles** sur **Ubuntu 24.04, 64 bits**. Collez un lien, vérifiez le titre et la miniature, puis choisissez la qualité et le dossier de destination. Les vidéos terminées restent dans votre bibliothèque locale.

**[Télécharger le paquet Ubuntu](https://github.com/opusbraindeveloper/DLA/releases/latest)** · [Code source de cette version](https://github.com/opusbraindeveloper/DLA/tree/v0.3.0-dev16-youtube4) · [Captures en anglais et en espagnol](docs/capturas/README.md)

[Vision initiale et possibilités de reprise](docs/vision.fr.md) · [Compiler et poursuivre DLA (EN / ES)](docs/continuity.md)

![Écran de révision de DLA, interface en anglais](docs/capturas/review-en.png)

## Installation et utilisation

Enregistrez le fichier Debian et `SHA256SUMS` dans le même dossier. Ouvrez un terminal dans ce dossier.

```sh
sha256sum -c SHA256SUMS
sudo apt install ./downloadanything_0.3.0-dev16+youtube4_amd64.deb
```

1. Lancez **DownLoadAnything** depuis le menu des applications.
2. Collez un lien YouTube public et cliquez sur **Review**. Choisissez la qualité et le dossier.
3. Cliquez sur **Download**. **Library** permet de retrouver les vidéos terminées et leurs dossiers.

L’interface est disponible en anglais et en espagnol. DLA accepte les liens vidéo standards, courts et Shorts. Les listes de lecture, directs, vidéos privées ou protégées, galeries, lots et autres fournisseurs sont hors périmètre. H.264 et AAC sont privilégiés lorsqu’ils sont disponibles ensemble.

Les préférences et la bibliothèque restent en local. Signalez les problèmes sans données personnelles, chemins locaux ni identifiants. [Signaler un problème](https://github.com/opusbraindeveloper/DLA/issues)

Développé par **Opus Brain Developer**. [Licence MIT](LICENSE)
