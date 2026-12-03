# Consulta de recibos y decisiones no interpretables

Sobre 0738da4 se reproducen cuatro controles negativos: un result_json='[]'
rompe el tablero, decision_json='[]' o 'null' rompe necesidades de decisión y
reanudaciones, y un recibo malformado rompe el detalle. La consulta de registros
sanos y la trazabilidad de F1B.7/FK.1 no deben depender de esos valores.

Una proyección de sólo lectura separa ausencia real (NULL SQL/cadena vacía) de
JSON que no representa un objeto o no se decodifica. El original se conserva.
Tablero, lista, agenda y centro de control advierten con enlaces a los registros.
Detalle de tarea/ejecución y ocurrencias de horario indican recibo desconocido,
no ausencia ni éxito. Las decisiones ilegibles no generan opciones de formulario
ni consejos de reenvío. Los estados técnicos registrados y ejecuciones inciertas
anteriores permanecen visibles; no se infiere que un proceso haya terminado.

El helper no valida ni repara todo el contrato anidado del recibo/decisión, ni
cubre corrupción de otros JSON o relaciones. Nunca se pasa el objeto sustituto al
motor, aceptación, resolución de decisiones o despacho. La lectura de aceptación incorpora RecursionError al rechazo conservador ya
existente para JSON inválido: queda unknown y no libera dependencias. No cambia
sus reglas,
endpoints POST, reservas, criterios, esquema ni configuración. Las acciones sanas
existentes conservan sus validaciones; un GET no modifica datos ni llama a agentes.
Las pruebas se realizan con SQLite real y adaptadores inertes, sin despliegue.

Si el tipo retenido impide calcular identidad de evidencia (p. ej. BLOB), una
evaluación previa queda no verificable, no vigente sobre un hash normalizado.

La comprobación de tipo de recibo para la vista se hace dentro del mismo snapshot
que calcula su identidad: un BLOB vacío no se normaliza a ausencia anterior. Es
una opción interna de lectura, no configuración ni límite del usuario; los demás
consumidores de source_identity conservan su comportamiento. Si una decisión
needs_decision/resuming se vuelve ilegible, la intención send_prompt=uncertain
conservada sigue manteniendo bloqueo y contador de incertidumbre.
