# Bandeja y diagnóstico de revisiones

Base: `826ad3a` (LiteLLM/Jev y correcciones GUI). Esta entrega integra esa base y añade operación manual. No cambia LangGraph, permisos, `db.py`, motor, dispatcher ni scheduler. No instala ni despliega el candidato. Las llamadas reales siguen apagadas por defecto y requieren vista previa y confirmación individual cuando se habiliten.

## Bandeja `/reviews`

- Una fila por **ejecución**, no por tarea. Las repeticiones tienen recibos y revisiones distintos. Una tarea sin ejecución no tiene aún una entrega que evaluar.
- Estado técnico y valoración de entrega se muestran por separado. `succeeded` no significa aceptada por el revisor.
- El filtro inicial es **modelo real**. La simulación tiene filtro propio y etiqueta explícita. La última simulación nunca reemplaza una revisión real. La columna «Otro origen» avisa de la última del otro tipo.
- Filtros: proyecto, ID exacto de ejecución, estado técnico, categoría de revisión y proveedor utilizado. Se filtra antes de paginar, 40 ejecuciones por página, sin el límite heredado de 200 ejecuciones. «Sin revisar» significa que falta una revisión para el origen/proveedor elegidos; no que se haya probado a todos los proveedores.
- Se muestra la última revisión que coincide con los filtros. El historial completo se abre en la ejecución. El proveedor histórico se lee de su auditoría, nunca del perfil editado actual. Históricos sin ese dato no se atribuyen a un proveedor por suposición.
- Las categorías distinguen sin revisar, parcial, incompleta, evidencia insuficiente o contradictoria, error/interrupción, evaluación en curso, desactualizada y vigencia no comprobada.
- Abrir/filtrar/paginar no evalúa, no llama proveedores y no escribe en ninguna de las dos bases de datos.

## Vigencia sin guardar el prompt

Cada evaluación nueva conserva `review-source/1`: revisión de tarea, hash de los bytes reales del recibo y una huella local del contrato y estado técnico. La huella incluye el contenido de la revisión de tarea y del recibo, no sólo el `sha256` declarado dentro del recibo. Los textos originales se usan localmente para calcular la huella; no se copian al historial ni se envían por este motivo.

La huella y su versión también forman parte de la vista previa confirmada. Si cambia el recibo entre preview y confirmación, incluso manteniendo el hash declarado o los extractos seleccionados antiguos, la llamada se rechaza antes de reservar/enviar. Se vuelve a comprobar el origen después de evaluar y al abrir la bandeja/historial. Esto no es una transacción con el proveedor: un cambio mientras una llamada ya está en curso puede marcar su resultado desactualizado, no deshacer la llamada.

Los registros antiguos sin identidad se conservan con **vigencia no comprobada**. No se reescribe su resultado ni se les inventa una huella. Un cambio posterior del perfil se muestra aparte y no invalida automáticamente la evidencia histórica. Un cambio durante la evaluación mantiene la protección anterior que marca esa evaluación desactualizada. Si se restauran exactamente los mismos datos de origen, la huella coincide: esto compara contenido, no certifica una cadena inmutable de eventos.

## Diagnóstico `/review-profiles`

El diagnóstico sólo inspecciona configuración, metadatos locales de la distribución LiteLLM fijada `1.111.0.dev4` (versión de desarrollo seleccionada explícitamente) y presencia booleana de la variable de credencial. No importa LiteLLM, no consulta catálogos, no hace DNS, sockets ni petición de prueba. No muestra la clave ni su longitud. «Preparado localmente» **no** acredita conectividad, autenticación, disponibilidad del modelo o cuota.

Todos los controles se muestran, aunque el estado resumido seleccione un bloqueo. Google Decisions puede seleccionarse con contrato nativo comprobado offline en el SDK fijado; los perfiles históricos marcados pendientes no se activan automáticamente. La disponibilidad de cuenta/modelo/cuota sigue sin probarse. La simulación no necesita SDK ni credencial. El evaluador real también rechaza un SDK ausente o diferente de la versión fijada antes de reservar/enviar.

Los fallos de una evaluación manual guardan una categoría y descripción constantes, duración y, cuando existe, uso devuelto. Nunca `str(exc)`, cuerpo de respuesta, cabeceras o URL del error:

- 401: autenticación rechazada; 403: acceso rechazado.
- 429: cuota **o** límite de frecuencia. No se afirma cuál sin evidencia.
- 408/504 o timeout del cliente: resultado externo incierto.
- Conexión: no se asegura si el proveedor procesó la petición.
- 5xx: error de servicio; otros 4xx: petición rechazada.
- Respuesta de decisiones/JSON fuera de contrato: respuesta inválida.
- Otros fallos: categoría desconocida, sin detalles potencialmente privados.

No se deduce el coste de un error ni se reintenta automáticamente. La misma revisión deduplicada no hace otra llamada, también tras error/interrupción. Los requisitos locales que fallan antes de la reserva (confirmación, SDK, credencial, contexto vigente) no consumen una revisión. Los diagnósticos no autorizan activar llamadas ni crean credenciales.

## Batería reproducible sin red

Ejecutar en el entorno del proyecto:

```sh
python scripts/review_benchmark.py --seed 20261112 --random-runs 64 --output benchmark.json
```

No carga configuración del usuario, recibos reales, claves ni bases de datos. Sólo lee `tests/fixtures/review_cases_v1.json`. Contiene 20 casos ficticios con expectativas escritas, independientes del resultado calculado: entrega completa, parcial, todos los criterios fallidos, afirmaciones sin observación, contradicciones, revisión vieja, recibo mal vinculado/ausente, alcance parcial/nuevo, bloqueo, cancelación, envío incierto, ejecución activa e instrucciones maliciosas como datos. Incluye deliberadamente una observación falsa plausible.

El informe separa:

1. **Fixture**: etiquetas suministradas; comprueba el contrato de las reglas locales. Sus etiquetas no son predicciones de Jev.
2. **Aleatorio**: 64 respuestas por caso con semillas estables por caso. Mide resistencia frente a etiquetas arbitrarias, no precisión de un proveedor.
3. Coincidencia con etiquetas de referencia, coincidencia del resultado local, recomendaciones erróneas de «completa» y autoaceptaciones son métricas distintas. Los casos de verdad desconocida se contabilizan aparte.

Resultado de referencia, semilla 20261112: 20/20 expectativas de política; 1 recomendación errónea de completa en el fixture deliberadamente engañoso. Con 1.280 respuestas aleatorias: 722 resultados coinciden con la expectativa, 660/2.560 etiquetas coinciden, 12 recomendaciones de completa contradicen la verdad sintética; **0 autoaceptaciones**. Estas cifras no estiman precisión real ni autorizan automatización. Una observación humana equivocada y un modelo que la respalde aún pueden recomendar un cierre incorrecto: falta verificación independiente de evidencia.

Las pruebas HTTP/SQLite separadas comprueban autenticación, filtros, paginación más allá de 200 ejecuciones, HTML escapado, origen real/simulado, cambios posteriores, históricos, errores sanitizados y ausencia de mutaciones/despachos. La prueba anterior Jev real de cuatro casos no se repitió en esta iteración. No hubo nuevas llamadas ni gasto de proveedor.

## Pendiente tras publicar

Un único despliegue posterior del candidato integrado y su QA visual/nativa en Windows. La aceptación de una versión anterior no se hereda. El recorrido manual, filtro/diagnóstico y cambios GUI deben revisarse allí. Revisión automática, verificación de archivos, aceptación de entregas y bloqueo de dependencias quedan fuera: el motor sigue usando su regla anterior basada en `succeeded`.
