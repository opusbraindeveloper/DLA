# DLA · DownLoadAnything

[English](README.md) · [Español](README.es.md) · [Français](README.fr.md) · [Português](README.pt.md)

DLA es una aplicación de escritorio de código abierto para guardar **vídeos públicos individuales de YouTube** en **Ubuntu 24.04 de 64 bits**. Pega un enlace, revisa el título y la miniatura, elige calidad y carpeta y descarga. Los vídeos terminados quedan en tu Biblioteca local.

**[Descargar el instalador para Ubuntu](https://github.com/opusbraindeveloper/DLA/releases/latest)** · [Código de esta versión](https://github.com/opusbraindeveloper/DLA/tree/v0.3.0-dev16-youtube4) · [Capturas en español e inglés](docs/capturas/README.md)

[Visión original y cómo continuar DLA](docs/vision.es.md) · [Compilar y retomar DLA](docs/continuidad.es.md)

![DLA revisando un vídeo público de YouTube, con miniatura y selector de calidad](docs/capturas/review-es.png)

## Instalación en Ubuntu

Guarda el Debian y `SHA256SUMS` de la misma versión en una carpeta. Abre ahí una terminal y ejecuta:

```sh
sha256sum -c SHA256SUMS
sudo apt install ./downloadanything_0.3.0-dev16+youtube4_amd64.deb
```

Abre **DownLoadAnything** desde el menú de aplicaciones. El paquete utiliza Python, GTK, WebKitGTK y FFmpeg de Ubuntu.

## Descargar un vídeo

1. Pega el enlace de un vídeo público de YouTube y pulsa **Revisar**.
2. Comprueba el título y la miniatura. Elige la calidad y selecciona la carpeta de destino.
3. Pulsa **Descargar**. En **Biblioteca** puedes encontrar los vídeos terminados y abrir sus carpetas.

Las calidades dependen de lo que ofrezca YouTube. DLA prefiere vídeo H.264 y audio AAC cuando hay una combinación compatible. Puedes cambiar el idioma de la interfaz entre español e inglés desde **Ajustes**.

## Enlaces admitidos y límites

| Admite | Fuera de esta versión |
| --- | --- |
| Vídeos públicos individuales de YouTube con enlaces normales, cortos o a Shorts | Listas de reproducción, directos, vídeos privados o protegidos, galerías, lotes y otros proveedores |

Esta versión se probó en Ubuntu 24.04 x86-64. Windows y macOS quedan fuera de esta entrega.

## Privacidad y soporte

DLA funciona en tu equipo y no requiere una cuenta de DLA. Se conecta con YouTube para revisar y descargar los vídeos. La Biblioteca y las preferencias se guardan en local. Si hay un error, indica la versión de DLA, el paso que falló y, si puedes compartirlo, un enlace público. Omite datos personales, rutas locales y credenciales. [Informar de un problema](https://github.com/opusbraindeveloper/DLA/issues)

Desarrollado por **Opus Brain Developer**. [Licencia MIT](LICENSE)
