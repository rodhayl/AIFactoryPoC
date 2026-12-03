# Recuperación explícita de un rechazo local previo al journal

Sólo para el propietario `local_agent_bridge` existente. No sirve para HTTPS,
para un prompt incierto después del claim, para cambiar de hilo o para reparar
un journal perdido/restaurado. No llama a un modelo, no envía prompts, no crea
recibos ni declara aceptación. La primera entrega posterior sigue siendo tarea
de la misma cola, con identidad, disponibilidad, STOP/pausas, scopes, dependencias
y reservas normales.

Se requiere continuidad del journal y del owner acreditada, sin restauraciones o
manipulación manual de diarios: la aplicación no puede demostrar la integridad
histórica de una copia antigua introducida por un administrador privilegiado.
El operador debe conciliarla antes. Para j5ef6e82ebe se contrastaron owner/id y
todos los comandos originales con la copia verificada007; no se restauró nada.
La huella física del journal queda fijada también para la recuperación pendiente.

## Procedimiento mediante el supervisor existente

Conservar preimagen y backup coherente. Parar sólo el controlador AIO por su
mantenimiento existente, dejando Herdr y su agente vivos. El helper toma el mismo
`orchestrator.lock` sin crearlo, truncarlo o borrarlo; rechaza el controlador vivo.
No arrancar otra instancia web/dispatcher para ejecutar el helper.

```text
<venv existente>/bin/python -m orchestrator.local_queue_recovery \
  --config <TOML real de la instancia> --job-id <ID original>
```

La inspección devuelve IDs y `snapshot_sha256`, sin payloads, nonce o secretos.
Revisar el intento y aplicar explícitamente esa misma instantánea:

```text
<venv existente>/bin/python -m orchestrator.local_queue_recovery \
  --config <TOML real de la instancia> --job-id <ID original> \
  --recover --expected-sha <snapshot_sha256>
```

Comprueba propietario/conversación nativa exactos (puede estar working: eso no
lo declara libre), contrato del job/dispatch, ausencia del claim, de recibos
incluso inválidos, de otras intenciones ejecutadas, de otro turno pendiente del
journal y posesión exacta de las reservas del intento incierto. Un cambio,
resultado, claim o duda bloquea la recuperación. No se fuerza una excepción.

Una sola transacción de la DB de aplicación guarda `local_preclaim_recovery` en
la tabla intents existente, con instantánea completa del intento/remote previo,
fechas, digest, autor y contador. No cambia ni crea filas del journal o dispatch.
Conserva attempts, IDs, nonce, revisión, prioridades, decisiones y aceptación.
Únicamente vuelve send_prompt a planned y el mismo job a queued, conserva el
sent_at anterior en el historial y libera las reservas de ese job demostrado
no entregado. No libera reservas ajenas ni dependencias.

La repetición del mismo SHA sólo consulta el efecto administrativo ya registrado,
incluso después de un reinicio o de recibir el resultado; no vuelve a reservar,
reenviar o liberar otro turno. Un fallo transaccional conserva todo el estado
anterior. Una observación pasiva del antiguo NOT_FOUND no deshace la recuperación.

Arrancar de nuevo sólo AIO. Mientras su propietario esté trabajando, la cola no
lo interrumpe. Cuando quede libre, reserve_next elegirá el job normal: reutiliza
el mismo dispatch/key y únicamente puede llamar al puente si conserva el permiso
durable, el contador siguiente y todas sus reservas. Si ya existe cualquier
claim, no repite la llamada. El contador mantiene el rechazo anterior (p.ej.1) y
cuenta la primera entrega como el siguiente intento (2); eso no son dos prompts.
Una nueva caída antes del claim exige otra inspección y decisión explícitas.

La GUI muestra queued y el diagnóstico histórico separado, no éxito técnico.
El recibo nativo correlacionado futuro se procesa por el mecanismo habitual;
terminar/liberar el turno no acepta la entrega ni satisface dependencias.
Una reversión de código jamás restaura datos antiguos sobre esta intención ni
sobre los efectos posteriores; si hay que volver a c79, conciliar la recuperación
pendiente antes de permitir otra entrega. El lookup retenido antiguo sigue
impidiendo un envío duplicado, pero no sabe avanzar esta recuperación nueva.
