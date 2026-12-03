# Aislamiento de fallos al materializar programaciones

Alcance: F1B.3/F1B.4 y recuperación F4.3. El reloj sigue siendo el existente;
no hay nuevo despachador, configuración, esquema, gate ni adaptador.

## Problema reproducido

En la base `8dc7496`, una excepción de `_fire` interrumpe el lote ordenado por
fecha. El mismo primer horario inválido reaparece en cada pulso y deja sin
materializar los horarios sanos posteriores. Además, un trabajo que ya se haya
encolado antes de ese fallo no provoca el `on_enqueue` de ese pulso.

## Comportamiento corregido

- Cada `_fire` conserva su transacción de ocurrencia, trabajo y próxima fecha.
  Una excepción ordinaria se aísla a ese horario y el reloj comprueba los demás.
- El horario fallido no se pausa, termina, salta, borra ni adelanta. No se
  retocan tareas, revisiones, trabajos existentes, decisiones, intentos o reservas.
- Se intenta guardar un evento `schedule_error` fijo en el historial del
  horario. No incluye contenido de datos ni texto de excepción. Las observaciones
  consecutivas se deduplican transaccionalmente, también tras reinicio. Un fallo
  de este aviso no impide intentar los otros horarios ni oculta el error del pulso.
- Los trabajos sanos confirmados despiertan el despachador una vez. Sólo ese
  despachador puede enviarlos, con sus reglas existentes.
- `tick` sigue fallando explícitamente si hubo errores: ahora lanza
  `ScheduleTickError` (subclase de `RuntimeError`) después de comprobar el lote y
  despertar por trabajo confirmado. **Un error del pulso no significa que ningún
  horario haya avanzado.** Un llamador no debe borrar ni reconstruir ocurrencias.
- `_safe_tick` conserva un aviso de fallo parcial sin traceback ni datos brutos.
  Se borra tras un pulso sano. `last_tick` acredita el pulso comprobado, no que
  todas las programaciones hayan tenido éxito.
- El siguiente pulso vuelve a intentar los horarios que siguen vencidos, por la
  misma cadencia existente. Tras una corrección válida, la política original de
  tolerancia/consolidación determina qué ocurre: no se reconstruyen todos los
  vencimientos perdidos ni se amplía su tolerancia.

## Límites

No se reparan datos corruptos ni se promete que las pantallas de edición/listado
puedan abrir datos dañados. El evento queda en SQLite para diagnóstico autorizado;
no es una nueva herramienta de reparación. Una caída global de la base, un bloqueo
indefinido dentro de `_fire`, o un fallo del callback del despachador requieren su
tratamiento operativo: no se crean workers ni timeouts nuevos. `BaseException`,
incluidos `KeyboardInterrupt` y `SystemExit`, no se absorbe. El detalle de errores
globales de `_safe_tick` no se cambia en esta corrección.

Pruebas con SQLite y reloj controlado cubren corrupción antes/después de un
horario sano, rollback a mitad de creación, persistencia del aviso fallida,
reinicio/concurrencia, recuperación, tolerancia vencida y reservas existentes.
No acreditan agentes reales, aceptación nativa, instalación ni despliegue.
