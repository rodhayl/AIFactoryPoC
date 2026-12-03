# F1C.7 · Google Decisions con el adaptador oficial fijado

## Contrato y versión

La [API oficial de Google](https://aistudio.google.com/docs/decisions-api) usa Gemini Decision1, preguntas tipadas y `/v1beta/decisions`. Es distinta de Gemini generativo. LiteLLM incorporó el adaptador GeminiDecisionsConfig por [PR51220](https://github.com/BerriAI/litellm/pull/51220), merge7461a996cc1621f8e36a156674fef8a615474cf3 del12/11/2026. Ni el anterior pin1.109.0 ni la estable1.109.1 contienen ese adaptador.

Esta unidad selecciona explícitamente **LiteLLM1.111.0.dev4**, [release de desarrollo oficial](https://github.com/BerriAI/litellm/releases/tag/v1.111.0-dev.4), no una versión estable. `uv.lock` conserva las otras versiones y fija distribución/hashes de PyPI. El wheel real se instaló únicamente en entorno aislado para validar compatibilidad. No se importa una copia propia del adaptador ni se hace fallback a Google chat. AIO continúa usando `sdk.systemone` y las mismas preguntas `choice` del revisor. El SDK transforma el estado seleccionado en input de texto Google y normaliza la respuesta; AIO aplica además su validación estricta existente.

La versión de desarrollo es un riesgo de dependencia explícito, no un cambio silencioso del entorno base ni una promesa de compatibilidad global del SDK. Sólo se verifican las rutas que usa AIO. Instalar este candidato requiere su mantenimiento autorizado habitual; esta publicación por sí sola no demuestra instalación, autenticación o inferencia real.

## Uso desde Settings

1. Elegir **Google Gemini Decisions**, operación de decisiones nativas, modelo `gemini-decision-1` sin prefijo. La ruta genérica `gemini/gemini-decision-1` también admite `systemone`; Gemini generativo sigue usando `completion`.
2. Guardar sólo la referencia a una variable existente `AIORQ_MODEL_…`. No pegar credenciales ni crear otras desde Settings. Destino fijado: `https://generativelanguage.googleapis.com`; el SDK envía a `/v1beta/decisions` con `x-goog-api-key`. Un endpoint personalizado, query o host parecido se rechaza antes de llamada.
3. Revisar el contexto seleccionado, destino y política del proyecto, y confirmar expresamente la evaluación si las llamadas ya están habilitadas. Ni guardar ni esta actualización activan llamadas o gasto. No cambia el modelo del agente Herdr.

Los perfiles históricos con modo `unavailable` siguen así, incluso con SDK compatible. No se migran ni incrementan sus revisiones. Pasarlos a `systemone` requiere una edición explícita con CAS. Las revisiones anteriores conservan su versión auditada y su ledger; los replays no llaman de nuevo. La versión observada del SDK debe coincidir exactamente con el pin antes de admitir una evaluación real.

## Límites y preservación

- Clave y destino se pasan explícitamente; no se utilizan otras variables ambientales Google/Gemini ni un proxy/fallback. Sin herramientas o reintentos. Errores429/503 conservan un único intento.
- Se envía sólo el snapshot seleccionado, no los campos privados omitidos. No se abren URLs de la evidencia. Esta integración AIO sólo utiliza texto/JSON seleccionado; no habilita multimedia, archivos o descargas del SDK.
- Respuesta incompleta, tipo incorrecto o etiqueta fuera de las alternativas se rechaza. Un resultado válido sigue siendo consejo sin autoridad: nunca cambia el job, acepta entregas, concede permisos o satisface dependencias.
- Los límites F4.3 siguen admitiendo una operación por revisión, con intención y reserva antes del efecto. Los importes declarados no son tarifa Google ni factura. Cuota/coste real/modelo de la cuenta siguen UNKNOWN sin evidencia externa.
- Simulaciones, claves ausentes, perfiles pendientes, revisión obsoleta o versión SDK distinta no se convierten en llamadas. No se solicitan ni instalan claves con esta entrega.

## Evidencia aislada y entrega

Pruebas con el wheel oficial real y HTTP interceptado, sockets/DNS externos prohibidos: ruta dedicada y genérica, endpoint/clave contra variables ambientales adversas, formato Google, uso normalizado, respuesta inválida, rechazo sin retry, perfiles pendientes, SDK viejo rechazado, redirección de clave rechazada y recorrido GUI→perfil→preview→confirmación→ledger→SDK→resultado/replay. Se reutiliza y ejecuta la regresión afectada de revisor/Settings/F4.3 por cambiar el SDK; no una campaña general de agentes o proveedor.

Resultados y hashes exactos se entregan con el informe de esta unidad. Sin acceso PC, servicio real, llamada pagada, credencial real, cambio de permisos, seguridad o red. Para instalar se conserva configuración privada, almacén reviews.sqlite/WAL e historia, sin activar perfiles. No fabricar una llamada de pago para la comprobación; salud/GET y versión exacta son verificaciones de instalación separadas de inferencia real.
