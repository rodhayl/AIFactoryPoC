# Datos inválidos en la cola: aislamiento antes de reservar

Un destino cuyo JSON no sea un objeto, o unas dependencias que no sean una lista de identificadores de tarea, impiden admitir **ese encargo**. Si falta la revisión de tarea fijada por el encargo, tampoco se interpreta como ausencia de dependencias. La cola sigue comprobando los candidatos posteriores por prioridad y antigüedad.

## Defecto reproducido

Sobre 99b7a1d, `target_json=[]` llegaba a `resources()` y provocaba `AttributeError`, abortando toda la transacción de admisión. Un encargo sano posterior no se reservaba. Un JSON de dependencias malformado también abortaba la comprobación; un objeto vacío `{}` era peor: su iteración vacía se trataba como ninguna dependencia y el encargo se reservaba.

Ahora se rechaza la forma inválida antes de reservar. No se convierte ningún dato ilegible en una lista vacía, no se inventa una identidad y no se usa Herdr local como sustituto de un destino remoto inválido.

## Qué se conserva

- El encargo sigue `queued`, con el mismo ID, revisión fijada y bytes de destino/dependencias.
- No cambian instrucciones, intentos, envíos, decisiones, resultados, programaciones ni ocurrencias.
- No se eliminan reservas existentes ni se da por terminada una ejecución incierta. La capacidad global sigue contando a sus propietarios antes de comprobar candidatos.
- Sólo se escribe `status_detail`, su fecha de actualización y un evento fijo `admission_error` cuando cambia el aviso. No se guarda el texto de la excepción ni el JSON dañado. Son observaciones de diagnóstico, no una nueva revisión de la tarea.
- El aviso se deduplica en la misma transacción SQLite, también entre conexiones concurrentes y reinicios. Una corrección explícita posterior permite volver a evaluar el mismo encargo; el código no la realiza automáticamente.

El bloqueo por dependencias válidas todavía no satisfechas conserva su política. La aceptación humana opt-in, la vigencia remota, la pausa, exclusiones de trabajos aún activos, reservas de recursos, orden de prioridad y límite de admisión no se alteran. Las tareas heredadas sin `task_id` mantienen el comportamiento anterior; un encargo que sí referencia una revisión inexistente queda sin reservar.

## Alcance y límites

Esta corrección es de admisión en `DB.reserve_next`, no del reloj, la recuperación del grafo, la presentación web ni la reparación de la base. No añade configuración, schema, proveedor ni gasto. Se aplica antes de cualquier envío.

Errores SQLite, incluida una escritura fallida del diagnóstico, **siguen propagándose y revierten la transacción**. No se convierten en un defecto de datos aislado ni en una admisión correcta. Una base inaccesible o persistencia global fallida puede seguir deteniendo la cola. No se promete recuperación ante toda corrupción posible ni exactly-once remoto.

La pantalla que no pueda interpretar un registro conserva su dependencia de presentación propia; este cambio no acredita una GUI tolerante a cualquier JSON dañado. La comprobación usa SQLite real y datos de prueba aislados, sin Herdr/proveedores, host del usuario ni despliegue. La instalación y QA anteriores no se sustituyen por estas pruebas.
