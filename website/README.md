# Sitio estático de DLA

Construcción local desde la raíz del repositorio.

```sh
python3 -B website/build.py
```

Abre `website/dist/index.html`. La carpeta contiene las páginas en
español e inglés, sus estilos y el icono original de DLA. Puede
revisarse en disco sin servidor. La compilación usa la biblioteca
estándar de Python y copia el icono desde los recursos de DLA.

Consulta los [formatos y límites](../docs/providers/downloads.md) al
actualizar la página.

Los archivos quedan preparados para revisión privada. La publicación
y los enlaces de descarga requieren aprobación del propietario.
