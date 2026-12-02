# La visión original de DLA

[English](vision.md) · [Español](vision.es.md) · [Français](vision.fr.md) · [Português](vision.pt.md)

## Un solo campo para muchos tipos de descarga

DLA nació con la idea de crear un gestor de descargas de escritorio moderno en la línea de JDownloader. El recorrido empezaría siempre igual. Pegar una URL, pulsar **Revisar** y ver opciones que se adaptaran al contenido del enlace.

Para un vídeo, DLA mostraría título, miniatura y opciones de calidad y tipo de archivo. Para una página pública con fotos, GIF, audio o adjuntos, mostraría una galería para elegir qué guardar. Los enlaces directos y las carpetas compartidas de acceso público podrían mostrar sus archivos. La persona elegiría el contenido y la carpeta de destino, y encontraría las descargas terminadas en una Biblioteca local.

## Por qué la primera entrega se centra en YouTube

Una interfaz única necesita reglas fiables por cada tipo de fuente. Hay páginas que cargan archivos mediante JavaScript, enlaces de descarga que caducan entre la revisión y el guardado, y proveedores que cambian sus páginas o limitan el acceso. Algunos vídeos entregan imagen y sonido por separado. Cada recorrido necesita pruebas que comprueben el archivo guardado.

Cuando falló una descarga básica de YouTube durante las pruebas, se priorizó terminar ese recorrido de principio a fin. La versión publicada para Ubuntu 24.04 admite un vídeo público individual de YouTube. Incluye título, miniatura, selección de calidad y carpeta, descarga y Biblioteca local. Se probaron dos descargas completas desde el instalador y ambas reaparecieron al reabrir DLA. Galerías, lotes, otros proveedores y otras plataformas quedan como trabajo por verificar. [Versión publicada](https://github.com/opusbraindeveloper/DLA/releases/tag/v0.3.0-dev16-youtube4)

## Cualquiera puede continuar DLA

Puedes hacer un fork, completar la idea original, llevar DLA en otra dirección o publicar tu propia versión. La **licencia MIT** permite usar, modificar y redistribuir el proyecto, también con fines comerciales, conservando el aviso de derechos de autor y la licencia en las copias o partes sustanciales. La licencia ya concede ese permiso. Los componentes de terceros y los archivos descargados conservan sus propios términos. [Licencia del proyecto](../LICENSE) · [Código de la versión publicada](https://github.com/opusbraindeveloper/DLA/tree/v0.3.0-dev16-youtube4)

[Guía de compilación y continuidad](continuidad.es.md)
