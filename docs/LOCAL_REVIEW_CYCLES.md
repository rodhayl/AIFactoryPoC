# Ciclos locales de Objetivos supervisados

El operador aprueba la rama de trabajo, los archivos, el ejecutor con su sesión, la prueba de referencia y el plazo antes del primer envío. El registro de pruebas está vacío por defecto. El ciclo admite un escritor Codex nativo local con checkout verificable. La ejecución remota permanece deshabilitada para este modo.

Una prueba se registra en `[[goal_cycle_tests]]` mediante el identificador de proyecto, la ruta y el SHA-256 del verificador, las rutas de entrada y los nombres de los casos. El verificador queda fuera del alcance de escritura del agente. En Linux se ejecuta con Bubblewrap y límites de recursos sobre los archivos del commit que AIO vincula al recibo terminal. Devuelve un booleano por caso. El [verificador de reservas](../tests/fixtures/goal_cycles/verify_booking.py) comprueba que dos solicitudes simultáneas sólo confirman una reserva y que cancelar libera el hueco.

En las nuevas aprobaciones, Codex edita sólo los archivos autorizados y mantiene `.git` en sólo lectura. AIO verifica la base, las rutas y el retorno terminal; crea un commit con autor y committer `AIOrchestrator`, registra el vínculo al intento y verifica ese SHA. La intención persistente y la actualización CAS permiten recuperar el mismo commit tras un reinicio sin volver a enviar. Las aprobaciones anteriores conservan su contrato de entrega.

Cada tarjeta conserva su intento inicial. Un criterio fallido puede generar feedback concreto. El presupuesto compartido permite como máximo dos correcciones en todo el objetivo y respeta cualquier límite inferior por tarjeta. La ficha muestra el límite efectivo y el motivo de parada. Si dos comprobaciones del mismo intento quedan inconclusas, el operador recibe el caso con el intento original. La prueba puede observarse o recuperarse sin enviar otra vez la tarea.

La ficha muestra «Listo para revisión» cuando el coordinador ha comprobado los criterios sobre la versión entregada. La aceptación corresponde al operador y la integración es un paso posterior.

Las [regresiones sintéticas](../tests/test_goal_cycles.py) utilizan un transporte controlado para comprobar la cola, los límites y la ficha. Para reproducir las de esta incorporación, desde un entorno de desarrollo Linux con las dependencias del lock y Bubblewrap operativo:

```sh
python -m pytest -q tests/test_goal_cycles.py -k 'inherited_budget or two_corrections_shared or inconclusive_check_is_bounded or ineligible_draft or operator_approval_readonly_detail'
```

## English

Supervised Goals can verify a local writer's delivered commit against a pinned project test. The operator approves the work branch, writable files, bound native Codex session, test and deadline. Local cycles are off by default. Remote execution is disabled for this mode.

A failed case can trigger targeted feedback. All tasks share at most two additional corrections, subject to each task's existing limit. After two inconclusive checks of the same attempt, the operator sees the reason and the original attempt is retained. A dependent task can proceed once its prerequisites have been verified. “Ready for review” leaves acceptance and integration to the operator.

For new approvals Codex edits files with read-only `.git`. AIO checks the unchanged base, authorized paths and correlated terminal return, then records an AIO-authored commit and verifies that SHA. The persisted intent recovers the same commit across a restart without another dispatch. Existing approvals keep their original delivery contract.

Run `python -m pytest -q tests/test_goal_cycle_commit.py` for commit ownership, scope rejection and crash recovery regressions. These use a controlled transport, not a real agent.

The command above exercises the synthetic queue and UI regressions with a controlled transport. The booking verifier tests cancellation and competing reservations against the submitted Git version.

[Resultado del ensayo nativo y límites de la entrega](evidence/local-cycle-owner-20261204.md).


## Retornos locales con fase opcional

Codex permite mensajes sin `phase` según el proveedor. AIO admite un único informe JSON de un turno completado y correlacionado, opcionalmente dentro de un único bloque Markdown `json`, conservando la huella de sus bytes originales. No acepta prosa, varios informes, otros turnos ni comentarios como respuesta final. Las pruebas del producto siguen siendo independientes.

El responsable puede recuperar el informe del mismo intento de un ciclo pausado mediante `orchestrator.native_report_recovery.recover(manager, job_id, expected_receipt_sha256, by)`. Se conserva el fallo anterior y se añade la interpretación recuperada. La operación sólo lee el turno original: no ejecuta de nuevo la tarea, no acepta el resultado y no elimina reservas. Después, la reanudación normal permite comprobar y continuar lo pendiente.

Codex's optional phase is supported for a sole correlated JSON report in a completed turn. The original bytes remain hashed. Explicit recovery of a previously misread local report retains the original failure and attempts, reads the same native turn, and never redispatches or accepts on the user's behalf.


## Archivos comprobados e informe inválido

Un turno local terminado y correlacionado puede entregar archivos si el lector rechazó su informe con `INVALID_CRITERION`. AIO conserva el recibo fallido y las declaraciones no verificadas, comprueba el journal original, registra sólo las rutas aprobadas y ejecuta la prueba fijada sobre ese SHA. Sólo esta comprobación independiente permite avanzar, sin aceptar el recibo ni volver a enviar la tarea. `FINAL_COUNT` e `INVALID_REPORT` requieren recuperación explícita del informe del mismo turno, si procede; ninguno habilita esta vía. Si ya hay una intención de commit persistida, no se sustituye el recibo al que está vinculada. Los turnos fallidos, interrumpidos o inciertos no son aptos.

A completed, correlated local turn can deliver verifiable files if its report was rejected with `INVALID_CRITERION`. AIO keeps the failed receipt and unverified claims, checks the original journal, records only the authorized paths and runs the pinned test against that SHA. Only this independent check permits progress, without accepting the receipt or dispatching the task again. `FINAL_COUNT` and `INVALID_REPORT` require explicit recovery of the report from the same turn where applicable; neither enables this path. Once a durable commit intent exists, its associated receipt cannot be replaced. Failed, interrupted or uncertain turns are not eligible.
