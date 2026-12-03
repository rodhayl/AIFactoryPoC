# Aclaraciones factuales cooperativas por GUI y Git

Esta función es un protocolo AIO para **trabajos futuros que voluntariamente usan
el helper** descrito en [CLARIFICATION_IO.md](CLARIFICATION_IO.md). No es una API
para responder a una pregunta nativa de Codex/Herdr. No introduce texto ni teclas,
no crea una sesión o encargo y no puede resolver retrospectivamente el diálogo
nativo pendiente de AIO012. Confianza de carpeta, permisos, aprobaciones de
seguridad, credenciales y compromisos fuera del encargo siguen sus controles.

El helper publica una pregunta factual inmutable dentro del trabajo original y
espera la respuesta. El monitor existente observa ID, hash, texto y estado. El
mismo canal autorizado deposita una respuesta que el **mismo helper** lee dentro
del turno original. No hay otro vigilante, reloj, notificador ni agente.

## Operador: recorrido completo

En **Máquinas → Trabajos** una pregunta `PENDING` de un puente compatible muestra
el formulario. Revisa pregunta e identidad, introduce sólo datos del alcance ya
autorizado y confirma que no son nuevos permisos ni otro encargo. El POST vuelve
a comprobar CSRF, revisión, hash/ID de pregunta, identidad del trabajo, capacidad,
allowlist, admisión/STOP y pausas. Cancelar/recargar y GET no depositan nada.

Un conflicto conserva el borrador y su revisión original; no sustituye los datos
por otra pregunta. Los posibles secretos no se vuelven a mostrar. El servidor
limita a 8000 bytes UTF-8, rechaza texto vacío y controles Unicode salvo LF/tab.
El filtro de secretos es una defensa adicional, no prueba que cualquier texto
sea inocuo: no incluyas contraseñas, tokens, datos de pago ni correlación privada.
La etiqueta factual no autoriza instrucciones de terceros ni hace al agente
aceptar una aprobación. El agente mantiene las instrucciones y controles originales.

- `AVAILABLE`: depósito confirmado, todavía no acredita lectura por el helper.
- `READ`: el helper leyó la misma respuesta; no acredita ejecución posterior.
- `UNCERTAIN`: intención retenida; consultar el mismo retorno, **no reenviar**.
- `BLOCKED` central: rechazo demostrado antes del transporte. Sólo una acción
  explícita puede repetir la **misma clave y texto** tras comprobar el estado.
- `UNKNOWN`/estado ilegible: sólo diagnóstico; no se inventa una pregunta.

Un doble POST o replay devuelve la intención retenida antes de considerar una
revisión posterior. Claves nuevas no eluden la unicidad `(dispatch, question_id)`.
La intención se guarda antes del transporte. La respuesta privada no se guarda
como texto en el audit central; sólo su SHA256 exacto e identidad. Un ACK tardío
se concilia sin degradar `READ` a `AVAILABLE` ni liberar reservas. Un audit de
aclaración ilegible no oculta el recibo original ni se borra para reintentar.

## Entrada Git append-only

Añadir una solicitud nueva al **mismo manifiesto autorizado** conservando todas
las anteriores sin cambios:

```json
{
  "request_id": "answer-existing-job-001",
  "kind": "clarification_answer",
  "original_request_id": "existing-work-001",
  "dispatch_id": "remote-IDENTIDAD_ORIGINAL",
  "question_id": "question-existing-source",
  "expected_question_sha256": "HASH_SHA256_OBSERVADO_DE_64_HEX",
  "answer_text": "Dato factual ya autorizado, sin secretos.",
  "confirmation": "factual_within_authorized_scope"
}
```

Los valores del ejemplo son marcadores, no un envío utilizable. `question_id`
acepta `[A-Za-z0-9][A-Za-z0-9_-]{0,99}`. Sólo se acepta la ejecución original
admitida por ese canal, con autorización actual compatible y el mismo destino.
La respuesta no crea una fila de trabajo ni otra reserva. `answer_id` se deriva
del canal/request_id existente; una respuesta perdida se concilia con esa misma
clave. El tick no reintenta un depósito bloqueado o incierto ya registrado.

El texto aparece en la **rama privada de entrada**, destinada a ese propietario;
no debe contener secretos. Los recibos de salida muestran hashes/estados, no el
texto de respuesta ni nonces/rutas privadas. La pregunta factual sí es visible al
operador y al mismo canal. Sólo escritores autorizados deben poder publicar allí;
un mensaje externo no obtiene autorización por figurar en Git.

## Transporte y compatibilidad

Operación `answer_clarification`; payload exacto:
`dispatch_id, question_id, expected_question_sha256, answer_id, answer_text`.
`command_id = idempotency_key = answer_id`. La capacidad
`clarification_supported`/`clarification_schema` se deriva del adaptador; no cambia
el hash del binding ni añade permisos a configuración. No se hace fallback a un
prompt nativo cuando falta la capacidad o el contexto cooperativo original.

Las tablas/archivos son aditivos y conservan trabajos, configuración y diarios.
Instalar no activa un trabajo anterior ni crea una pregunta de prueba. Mantener
el servicio y los proyectos existentes por el procedimiento de mantenimiento.
Pruebas locales con transporte interceptado y propietarios inertes acreditan el
contrato, no un agente real. El primer uso real debe ser una aclaración necesaria
del trabajo autorizado, no otro encargo fabricado para demostrar actividad.

### Conciliación entre preguntas sucesivas

El retorno también puede incluir `clarification_answers` (hasta 50 ACK públicos
por página), `clarification_cursor` (hasta 256 caracteres) y
`clarification_has_more`. Es un cursor independiente del retorno/log original.
Sólo ACK exactos del mismo despacho, ID y hashes se aplican a intenciones propias.
Una página ilegible no avanza ese cursor ni oculta el recibo original. Al terminar
las páginas, el siguiente sondeo comienza otra vez en vacío para detectar lecturas
tardías. Esto permite conciliar una respuesta cuyo ACK se perdió aunque el helper
ya haya leído y publicado la siguiente pregunta, sin volver a depositar texto.
