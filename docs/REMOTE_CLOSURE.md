# Cierre remoto con evidencia

`RemoteClosureStore` es un registro de evidencia y revisión en SQLite. No ejecuta
agentes, no hace red, no publica Git y no llama al lector CONTROL. No sustituye
el backlog canónico ni cambia la regla de dependencias de los jobs históricos.

## Identidad y retorno

`register_dispatch(identity)` fija una identidad inmutable con `machine_id`,
`project_id`, `agent_id`, `thread_id`, `task_id` y `dispatch_id`. El transporte
responsable debe comprobar esas identidades antes de llamar al registro. Cuando
el envío es CONTROL añade `control_sha256`. Si el hash no existe hasta publicar,
el manager espera el retorno autenticado y ligado al journal durable del envío
antes de registrar esta identidad; no se acepta un hash arbitrario de una
conversación o una captura. Después del registro no se puede cambiar el vínculo.

`record_receipt(identity, receipt)` requiere este formato cerrado:

```json
{
  "schema": "aiorq-remote-receipt/1",
  "receipt_id": "receipt-1",
  "sequence": 1,
  "identity": {
    "machine_id": "m1", "project_id": "p1", "agent_id": "a1",
    "thread_id": "thread-1", "task_id": "task-1", "dispatch_id": "dispatch-1"
  },
  "technical_status": "succeeded",
  "summary": "Resumen del resultado comunicado",
  "evidence": [],
  "control": null
}
```

Los estados técnicos son `queued`, `running`, `blocked`, `succeeded`, `failed` o
`unknown`. Cada evidencia tiene exactamente `id`, `kind`, `sha256` y `content`.
`kind` admite `result`, `tests`, `implementation`, `control_receipt`, `capture` o
`diagnostic`. Los dos últimos son observaciones y nunca bastan para aceptar
el cierre, aunque por error llegaran con estado técnico `succeeded`. El hash
SHA256 se comprueba contra los bytes UTF-8 retenidos de `content`. No se siguen
URLs ni rutas suministradas por el recibo. Máximo: 32 evidencias, 128.000 bytes
por contenido y 262.144 bytes para el JSON canónico completo; un exceso produce
un error, no una truncación que parezca evidencia completa.

El hash prueba integridad, no verdad ni autoría. El transporte autentica el
origen; el operador revisa el significado. `succeeded` debe provenir del
verificador técnico del puente, no inferirse de `idle`, `done`, una captura,
un mensaje de éxito o la recomendación de Jev.

## Tres hechos distintos

1. **Ejecución técnica:** el estado comunicado en el recibo.
2. **Ciclo CONTROL del propietario existente:** `OBSERVED`,
   `ACCEPTED_PENDING` y `FINISHED`. Ninguno equivale a aceptación del resultado.
3. **Revisión del operador:** `NOT_REVIEWED`, `ACCEPTED` o `REJECTED`.

Para una identidad con CONTROL, `control` contiene exactamente `state`,
`control_sha256`, `acceptance_id`, `executor_id`, `receipt_sha256` y `declaration`.
Al observar sólo el CONTROL, los cuatro últimos campos son nulos. La aceptación
requiere IDs del propietario y aceptación, pero no recibo/declaración. El cierre
requiere `whole-assignment-completed` y el hash de una evidencia retenida
`control_receipt`, distinto del hash del propio CONTROL. Una aceptación no puede
cambiar de propietario/ID ni volver a `OBSERVED`; un `FINISHED` conservado no
puede cambiar a otro recibo o retroceder. Es una proyección validada del ciclo,
no autoridad para ejecutar `check`, `accept` o `finish` ni garantía semántica de
que la declaración del propietario sea cierta.

## Aceptación y dependencias

`accept(dispatch_id, revision, by, evidence)` registra la revisión explícita del
operador autenticado. `evidence` es un texto obligatorio que explica qué comprobó;
no un booleano del modelo. El handler de aplicación debe proporcionar `by`
desde su contexto autenticado, no desde un recibo remoto. Se exige la revisión
vigente, éxito técnico, evidencia retenida íntegra y, para CONTROL, `FINISHED`.
`reject` registra el rechazo sin convertir un éxito técnico en fallo técnico.

El panel de trabajos remotos ofrece ambas decisiones mediante el manager:
aceptar o registrar rechazo, incluida la retirada de una aceptación anterior.
La identidad conservada se valida antes de la decisión; la revisión, explicación
y confirmación siguen siendo obligatorias. Un rechazo no deshace sucesores ya
enviados. Si la decisión quedó guardada y falló su proyección, se informa de ese
resultado parcial, sin afirmar que se revirtió. Véase paridad de la GUI.

`dependencies_ready(dispatch_ids, project_id)` requiere cierres aceptados de
cada despacho exacto en el mismo proyecto. No usa el último éxito de una tarea ni
libera dependencias por publicar, acabar técnicamente o recibir un consejo. El
manager debe usar esta comprobación inmediatamente antes de iniciar un despacho
remoto dependiente. Una lista vacía no añade una dependencia. Registros ausentes,
recibos corruptos o una marca de aceptación sin decisión durable no bastan.

`record_advice` conserva un consejo ligado a un hash de recibo existente. No
cambia revisión, ejecución, aceptación ni dependencias. Una nueva evidencia
vuelve la aceptación a `NOT_REVIEWED` y muestra el consejo anterior como obsoleto.
No se hacen llamadas al modelo automáticamente.

## Caídas y repetición

Identidad, secuencia, recibos, estados y decisiones se guardan con transacciones,
WAL y sincronización FULL. Reiniciar sólo abre el mismo registro: no crea ni
reenvía trabajo. Un recibo idéntico repetido conserva revisión y aceptación; el
mismo ID con contenido diferente o una secuencia atrasada se rechaza. Una
aceptación repetida tras perder la respuesta devuelve la misma decisión, si no
cambió el recibo. Revisiones obsoletas no pueden aceptar evidencia posterior.

Estos tests son sintéticos y aislados. No acreditan instalación, conectividad
real, cierre CONTROL real, permiso para publicar o aceptación global del usuario.
