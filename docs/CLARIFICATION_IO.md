# Aclaraciones factuales cooperativas dentro del mismo job

Esta capacidad transporta **datos ordinarios**, no permisos ni instrucciones nuevas.
No es una API de respuestas a preguntas nativas de Codex/Herdr. No usa teclas,
`agent_prompt`, otro job, otra sesión, ni libera una reserva o acepta la entrega.
Trust, login, permisos, seguridad, compras, pagos y aprobaciones permanecen en
su interfaz nativa y requieren el procedimiento humano correspondiente.

## Adopción

Sólo un **nuevo despacho** Herdr autorizado prepara un contexto privado inmutable
y añade al prompt un comando explícito del helper. Es aplicable al puente remoto
y al adaptador local SameQueue, que conserva su job principal. No se crean
contextos al observar resultados ni se adapta un job histórico, incluido 012.
El modo CONTROL no anuncia esta capacidad.

`clarification_supported: true` y
`clarification_schema: "aiorchestrator-clarification/1"` son capacidades derivadas
de la autoridad de despacho/retorno y del relevo ya configurados. No cambian
`Binding.operations`, `binding_hash`, configuración ni permisos. La prueba de
capacidad del mantenimiento compara estos mismos campos derivados.

## Recorrido nativo

El productor incluye la ruta real del intérprete, helper y contexto:

```text
python -I -B clarification_io.py --context <contexto-privado> ask --question-id pregunta-1 --text "Dato factual que falta" --wait
python -I -B clarification_io.py --context <contexto-privado> read --question-id pregunta-1 --wait
```

La primera llamada conserva una pregunta JSON correlacionada. `--wait` consulta
el archivo de respuesta en el mismo tool call, sin otro despachador ni llamadas
al modelo. Sin `--wait`, PENDING sale con código 3 y permite trabajar en algo
independiente. Una respuesta sale con código 0. Un estado no verificable sale
con código 2 y conserva evidencia; no autoriza repetir efectos. Una pausa puede
terminar la espera con este estado, tras lo cual se consulta el mismo ID.

Una pregunta posterior requiere que la anterior haya sido leída. El mismo ID
con el mismo texto es idempotente; el mismo ID con otro texto se rechaza. No se
reescriben preguntas, respuestas ni recibos. No se escribe el recibo final del
trabajo mientras se espera una aclaración.

## Identidad y privacidad

Los archivos están en `.orq/results/clarifications/<job_id>/`, directorio privado
0700 y archivos 0600, sin enlaces simbólicos ni enlaces duros. El contexto liga
job, nonce, dispatch, proyecto, agente, hilo, tarea/revisión, hashes exactos de
criterios y destino, binding y archivo SQLite original (ruta/dispositivo/inodo).
Estos campos se toman de los registros existentes, no de datos inventados.

El helper abre esa DB en modo de sólo lectura y verifica identidad, estado
activo, cancelación y pausa antes de publicar una pregunta, depositar una nueva
respuesta o consumirla. Un recibo final, incluso inválido, impide continuar.
El adaptador también vuelve a comprobar la identidad Herdr real y que no esté
`blocked` inmediatamente antes de depositar. La lectura del helper valida el
contexto durable original; no inicia consultas o procesos Herdr.

La proyección pública contiene sólo esquema, soporte, estado y, cuando existe,
ID/hash/texto factual de la pregunta y ID/hash de la respuesta. Nunca publica
nonce, rutas privadas ni texto de la respuesta. Se rechazan secretos conocidos,
el nonce del job y controles Unicode (categorías C, excepto LF y tab).
El texto se conserva exactamente, sin recorte silencioso, entre 1 y 8000 bytes
UTF-8 y no vacío. El helper devuelve la respuesta privada con
`authority: factual_data_only_not_permission`.

## Wire

Operación `answer_clarification` sobre el transporte autenticado existente.
El sobre mantiene autoridad/máquina/proyecto/agente/hilo originales y
`command_id == idempotency_key == answer_id`. Payload cerrado:

```json
{
  "dispatch_id": "despacho-original",
  "question_id": "pregunta-1",
  "expected_question_sha256": "<sha256>",
  "answer_id": "respuesta-unica-0001",
  "answer_text": "Dato factual ordinario, no autorización."
}
```

- `question_id`: `[A-Za-z0-9][A-Za-z0-9_-]{0,99}`.
- `answer_id`: `[A-Za-z0-9_-]{16,128}`.
- Hash de pregunta: SHA256 de JSON canónico del sidecar íntegro (orden de claves,
  separadores compactos, UTF-8, sin escape ASCII ni valores no finitos).
- Hash de respuesta: SHA256 de **los bytes UTF-8 exactos de `answer_text`**.

ACK cerrado: `schema`, `dispatch_id`, `question_id`, `question_sha256`,
`answer_id`, `answer_sha256`, `answer_state` y `acceptance: NOT_INFERRED`.
`answer_state` es AVAILABLE, READ o UNCERTAIN. READ acredita que el helper
obtuvo el texto y guardó un recibo antes de devolverlo, no que el modelo lo haya
procesado, ejecutado, finalizado el trabajo o recibido aceptación.

## Durabilidad y fallos

El journal existente añade una tabla de intenciones con unicidad por answer_id
y por despacho/pregunta. Registra IN_FLIGHT antes del depósito. El depósito es
inmutable y atómico bajo el mismo lock de archivos que usa el helper. Un ACK
perdido se concilia por el archivo auténtico con el mismo ID/hash/contenido.
Un intento incierto sin archivo sigue UNCERTAIN; **la ausencia no autoriza otro
depósito**, otra clave ni un reintento automático. AVAILABLE y READ no retroceden.
Sólo un rechazo verificado antes de depósito se puede registrar BLOCKED.

La GUI/Git central debe comprobar fuente, binding, pregunta/hash actuales,
confirmación factual, pausas/STOP y estado no terminal antes de enviar. Guardar
la respuesta en el journal central, hacerla disponible y leerla son estados
separados. La publicación Git no prueba entrega al owner. El mecanismo no
resuelve retroactivamente una pregunta nativa ya abierta.

Conservar estos sidecars y el journal con los datos existentes. Un rollback de
código no rebobina respuestas, registros de lectura ni reservas. No editar
archivos manualmente para simular recuperación.

### ACK perdido y pregunta posterior

El retorno conserva además `clarification_answers`: ACK públicos de los archivos
verificados del mismo contexto, sin texto privado. Así, si el helper lee una
respuesta y publica otra pregunta antes del siguiente poll, el ACK anterior no
queda oculto por la nueva pregunta. Central sólo concilia IDs/hashes que ya posee.

El historial usa **su propio** `clarification_cursor` (máximo 256 caracteres),
ligado al hash del contexto y a una posición de secuencia. Cada respuesta contiene
hasta 50 ACK y `clarification_has_more`; no cambia `cursor`/`has_more` de ejecución
o logs. El cliente devuelve ese cursor en el siguiente results/status y, al acabar
la página final, vuelve a vacío para observar lecturas tardías. No crea un reloj.
`clarification_history_state` distingue OK, NONE (job sin contexto) y UNKNOWN.
El historial ilegible o que no cabe en el presupuesto existente del sobre no
reemplaza ni invalida un recibo de ejecución válido; se retiene la incertidumbre.
