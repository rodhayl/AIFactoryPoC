# F4.3: límites de operaciones de revisión propias de AIO

`Settings → Modelos → Límites de admisión y recursos` configura una política por proyecto. No se activa ningún valor al instalar; tampoco se habilitan llamadas, crean credenciales, compran cuotas ni cambian permisos. Los valores son decisiones explícitas del operador y guardan revisión CAS. El límite existente `dispatch.max_reserved_jobs` sigue controlando la cola de agentes por separado.

## Qué controla

- Operaciones de revisión admitidas por AIO, no el número interno de peticiones HTTP del SDK: máximo pendiente simultáneo y máximo por día UTC, opt-in. Perfil/modelo/revisión distintos siguen consumiendo la misma cuenta del proyecto.
- Presupuesto diario de **admisión**, moneda y reserva declarada por operación, configurados juntos. Se usa Decimal exacto y toda la reserva se consume antes del efecto. Cambiar política o perfil no borra el libro. No hay conversión automática de moneda. Una llamada antigua sin importe no vale cero: impide verificar un presupuesto en su ventana.
- Mínimo de memoria disponible y disco libre, máximo de carga de 1 minuto/CPU, opcionales. Son muestras locales del host del controlador antes de una revisión. Métrica ausente con umbral configurado bloquea la admisión con UNKNOWN. No son límites duros ni medidas del host remoto, la GPU o procesos del agente.
- Espera configurada tras 429, durable entre reinicios. Se conserva el plazo más tardío, ligado a la política de la operación original. Al terminar la espera no se llama a nadie: sólo deja de impedir otra revisión explícita con identidad distinta. La misma revisión nunca se reenvía.
- Timeout y salida máxima de generación ya configurados en cada perfil; ninguna sustitución de esos contratos. System One no anuncia un límite de salida no soportado. Timeout es espera del cliente, no prueba de muerte del proveedor.

La vista previa fija la revisión de política; el servidor comprueba de nuevo bajo `BEGIN IMMEDIATE`. Deduplicación, límites, fila de revisión e importe reservado se confirman en una única transacción del almacén de revisiones. Replay devuelve la revisión anterior antes de aplicar límites nuevos. Los límites nunca cancelan trabajo en curso, liberan reservas de agentes o alteran aceptación.

## Incertidumbre y recuperación

Una respuesta recibida finaliza la plaza de operación, incluso si el resultado no cumple el esquema; conserva el importe declarado. Un rechazo HTTP conocido puede cerrar la plaza, no demostrar coste cero. Excepción de transporte, timeout, proceso interrumpido o resultado del SDK cuyo final no sea demostrable conservan plaza incierta y reserva monetaria. Reiniciar no prueba fin y no reenvía. No se ofrece «liberar» a ciegas. Si el propio transporte vuelve con resultado, su conclusión se registra normalmente. Las lecturas y simulaciones siguen independientes.

La concurrencia cuenta incertidumbres también de ventanas anteriores. El presupuesto/cuenta diarios permanecen en la ventana original; el siguiente día no cambia el estado de aquellas llamadas. Se importan revisiones previas sin inventar importes ni resultados. El código no modifica la base de ejecución, jobs, reservas de Herdr, journals de puentes ni CONTROL.

## Lo que NO afirma

Reserva declarada no es tarifa verificada, consumo real ni techo de factura. AIO no dispone de una fuente autoritativa de facturación, saldo o cuota de todos los proveedores; se muestra **UNKNOWN**, nunca cero. El importe externo puede ser distinto. Esta política no autoriza gasto; rigen los permisos existentes y la confirmación de cada llamada. Para un techo de factura real se necesita el mecanismo y contrato del proveedor correspondiente, no este ledger.

CPU/RAM/GPU, procesos y gasto de los agentes externos permanecen UNKNOWN sin telemetría/contrato propio. Los umbrales de este módulo no los limitan ni los terminan. No hay ajuste de sistema operativo, compra, ampliación automática de cuota, fallback o retry de efectos inciertos. Los backoffs pasivos de Herdr/Inbox/retornos y la recuperación del mismo grafo ya instalada se preservan.

## Validación y entrega

Pruebas aisladas de GUI → CSRF/CAS → política → intención/ledger → transporte simulado → estado: doble envío, presupuesto Decimal, carrera entre conexiones, cambio de perfil/política, 429, reinicio/timeout, medianoche, métricas desconocidas, datos ilegibles y upgrade. No se llama a modelos o agentes reales. La instalación debe preservar `reviews.sqlite` (incluidos WAL y tablas nuevas), usar el mantenimiento existente y comprobar GET/health con políticas sin valores nuevos. No crear una llamada de pago o un job real sólo para demostrar el límite.
