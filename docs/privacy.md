# Datos locales y diagnóstico para soporte

DLA conecta con los orígenes que se eligen y escribe los archivos en
las carpetas indicadas. El diagnóstico para soporte se genera de forma
local y se guarda solo por acción del usuario.

## Qué se guarda

- La aplicación nativa guarda `tasks.db` en `$XDG_DATA_HOME/dla`.
  El servicio anterior usa `$XDG_DATA_HOME/gdrive-downloader`. Si no
  se define esa variable, la base es `~/.local/share`. El lanzador
  admite otro directorio de datos mediante `--data-dir`.
- SQLite conserva las fuentes, destinos, preferencias, selección,
  historial, validadores y huellas que permiten recuperar proyectos.
  Un enlace firmado o una clave de recurso de Drive puede aparecer en
  la base. La base usa modo `0600` en Linux. Sus archivos auxiliares
  y copias de seguridad deben mantenerse privados.
- La interfaz local usa un token. El servicio guarda ese token en el
  archivo privado `app-token`. La ventana nativa genera uno para la
  sesión. Una clave opcional de la API oficial de Drive se lee desde
  el archivo privado indicado al iniciar y se usa con Google.
- Los archivos terminados y los parciales se guardan en el destino.
  La aplicación conserva el historial y el estado local hasta que se
  retiran sus datos. Desinstalar el programa conserva las descargas
  y la base. Para retirar todos los datos, cerrar DLA y gestionar
  por separado su directorio de datos, copias y carpetas de destino.
  Borrar el historial local por esa vía elimina la capacidad de
  continuar los proyectos que dependan de él.

## Qué contiene cada exportación

- **Ajustes → Exportar diagnóstico** guarda `dla-support.json`.
  Incluye las versiones de aplicación y esquema, la plataforma,
  recuentos por estado y frecuencias de códigos conocidos del
  catálogo. Omite identificadores, URLs, nombres, rutas, huellas,
  tokens, marcas de tiempo y mensajes libres. Los estados
  desconocidos se agregan a `other`. El informe contabiliza filas
  guardadas, incluidas las históricas.
- El plan y el informe completo de grupo describen archivos concretos
  y pueden incluir nombres relativos o huellas. Revisarlos antes de
  compartirlos. El informe de diagnóstico basta para comunicar
  recuentos y códigos a soporte.
- Una copia de SQLite conserva el estado completo para restaurarlo.
  Se mantiene en privado junto con las copias generadas en migraciones.

El botón de exportación solicita un permiso de descarga mediante
`POST /api/support/export-ticket`. La sesión local autenticada obtiene
una cookie con alcance para ese único archivo. El permiso caduca a los
60 segundos y solo se usa una vez. El navegador o la ventana nativa
reciben `dla-support.json` como adjunto. La consulta autenticada
`GET /api/support` sigue disponible.

Una prueba con 20.001 filas, una URL firmada ficticia, un estado
desconocido y mensajes privados comprueba que el JSON conserva solo
sus campos y etiquetas previstos. En Ubuntu con el Debian `integration54`,
el informe guardado desde el selector nativo coincidió con los recuentos
de un lote de prueba. El JSON omitió sus identificadores, nombres, enlaces,
ruta de destino y parámetro de acceso.

En una prueba con un vector DASH público, el archivo de soporte
registró el fallo de configuración sin incluir la URL, su parámetro
de prueba, el identificador del proyecto ni el permiso de descarga. El plan
exportado también omitió el enlace y las claves. Los dos informes
se comprobaron con el manejador HTTP de DLA.
