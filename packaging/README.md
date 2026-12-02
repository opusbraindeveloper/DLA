# DLA para Ubuntu 24.04 x86-64

Instala el Debian de DLA con `sudo apt install ./downloadanything_VERSION_amd64.deb`
y abre **DownLoadAnything** desde el menú de aplicaciones. Consulta
[los enlaces compatibles](../docs/providers/downloads.md) antes de empezar.

## Compilación

`native-linux/verify_candidate.py --help` enumera las entradas necesarias
para construir y verificar el Debian desde un commit de este repositorio.
La receta usa Ubuntu 24.04 con Python 3.12 y requiere los wheels fijados,
FFmpeg y FFprobe de Ubuntu, los archivos fuente de los componentes y los
esquemas del SBOM. Proporciona esas entradas como rutas explícitas. El
directorio de salida debe ser nuevo.

La verificación construye dos veces, compara los archivos y genera un
manifiesto, un SBOM y los avisos. Prueba el Debian desde la aplicación
instalada con un vídeo público antes de compartir el paquete.
