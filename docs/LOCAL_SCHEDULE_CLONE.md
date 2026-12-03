# Clonar una programación local

`/schedules` y el detalle de una programación ofrecen **Clonar**. El editor abre
una copia de la revisión actual, no otra versión del mismo ID. Reutiliza el
formulario, validación, vista previa y `scheduling.create` existentes.

- Guardar crea **otra tarea y otra programación**, ambas en revisión 1. La
  programación nueva queda **siempre pausada**, aunque el original esté activo o
  un formulario alterado envíe `activate=1`. Reanudar utiliza después el control
  existente. No se materializan ocurrencias, crean jobs ni despierta el dispatcher
  al clonar. Una fecha prevista guardada no es un envío.
- Se copian objetivo, instrucciones, criterios, prioridad, dependencias, requisito
  de aceptación, horario y destino. El editor permite modificar la copia y elegir
  otro proyecto/agente ya configurado. Una conversación fijada se conserva con su
  identidad exacta, sin recapturar Herdr; cambiar su proyecto o agente exige elegir
  otro destino. Fijar una conversación nueva mantiene la comprobación existente
  entre vista previa y guardado.
- Las dependencias siguen apuntando a las mismas tareas, no a sus copias. La tarea
  nueva no existe todavía en el catálogo y no puede seleccionarse a sí misma. Se
  permite elegir el original como dependencia porque es una tarea distinta. Las
  dependencias desconocidas se conservan visibles y bloquean el guardado, como
  en el formulario existente. No se hereda ninguna aceptación ya concedida.
- No se copian ejecuciones, ocurrencias, intenciones, recibos, decisiones de
  aceptación ni historial. Nada del original se reescribe ni cancela. Un evento
  en la copia identifica el origen y su revisión.
- **Vista previa**, **Volver a editar**, recargar y **Cancelar copia** no escriben
  registros de trabajo. Cancelar vuelve al original. Los borradores están
  separados por pestaña, origen y solicitud, y no sustituyen los de Nueva o Editar.
  Un POST corregido sigue ganando a un borrador antiguo. Guardar descarta sólo el
  borrador que produjo esa copia.
- La URL del editor incluye una clave estable de solicitud (no es una credencial).
  La clave persistida está separada por origen. Reenvíos y guardados concurrentes
  de la misma solicitud devuelven la misma copia; otra apertura de **Clonar** es
  una copia intencionadamente independiente. Si el original cambia durante la
  edición, se rechaza con 409, conservando los valores. La comprobación final de
  revisión y creación se hace en una misma transacción. Un reenvío de una copia
  ya guardada sigue deduplicándose aunque el original haya cambiado después.
- Un horario agotado puede copiarse pausado para editarlo. Un horario no
  interpretable no se sustituye por valores por defecto. La ruta general de un
  origen remoto abre su clonador remoto ya existente; los POST locales no lo
  clonan ni editan. El contrato remoto permanece sin cambios.

## Evidencia y siguiente aceptación

`tests/test_local_schedule_clone.py` cubre HTTP y SQLite reales con estado
sintético, Herdr simulado y dispatcher inerte, incluidos tipos temporales,
aceptación retenida, fuente concurrentemente modificada, idempotencia, historial,
dependencias, destino fijado, proyecto alternativo autorizado y separación remota.
`tests/export_local_clone_dom.py` y `tests/test_local_clone_dom.cjs` comprueban
borradores, vuelta, aislamiento, botones y descarte con HTML servido y `app.js`
reales. jsdom no acredita geometría, navegador nativo ni aceptación Windows.

Antes de aceptar la siguiente instalación Linux: abrir Clonar desde la lista y
el detalle, cambiar la copia, previsualizar/volver/cancelar, guardar pausada,
verificar IDs distintos e historial original intacto y reenviar la confirmación.
Revisar que no se genere ninguna ejecución de la copia hasta usar Reanudar de
forma explícita. La campaña Windows posterior debe comprobar los mismos
recorridos de navegación y borradores en el navegador nativo. Esta entrega no
instala, publica, activa servicios ni contacta agentes reales.
