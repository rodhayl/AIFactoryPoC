# Diagnóstico operativo de cola y recuperación (F4.1)

La página **Operación** existente conserva la pausa/reanudación y el reloj. Añade
una lectura local de la misma cola, no otro planificador ni un segundo registro.
El diagnóstico no consulta Herdr, máquinas, Git, proveedores o checkpoints vivos.
Abrirlo y ver su JSON no envía, acepta, cancela, reintenta ni libera reservas.

## Encontrar el paso necesario

1. Abrir `/operation` y, si procede, filtrar por proyecto. Primero aparecen
   bloqueos, incertidumbre, decisiones y errores activos, después cola y actividad,
   después fallos terminados y el resto del historial. Cada página muestra 25.
2. Cada ejecución enlaza a su decisión, bloqueo, salida o historial existente.
   Las dependencias apuntan a su última ejecución; las reservas, a su propietario.
   Se reutiliza `wait_explanation.explain`, incluida la regla única de cierre de
   `DB.dependency_succeeded`. No se decide una elegibilidad alternativa.
3. **Reconstruir esta ejecución** abre `/diagnostics/jobs/<id>`. Muestra proyecto,
   agente, tarea/revisión, estado fechado, duraciones y aceptación local actual
   cuando el módulo F1C está integrado. Una aceptación pendiente o desactualizada
   tiene enlace al formulario actual, no se acepta desde esta página.
4. La referencia Herdr se muestra sólo si el nombre guardado en la intención
   coincide exactamente con el nombre del agente/proyecto de esa ejecución.
   No se sustituyen datos históricos por la conversación o terminal actuales.
5. La traza muestra 100 eventos por página, con IDs, fechas y fases. Agrupa
   repeticiones consecutivas sin perder su recuento. **Eventos anteriores** usa
   un cursor por ID; un evento nuevo no desplaza el corte de la página siguiente.

`/api/diagnostics/jobs/<id>` entrega la misma página como JSON estructurado,
versionado (`schema_version: 1`) y sujeto al mismo guard de acceso privado.
No hay endpoint POST diagnóstico. El enlace `/diagnostics` es un alias de lectura
para Operación; no añade otra entrada de navegación.

## Privacidad y significado

- Se omiten textos libres de eventos, instrucciones, títulos, errores completos,
  salida, recibos, nonces, URLs, sockets y conexiones. Tipos de evento y categorías
  de error salen de un vocabulario fijo. Un tipo desconocido se muestra como otro
  evento, no se refleja su texto. Las notas/criterios de aceptación no se exportan.
- Los IDs de registro permiten volver a la evidencia privada original. El JSON
  no es una copia integral de soporte ni un paquete de evidencias. Compartirlo
  fuera de los destinatarios autorizados no queda autorizado por esta función.
- Envío incierto, publicación CONTROL y éxito técnico no se convierten en éxito
  de la tarea. Un estado terminal con intención de envío incierta se señala como
  contradicción que requiere conciliación, nunca como permiso para reenviar.
- Se muestran hechos guardados y observación local del reloj, no prueba de que un
  proceso remoto esté activo o muerto. Habilitar la cola tampoco prueba que el
  despachador esté trabajando. No se ha instrumentado un heartbeat nuevo.
- Los recuentos abarcan todo el filtro, no sólo la página. Activas incluye estados
  que conservan recursos, también bloqueos e incertidumbre. Fallos y media son
  históricos; no hay una ventana temporal ni un SLA implícitos. La incertidumbre
  incluye estados inciertos y una intención `send_prompt=uncertain`, sin duplicar.
- La duración media va de `sent_at` a `finished_at`; descarta fechas ausentes,
  negativas, invertidas o futuras. La espera de cola va de creación a reserva,
  o a esta lectura si sigue en cola. Las lecturas no modifican esas fechas.

## Recuperación

No borrar registros, nonces, decisiones o checkpoints para hacer parecer nuevo un
intento. Consultar primero el paso señalado y conciliar los efectos. La pausa de
cola no detiene escritores y no produce una copia consistente. El ensayo offline
F4.2, cuando esté integrado, se documenta en `BACKUP_RECOVERY.md`; este bloque no
lo ejecuta ni añade controles de restauración, reinicio o liberación manual.

## Evidencia y límites

Pruebas de SELECT-only con authorizer SQLite, ausencia de red/Herdr al GET,
privacidad, paginación, agrupación, métricas completas/filtradas, fechas inválidas,
CSRF/identidad conservados, estados contradictorios y enlaces HTTP reales.
Fixtures DOM reproducibles con dispatcher inerte. Compatibilidad F1C comprobada
con aceptación pendiente/vigente/desactualizada y dependencia realmente bloqueada.
No es una validación de agentes externos, instalación, Windows ni aceptación real.
No cambia el esquema o los escritores de eventos existentes: la estructura y
las categorías nuevas son una proyección conservadora de registros preservados.
