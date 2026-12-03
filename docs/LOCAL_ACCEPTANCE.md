# Aceptación humana local opt-in

## Qué cambia

Al crear un encargo o una versión de programación local se puede marcar **Exigir
aceptación humana para liberar tareas dependientes**. Por defecto está desmarcado.
Cada ejecución conserva la política de su versión: editar no convierte las
anteriores en trabajos que requieran aceptación. CONTROL mantiene su protocolo
y las entregas remotas mantienen su propio cierre; no reciben una aceptación
local alternativa. Jev sigue siendo una opinión manual en sombra, sin autoridad
para aceptar ni para liberar la cola.

Cuando la opción está activada, `succeeded` sigue significando éxito técnico.
La ficha muestra por separado la aceptación, el resultado conservado y la
comprobación humana. Para aceptar hacen falta un recibo completo vinculado a
job_id/nonce, éxito técnico, una intención de envío confirmada, todos los criterios
marcados por el operador y una nota que diga qué comprobó. La comprobación de
archivos y pruebas externas es atestiguada por la persona, **no ejecutada por la
aplicación**. Una declaración del agente o un PASS de Jev no basta.

La decisión se liga mediante SHA-256 al encargo y versión, identidad, recibo,
salida y metadatos de envío conservados. Una edición de esos datos invalida la
aceptación vigente sin borrar el historial. Otra ocurrencia requiere su propia
decisión. Una modificación de alcance de la tarea conserva la aceptación histórica,
pero no sirve como prueba de que se ejecutó el alcance nuevo.

Rechazar y retirar aceptación son decisiones append-only con actor y fecha.
No reenvían encargos, no cancelan trabajos ya enviados ni cambian el estado técnico.
Las pestañas obsoletas obtienen un conflicto: se comparan la huella y la última
secuencia de decisión. Repetir exactamente una solicitud es idempotente; repetir
una aceptación antigua después de retirarla no la reactiva.

## Cola y frontera de efectos

La dependencia usa la última ejecución de su tarea. Una ejecución opt-in sin
aceptación vigente no libera dependencias. Las tareas históricas/sin opt-in
conservan su regla anterior. La espera no retiene una reserva de proyecto/agente.

Se vuelve a comprobar la aceptación opt-in en la transacción que registra la
intención de envío local, remota o publicación CONTROL. Si cambió antes de esa
frontera, el mismo job vuelve a la misma cola sin intento nuevo ni efectos. El
despachador excluye los jobs cuyo grafo todavía está terminando, evitando reservar
un job diferido antes de que salga su worker. El grafo puede continuar la misma
identidad después de una nueva aceptación.

Después de que la intención pasa a `in_flight`, una retirada no puede deshacer
el envío ni hacer que se repita. Se conserva el mecanismo existente de conciliación
de efectos inciertos. Esta frontera durable no promete cancelar un proceso remoto.

## Datos y migración

Esquema principal v4: columna `task_revisions.acceptance_required` con default 0
y tabla `local_acceptance_decisions`. La migración conserva una copia SQLite
consistente previa, no reescribe jobs ni revisiones históricas. Los backups deben
incluir la DB completa; no sólo las tablas conocidas por herramientas antiguas.
La restauración no debe iniciar despachos hasta conciliar sus intenciones.

Las acciones web reutilizan identidad/allowlist Tailscale y CSRF/origin existentes.
Las notas se muestran escapadas; se rechazan patrones de secretos antes de guardar.
No se leen archivos externos, se cambia configuración, llama a proveedores ni
se accede a máquinas de usuario al consultar o decidir.

## Verificación y aceptación pendiente

`tests/test_local_acceptance.py` cubre migración real v3→v4, legado intacto,
formularios y retorno preview/edit, reinicio, recurrencia, criterios, duplicados,
pestañas obsoletas, decisiones concurrentes, cambio de evidencia/identidad/alcance,
revocación antes del envío local/remoto/CONTROL y no repetición después de intención.
Los transportes/agentes son fixtures inertes. No es QA nativa ni aceptación humana
real del producto. La instalación y la campaña Linux/Windows se preparan aparte;
no se instala el candidato sobre la versión que sigue en QA.
