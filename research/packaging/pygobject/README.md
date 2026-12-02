# Reconstrucción de PyGObject

La herramienta `verify_sources.py` autentica los índices y coteja las
entradas de construcción. Indica mediante `--evidence-root` el directorio
que contiene `state/lists` y `downloads`. La verificación usa `gpgv`
y el llavero de Ubuntu.

`rebuild.py` prepara una copia de PyGObject dentro del directorio nuevo
indicado por `--work-dir`. Su parche de prueba verifica que se cargan
el módulo de Python y la extensión C reconstruida. Ambos conservan
los avisos originales.

El empaquetador de DLA acepta un módulo externo mediante `--gi-root`.
Consulta la ayuda de `rebuild.py` y `packaging/native-linux/build.py`
para ver los argumentos y rutas de entrada.
