# Captura de salida y fin de recurrencias

Corrección sobre `29f65729`, a partir del informe funcional Windows. No despliega ni repite llamadas reales de Jev o agentes. No repara capturas históricas leyendo un terminal que ya podría contener otro encargo.

## Recibo y salida son señales distintas

El recibo `.orq/results/<job>.json` sigue determinando el resultado técnico mediante las comprobaciones existentes. No se sustituye `output_text` por su resumen, ni se convierte una captura fallida en fallo del recibo. La revisión de entrega conserva su contrato y no recibe transcripciones automáticamente.

Antes, detectar el recibo causaba dos capturas inmediatas y liberaba la reserva: el agente podía escribir su mensaje final después. Ahora `finalize` intenta obtener una **captura asentada antes de liberar la reserva**:

- Sondeo con presupuesto de 20 segundos, incluyendo el timeout que se pasa a cada comando Herdr. El fallback de lectura visible comparte el tiempo restante; no abre un segundo presupuesto. Es un presupuesto de E/S y espera, no una promesa de latencia exacta del sistema operativo.
- Conserva las reservas de agente, proyecto y conversación hasta terminar. Comprueba su propiedad antes de leer y de persistir, y el pane/terminal del envío antes y después de la lectura. Comprueba también el identificador de conversación si se guardó al enviar. Si no existía, explicita que el vínculo es sólo de terminal.
- Espera estado `idle`/`done` y dos lecturas iguales separadas por al menos un segundo. Esto sólo acredita asentamiento observado, no que el texto sea exhaustivo, pertenezca semánticamente al encargo o implique aceptación. La lectura sigue siendo una cola de hasta 200 líneas, saneada y limitada a 20.000 caracteres; puede incluir texto anterior.
- Si el destino o la reserva cambian durante la lectura, descarta ese texto. Si hay bloqueo, error o tiempo agotado, conserva la última captura útil y muestra la limitación. Una lectura vacía no borra la anterior ni cuenta como asentada.
- No envía prompts, concede permisos ni programa una captura posterior al cierre. Se conserva el diagnóstico en la intención de envío, separado del recibo. La identidad/huella del origen del revisor no incluye esta información de presentación.
- Los diagnósticos terminados se reutilizan al repetir `finalize` desde un checkpoint; un sondeo interrumpido conserva su instante inicial y no obtiene otro presupuesto completo al recuperar. Una ejecución ya terminal no se recaptura ni se vuelve a cerrar. El historial anterior queda intacto y se rotula como captura sin comprobación de asentamiento.

El resultado técnico y la liberación conservan la misma transacción final, después de este intento acotado. No se añade un gate del modelo, reintento de trabajo ni dependencia nueva. Las intervenciones externas sobre un agente siguen fuera del control del orquestador: las comprobaciones pre/post no son un bloqueo atómico de Herdr.

## «Horario finalizado» no es «entrega aceptada»

La proyección del tablero añade una columna explícita para una tarea recurrente cuyas programaciones están todas `finished`, sin ejecuciones abiertas. Antes esa combinación podía quedar en «Pendiente» porque una recurrencia nunca entraba en «Hecha».

Se mantienen las prioridades existentes: ejecuciones abiertas, inciertas y decisiones pendientes permanecen visibles; una programación activa sigue «Programada»; una pausada no se convierte en finalizada; el último fallo de la versión vigente sigue «Bloqueada». Un horario agotado puede tener ocurrencias omitidas, vencidas, canceladas o ninguna ejecución: se muestra finalizado el **horario**, no exitoso ni aceptado el trabajo. No cambia la regla técnica de dependencias ni el scheduler.

## Pruebas y pendientes

Pruebas locales reproducibles con reloj virtual, Herdr simulado y SQLite sintético: recibo anterior a la respuesta final, estado inactivo con texto aún cambiante, timeout, errores, pérdida de identidad/reserva durante la lectura, recuperación, no recaptura tras liberar, límite del fallback CLI, huella del revisor inalterada y lectura HTTP inerte. La recurrencia se comprueba también materializando dos ocurrencias con el scheduler existente y simulando sus resultados, además de omisiones, vencimientos y cancelaciones.

La revisión independiente reproduce contra `29f65729` seis fallos y ocho controles correctos, y confirma los catorce casos en el candidato corregido. La suite completa incluye esas pruebas; no se suman de nuevo. Falta instalar y comprobar el comportamiento con Herdr real bajo la autorización del usuario. No se declara nueva aceptación Windows ni se repite una campaña de pago desde este trabajo.

## Corrección del contrato de prueba tras la instalación Linux bloqueada

El ejecutor Linux detuvo correctamente la instalación de `45c206cf`: 460 pruebas pasaron y `test_happy_path_requires_bound_result` falló repetidamente por salida vacía. Su fixture reducía el presupuesto de captura a **30 milisegundos reales**, incluyendo las transacciones SQLite anteriores a la primera lectura. Con 40 ms de demora local se reprodujo el mismo fallo cinco de cinco veces: resultado técnico correcto, `timeout`, cero muestras y salida ausente. Sin demora pasó cinco veces, pero también terminaba por timeout, porque el agente simulado nunca dejaba de trabajar. Ese PASS no acreditaba asentamiento.

La corrección es sólo de pruebas. El happy-path usa ahora un reloj lógico local del módulo de motor, sin modificar el reloj global de Python, con los valores productivos de 20 s de presupuesto y 1 s de estabilidad. Simula recibo, respuesta terminal posterior y estado inactivo, y exige el texto final literal, diagnóstico `settled`, reserva conservada durante las lecturas y recibo independiente. Mantiene las aserciones de sanitización y envío único; no se salta ni debilita el test. Pruebas adversariales añaden latencias reales de almacenamiento de 40/120 ms y lectura lenta. El motor, Herdr y todo el código de aplicación permanecen byte a byte iguales a `45c206cf`.

Una comprobación adicional con reloj real, Herdr simulado y los límites productivos confirma la captura asentada pese a los 40 ms de demora. No es una llamada a Herdr real ni una campaña de Jev. Esta corrección de pruebas no convierte la captura acotada en una garantía de obtener siempre la respuesta completa ni cambia sus límites de seguridad.
