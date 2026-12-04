# Ciclos locales: entrega de archivos y commits de AIO

Resultado del mismo ensayo nativo: **Listo para revisión**, sin aceptación humana.
El export incorpora los ciclos locales; no se usó únicamente como proyecto de prueba.
Los ciclos siguen desactivados por defecto y el modo remoto está deshabilitado.
No se acredita aquí ejecución remota ni operación en producción.

## Versiones y alcance

Base del export: `7ebb669c8b0612dda3352a6ab713e3796a514aab`.
Aplicación del envío inicial: `f243c9c8f8b7d8100ffbf5e9e97bbc7223c37d5b`.
Recuperación del informe original y envío de la corrección:
`ce381ecfc81054f45b9259ab9b2cb3e8e98abf9b`.
Verificación de la corrección, T2 y cierre para revisión:
`973b212799678b1f6b6882ca2b3223698a692f8b`.
La actualización posterior de README y esta evidencia no modifica el código ejecutado.

Codex CLI 0.174.0, con proveedor local Gemma y modelo efectivo
`gemma4-12b-qat`, editó únicamente `booking.sql` y `usage.txt` en un banco
desechable. `.git` permaneció en sólo lectura para el escritor. AIO conservó la
base, verificó las rutas y creó los commits con autor y committer
`AIOrchestrator <aio@localhost>`. No se trasladan perfiles, configuración efectiva,
conversaciones ni recibos privados a este repositorio.

Preflight: PATH `/usr/bin:/bin`, edición de archivos, protección de `.git`,
aislamiento del banco y registro CAS por AIO, **PASS** sin iniciar un turno.
Base del banco: `b46361b1d79e75b20d445b0ab08c720365a594b9`.
Verificador fijado SHA-256:
`6c10afc2962fa452ee36598437b9adeb8e74089b8584eb0f4b5034b55b56ca9b`.
El agente no pudo modificar esa prueba.

## Recorrido real, sin repetir el ensayo

| Entrega | Commit creado por AIO | Cancelación libera hueco | Una confirmación concurrente |
| --- | --- | --- | --- |
| T1 inicial | `0f5fa2f50fe3cc1316a346497a4fb7352b02fe09` | FAIL | PASS |
| T1 corregido | `5b2cc072c514bfc6ced1dd1effbe27cd12359257` | PASS | PASS |
| T2 dependiente | `d8fe8e104e4018d7e529584afdc308a6a7100495` | PASS | PASS |

T1 inicial creó un índice único sin filtro. El feedback fue
`Prueba pendiente: cancelar_libera_hueco`. La corrección entregada añadió
`WHERE active = 1`, conservando la exclusión de reservas simultáneas. T2 escribió
las instrucciones de cancelación una sola vez, después de verificar T1.
Tres jobs en total, un despacho por job: inicial, corrección y dependiente.
Se consumió una corrección del presupuesto compartido. Tras reconstruir el
runtime, no apareció otro commit, job ni envío. Todos los recibos mantienen
`NOT_REVIEWED` y el objetivo quedó `ready_review`.

Dos incidencias del informe se conservaron y resolvieron sin repetir tareas:

- El lector anterior filtró el mensaje sin `phase` del primer turno. La afirmación
  previa de que la API había devuelto un conjunto vacío era incorrecta: ese vacío
  se produjo en AIO. La API nativa recuperó el informe del mismo turno original.
  El formato admite fase opcional y un único bloque JSON; conserva la huella de
  los bytes recibidos y el recibo fallido anterior.
- La corrección incluyó una declaración de criterio adicional. El lector la
  rechazó como `INVALID_CRITERION`. Ese recibo sigue **failed**, sin transformarse
  en PASS. AIO acreditó el turno local terminado mediante el journal original y
  comprobó los archivos de forma independiente. Los PASS de la tabla proceden
  del verificador fijado sobre el commit, no de las declaraciones del agente.

Huellas de los recibos conservados por vía privada:

| Entrega | SHA-256 del recibo |
| --- | --- |
| T1, interpretación fallida original | `f3951e23838e3717956768b5a7b6bb726bdf79e7245b1a7b1a75fe09a6917535` |
| T1, informe original recuperado | `65bc920770da55da264a0096bc44b9ecd51b30e3616abeaefcfb171ed080c2d9` |
| Corrección, informe inválido conservado | `7c0f12a11715d3ba8fb85584822cc601cac3c6a163db421080bb88bb9b5804f7` |
| T2 | `eefe2a4802ddd2cbe8c4b7647df020def06a4be8f9442be1c12520ef59f9e030` |

Los commits del banco y los recibos íntegros están en la custodia privada; sus
hashes permiten correlacionar el ensayo sin publicar el banco ni su historial.
El código sintético reproducible está en [fixtures](../../tests/fixtures/goal_cycles/verify_booking.py).

## Regresiones y reproducción

Se reutilizaron las siete regresiones de propiedad del commit/alcance/reinicio,
las seis de límites/ficha/verificación acotada y el recorrido controlado del export
ya válidos. En el delta del lector: 61 casos del contrato nativo, nueve casos
seleccionados del ejecutor/recuperación y el caso de solicitud alterada, PASS.
La recuperación se comprobó también en el export (dos casos).

El último ajuste añadió tres regresiones: informe inválido con comprobación
independiente y reinicio sin duplicados; turno fallido; turno interrumpido.
**3 PASS** en el origen y **1 PASS** del recorrido afectado en el export.
Estos tests usan transporte controlado y se distinguen del ensayo nativo anterior.

```sh
python -m pytest -q tests/test_goal_cycle_commit.py -k 'invalid_report_independent or noncompleted_turn'
python -m pytest -q tests/test_native_report_recovery.py
```

La [guía ES/EN](../LOCAL_REVIEW_CYCLES.md) explica autorización, límites y
reproducción. El manifiesto de distribución conserva los archivos anteriores y
añade código, fixtures, regresiones y documentación de este delta. El tarball se
genera desde el commit, sin configuración efectiva ni historial:

```sh
python scripts/build_distribution.py --output /tmp/AIFactoryPoC-candidate.tar.gz
```

El paquete incluye `SHA256SUMS`; su checksum exterior y la verificación del commit
remoto se entregan aparte para evitar una referencia circular al propio paquete.
La instalación y los ejemplos anteriores no se repitieron: el delta no los cambia.
