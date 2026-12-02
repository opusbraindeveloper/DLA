# Retomar DLA

[English](continuity.md) · [Portada en español](../README.es.md) · [Visión original](vision.es.md)

La edición publicada permite revisar y descargar un vídeo público individual de YouTube en Ubuntu 24.04 x86-64. Para retomar el desarrollo, parte del código de esa edición y conserva su recorrido probado mientras amplías la cobertura. [Versión publicada](https://github.com/opusbraindeveloper/DLA/releases/tag/v0.3.0-dev16-youtube4)

## Compilar el Debian publicado

Usa Ubuntu 24.04 de 64 bits, Python 3.12 y las herramientas de Debian. Estos comandos trabajan dentro del clon y dejan el resultado en `build/`.

```sh
sudo apt update
sudo apt install git curl python3 dpkg
git clone --branch v0.3.0-dev16-youtube4 --single-branch https://github.com/opusbraindeveloper/DLA.git dla
cd dla
```

El extractor de la entrega se genera a partir del wheel oficial de **yt-dlp 2026.10.26**. La receta comprueba la huella de entrada y crea la variante `2dla` centrada en YouTube. Conserva el nombre de salida exacto.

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

La última comprobación compara los bytes con la publicación. Al cambiar el código, usa otro nombre de salida y genera una suma nueva. El instalador usa las dependencias de Ubuntu. Para probarlo en un entorno Ubuntu separado, ejecuta `sudo apt install ./build/downloadanything_0.3.0-dev16+youtube4_amd64.deb` desde la raíz del clon y abre **DownLoadAnything**. Comprueba en la ventana **Revisar → elegir calidad y carpeta → Descargar → Biblioteca**. Verifica que el fichero se reproduzca con imagen y sonido y siga en Biblioteca después de cerrar y volver a abrir DLA.

Para una comprobación corta del código, con `python3-requests`, `python3-urllib3` y `python3-bs4` de Ubuntu disponibles:

```sh
python3 -B -m unittest discover -s tests -p 'test_media_merge_backend.py'
python3 -B -m unittest discover -s tests -p 'test_media_backend.py'
python3 -B -m unittest discover -s tests -p 'test_desktop_policy.py'
```

La etiqueta deja el clon en modo de lectura de una versión concreta. Para empezar cambios, crea una rama con `git switch -c mi-continuacion`. Después puedes enviar esa rama a tu propio fork.

## Dónde intervenir

| Parte | Punto de partida |
| --- | --- |
| Entrada única, revisión y opciones de descarga | `drive_downloader/static/index.html`, `static/app.js` y `static/media.js` dentro de `drive_downloader` |
| Alcance de la edición y API local | `drive_downloader/server.py` y `drive_downloader/__main__.py` |
| Clasificación de enlaces y proveedores | `drive_downloader/source_review.py`, `drive_downloader/providers.py` y `drive_downloader/http_transport.py` |
| Catálogo multimedia, descarga y Biblioteca | `drive_downloader/media_catalog.py`, `drive_downloader/media_worker.py` y `drive_downloader/engine.py` |
| Paquete de Ubuntu | `packaging/native-linux/prepare_media_wheel.py`, `requirements-media.lock` y `make_system_deb.py` |

## Qué falta para la visión original

1. **Ampliar la revisión de enlaces.** Añadir contratos y pruebas por tipo de fuente. Empezar por enlaces directos y páginas públicas con recursos detectables. Hacer que la misma pantalla muestre una descarga individual, una selección de formatos o una lista de recursos según corresponda.
2. **Completar las galerías.** Enumerar fotos, GIF, audio, vídeo y adjuntos admitidos. Verificar páginas estáticas y páginas que cargan contenido con JavaScript, con vista previa, selección individual y errores claros cuando un recurso deja de estar disponible.
3. **Validar carpetas y lotes.** Integrar proveedores de carpetas públicas, incluido Drive, y una cola de varios elementos. Probar paginación, límites de acceso, enlaces caducados, nombres duplicados y reanudación. Cotejar los archivos resultantes con un conjunto de prueba conocido.
4. **Ampliar vídeo y tipos de archivo.** Añadir proveedores y formatos de uno en uno. Verificar la calidad y el contenedor guardados, el audio y el vídeo, y los casos con pistas separadas. Mantener el rechazo claro de enlaces privados o contenido protegido.
5. **Verificar cada plataforma.** Si se retoman Windows y macOS, preparar sus paquetes portátiles y probarlos en equipos reales. Comprobar apertura, selección de carpeta, descarga, reproducción y reapertura de Biblioteca en cada plataforma.

El árbol publicado incluye piezas de revisión y transferencia que sirven como punto de partida. Para anunciar una capacidad como compatible, comprueba el recorrido completo en un paquete instalado, con archivos de prueba públicos. Al publicar evidencias, usa capturas y registros sin datos personales ni rutas privadas. Puedes continuar o publicar tu propia versión conservando los avisos exigidos por la [licencia MIT](../LICENSE). Las dependencias y el contenido descargado mantienen sus propios términos.
