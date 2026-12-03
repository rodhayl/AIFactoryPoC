# CONTROL: lectura genérica del estado existente

La página `/projects/<id>/control` sirve para cualquier proyecto configurado con
`mode = "control"` y `control_state`. Reutiliza el estado y los snapshots del
lector que ya gobierna ese proyecto. No importa el nombre del proyecto ni la
ruta de su repositorio. No se incorpora una copia del script ni otro protocolo
de aceptación, espera o finalización.

La integración **no invoca el script**: incluso su operación `check` puede hacer
fetch y persistir observaciones. Tampoco llama a `wait`, `accept` o `finish`,
crea trabajos, modifica recibos, toma propiedad de agentes o mantiene otro
backlog. La consulta Herdr ya existente se presenta separadamente; idle/done no
se interpreta como finalización de CONTROL.

## Configuración existente

```toml
[[projects]]
id = "example"
label = "Proyecto con CONTROL"
path = "/ruta/al/proyecto"
mode = "control"
control_state = "/ruta/al/git-common-dir/lector/state.json"
```

La ruta puede ser absoluta o relativa al proyecto, como antes. En un linked
worktree `.git` suele ser un archivo, no el directorio común: el operador debe
configurar la ubicación auténtica del estado ya mantenido por el propietario.
La web no la busca ni crea estado si falta. Una configuración no concede acceso
nuevo; utiliza permisos de lectura existentes.

## Evidencia y estados

Se proyecta el contrato retenido `data.schema = 1`, envuelto en `data` + `sha256`.
El checksum usa el JSON canónico del productor. Los controles se identifican
por su SHA256, con commit, blob, fecha, aceptación y completion conservados.
Los snapshots están junto al estado, en `<sha256>.snapshot`.

- `OBSERVED`: registro y snapshot CONTROL íntegros, sin aceptación. Acredita
  observación del lector; la ejecución sigue **UNKNOWN**, no «no ejecutado».
- `ACCEPTED_PENDING`: aceptación con ID/propietario/commits según el contrato,
  sin completion. Significa **pendiente de cierre en esta copia**. No demuestra
  que el trabajo nunca arrancó, que siga vivo o que deba repetirse.
- `FINISHED`: aceptación compatible, declaración `whole-assignment-completed`,
  vínculo de recibo y snapshot retenido cuyo hash coincide. Se muestra como
  finalización **declarada por el propietario**, no una evaluación semántica,
  científica ni aceptación global del proyecto.
- `UNKNOWN`: checksum distinto, esquema desconocido, entrada incompatible,
  snapshot ausente/corrupto o recibo no verificable. Nunca se degrada a pendiente,
  no iniciado o completado por la mera presencia de un valor truthy.

Un estado ausente tampoco es una cola vacía. Una copia válida sin registros no
prueba ausencia de trabajo externo. No se deducen fechas recientes ni salud del
lector: la pantalla advierte que muestra datos retenidos, no un sondeo en vivo.
El hash comprueba integridad, no autoría ni verdad. La ruta configurada es la
fuente seleccionada por el operador, no un descubrimiento automático.

Sólo se leen archivos regulares sin enlace final ni hardlinks. El directorio de
estado no puede ser un enlace. El presupuesto de lectura existente de 5 MB se
aplica a cada archivo de esta vista; superarlo produce UNKNOWN, no trunca bytes
ni limita ejecución del proyecto. Los JSON duplicados/no válidos se rechazan.
Nunca se siguen las rutas originales declaradas por un recibo: se verifica su
snapshot retenido. La web no imprime cuerpos de recibos ni metadatos arbitrarios;
los campos conocidos se escapan como texto.

## Pruebas y límite pendiente

`tests/test_control_projection.py` usa **fixtures anónimos**, separados de la
evidencia real. Cubre los tres estados compatibles, UNKNOWN, recibo publicado,
corruptos/ausentes, checksum/esquema, ficheros no regulares, repetición de GET,
dos proyectos sin tratamiento especial y ausencia de mutaciones, procesos,
red, nuevos encargos o prompts.

En la revisión local se leyeron también CONTROL y un recibo auténticos del
proyecto piloto, con bytes y Git blob comprobados. Esos documentos independientes
no son su `state.json`: la lectura y presentación dieron correctamente UNKNOWN,
sin fabricar aceptación ni vincular el recibo a un CONTROL. Los originales y su
prueba permanecen fuera de este repositorio por privacidad.

**Pendiente:** probar la clasificación positiva de controles reales con una
copia auténtica del estado completo y sus snapshots, o en la instalación que ya
pueda leerlos. Responsable: coordinador y propietario del lector existente.
Evento: disponibilidad de esa evidencia o QA del candidato instalado. No generar
recibos, ejecutar CONTROL ni activar un segundo lector para conseguir un PASS.
La pantalla avisa de la conciliación pendiente; no crea automáticamente tareas
en el backlog. Otros esquemas quedan UNKNOWN hasta un adaptador con contrato y
evidencia verificados. No hay despliegue ni adopción del lector acreditados por
estas pruebas locales.
