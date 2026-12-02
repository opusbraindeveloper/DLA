# Fuentes correspondientes a los componentes

La herramienta `packaging/native-linux/source_bundle.py` verifica los
índices firmados de Ubuntu y coteja los hashes de los archivos fuente con
esos índices. Usa la versión que corresponde al inventario del paquete.

La herramienta recibe por separado el inventario, los índices, los
archivos fuente y los datos de procedencia de certifi. Consulta
`python3 packaging/native-linux/source_bundle.py --help` para indicar
sus ubicaciones mediante argumentos. Crea el archivo de salida en una
ruta nueva y verifica sus miembros antes de cerrar.

`certifi-source-match.json` registra los datos de procedencia usados para
cotejar el archivo fuente de certifi.
