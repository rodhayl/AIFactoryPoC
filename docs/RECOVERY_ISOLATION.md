# Recuperación aislada por encargo (F4.3)

Un destino JSON dañado o un checkpoint ilegible de un encargo ya retenido no
impide arrancar el despachador y atender los demás. El mismo aislamiento se
aplica a las decisiones pendientes de reanudación del bucle existente. No se
crea otro reloj, cola, proceso de vigilancia ni mecanismo de reenvío.

El encargo afectado conserva su estado anterior, destino, decisiones, intenciones,
recibo y reservas. No se marca terminado, no se supone que nunca se envió y no
se libera capacidad para ocultar el problema. Los demás sólo continúan cuando
sus reservas, dependencias y límites existentes lo permiten; un recurso compartido
puede seguir esperando legítimamente.

La traza de **Operación → ejecución** registra «Recuperación bloqueada» y el paso
siguiente: conciliar el registro y checkpoint con su propietario, sin repetir
envíos. El diagnóstico no copia el contenido del destino ni la excepción, que
pueden contener datos privados. Una misma observación fallida se conserva una vez
entre eventos de recuperación, incluso tras reinicios o comprobaciones concurrentes.
Es un evento histórico, no una afirmación de que el agente externo esté parado.

Un encargo ya activo en este despachador no se recupera de nuevo. La exclusión de
lanzamiento existente sigue evitando dos hilos para el mismo encargo; no se añade
fencing entre máquinas ni se sustituye el lock único del servicio.

Si no se puede leer la base central o guardar el diagnóstico, el error sigue
siendo visible y puede impedir el arranque. Este cambio no repara datos corruptos,
no convierte una ausencia de checkpoint en prueba de ausencia de efectos y no
amplía las reglas anteriores de recuperación de un encargo sano. La restauración
real necesita su conciliación operativa; no hay reset automático.

Las regresiones usan SQLite real en directorios propios y un motor inerte:
reinicios, estados inciertos, destino no objeto, lectura de checkpoint fallida,
decisión pendiente, arranque y concurrencia. No prueban el host instalado,
Herdr/Codex reales ni aceptación del proyecto.
