# Límite opt-in de admisión del controlador (F4.3)

El controlador ya excluye trabajos que compiten por proyecto, agente o conversación. Para limitar también cuántos encargos distintos pueden mantener reservas simultáneamente en este controlador, se puede fijar un único valor opcional:

```toml
[dispatch]
max_reserved_jobs = 2
```

No se añade ese valor a una instalación existente. Omitir la opción conserva el comportamiento anterior, sin límite global adicional. Debe ser un entero positivo: cero, negativos, booleanos, texto y decimales se rechazan al validar configuración. El cambio se carga al arrancar con esa configuración, siguiendo el procedimiento de mantenimiento autorizado; este delta no instala ni reinicia nada.

## Qué limita

Cada nuevo `reserve_next` cuenta encargos distintos en la tabla de reservas, no filas de recursos ni threads Python. La comprobación y la nueva reserva utilizan la misma transacción SQLite existente. Dos conexiones concurrentes con la misma configuración no pueden admitir por encima del límite. Se conservan prioridad, antigüedad, exclusión por recurso, dependencias, pausa y validación de destinos. No aparece otro despachador ni otra cola.

Un trabajo incierto, bloqueado, en decisión o en recuperación mantiene su plaza mientras conserve reservas. No se borra ni libera una reserva para forzar admisión. Si se arranca con un límite menor que las reservas durables existentes, sólo se frena la admisión nueva: los propietarios se recuperan con la identidad y checkpoint existentes. No se detienen procesos, no se cambia el estado para aparentar capacidad y no se repiten envíos. Tras el cierre/conciliación normal y liberación de reservas, el siguiente tick del mismo Dispatcher puede admitir el siguiente trabajo original.

La explicación de espera del encargo muestra el motivo «Límite global de admisión» y el número de encargos reservados frente al límite. Operación muestra la etiqueta del motivo y enlaza al detalle del encargo. Son lecturas locales: no reservan, no hacen red y no modifican la cola. Consultar repetidamente una cola llena tampoco añade eventos ni cambia estados.

## Límites de esta garantía

Es un límite de admisión de encargos que este controlador mantiene reservados, no una medida o un límite de CPU, RAM, GPU, procesos externos, tokens o gasto. Un proyecto CONTROL que ya entregó autoridad y liberó su reserva sigue bajo su propietario; no se cuentan procesos que el controlador no posee ni se infiere su finalización. Los servicios independientes y otros controladores no comparten un límite distribuido. La exclusión nativa de instancia existente sigue siendo obligatoria; abrir otro controlador con distinta configuración no constituye coordinación segura.

No cambia cuotas de proveedores, plazos, aceptación humana, autorización, presupuestos ni los límites por recurso. Los sondeos pasivos y la conciliación continúan aunque esté llena la admisión. No se configura un timeout para matar un trabajo ni se usa el límite como señal de proceso muerto. Es una unidad acotada de F4.3; el resto de recursos/gasto y su validación nativa continúan aparte.
