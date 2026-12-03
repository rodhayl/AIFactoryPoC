# Settings y explicación de espera

Esta iteración parte de `457aae24` e incluye sus correcciones Windows. No cambia el motor, sus permisos, el programador ni la regla de dependencias. Las nuevas funciones no aceptan entregas, no crean tareas y no despachan.

## Settings: modelos de revisión

`/settings` es la portada de configuración. `/settings/models` abre el catálogo visible y los perfiles. `/review-profiles` funciona sobre el mismo almacén de perfiles y revisiones. Se conservan creación, edición y control de revisión para no sobrescribir cambios de otra pestaña.

Estos perfiles pertenecen al **revisor de entregas**. El modelo del agente ejecutor se configura aparte. Guardar conserva el proveedor elegido y usa la lista local de compatibilidad. Los errores conservan los campos no sensibles del borrador y su revisión original.

**Perfiles activos** muestra los modelos configurados. El **catálogo** muestra todos los proveedores compatibles y si tienen algún perfil activo. **Configurar** abre su formulario con el proveedor y la operación seleccionados. **Herramientas de prueba** reúne los simuladores locales. Archivar retira un perfil de nuevas revisiones conservando la configuración, la clave y el historial. Restaurarlo lo vuelve a ofrecer. Eliminar requiere confirmación y sólo se permite si el perfil carece de revisiones. Retira la configuración y la clave guardada por AIO, y reserva el identificador para que las solicitudes antiguas no puedan seleccionar otro perfil. Las revisiones en curso conservan el perfil hasta terminar. El historial muestra la versión del perfil que se usó.

### Perfiles y contratos

- Jev usa decisiones nativas `systemone`; no se convierte en chat.
- OpenAI/OpenRouter: generación con JSON validado o decisiones cuando el modelo elegido ofrezca ese contrato.
- Gemini generativo: separado de Google Decisions. El perfil nativo Google Decisions usa el adaptador del SDK1.111.0.dev4 fijado y el endpoint oficial. Guardar no llama ni activa los perfiles históricos pendientes. Contrato y límites en [GOOGLE_DECISIONS.md](GOOGLE_DECISIONS.md).
- Locales: Ollama y compatibles OpenAI generativos; vLLM para System One cuando el servidor/modelo lo admita. Sólo loopback literal con puerto, como antes.
- Genérico LiteLLM: identificador `proveedor/modelo`, incluido un modelo anidado como `openrouter/anthropic/modelo`. Cualquier familia con sintaxis válida puede guardarse **pendiente**, aunque aún no tenga contrato seguro de ejecución aquí. Configurable no significa llamada probada.

El mapa ejecutable genérico es deliberadamente pequeño y offline: `typesafe` (decisiones); `openai`, `openrouter` y `gemini` (generación/decisiones); `anthropic`, `mistral` y `groq` (generación). Los contratos afectados se comprueban con LiteLLM1.111.0.dev4 real y transporte HTTP interceptado, no con llamadas externas. Azure, Vertex, Bedrock, OAuth y otras familias pueden guardarse pendientes; este formulario no configura identidad cloud, proyectos/regiones ni sesiones de inicio de sesión. No se incorpora un adaptador propio por proveedor.

Destinos genéricos fijados en `model_routes.py`: `api.typesafe.ai`, `api.openai.com/v1`, `openrouter.ai/api/v1`, `generativelanguage.googleapis.com`, `api.anthropic.com`, `api.mistral.ai/v1`, `api.groq.com/openai/v1`. No se admiten endpoints arbitrarios, cabeceras, callbacks, gestores de secretos ni parámetros libres. Se fuerza el destino y la clave referenciada: dejar al SDK inferirlos puede utilizar variables ambientales distintas. Un modo proxy ambiental incompatible se detecta sin importar el SDK, se muestra bloqueado y se rechaza antes de reservar o enviar.

El selector filtra operaciones según capacidad local. Cambiar proveedor o familia genérica borra la referencia de credencial anterior; cambiar sólo el modelo dentro de la misma familia la conserva. No usa almacenamiento de navegador ni red. La validación del servidor aplica las mismas restricciones aunque se omita JavaScript.

### Claves y habilitación

Ajustes permite guardar, sustituir o retirar una clave por perfil. Las claves se custodian en archivos privados del servidor fuera de SQLite y de los respaldos operativos. La referencia opcional `AIORQ_MODEL_…` sigue disponible. El diagnóstico muestra el último resultado retenido para la revisión actual del perfil, con su fecha. Guardar y consultar Ajustes son operaciones locales.

`review.allow_model_calls` conserva su configuración existente y su valor por defecto desactivado. Settings no lo cambia. Una llamada habilitada sigue requiriendo contexto visible, confirmación y destino explícito; los perfiles pendientes no llegan al SDK. Las pruebas de esta entrega no configuran ni usan credenciales reales, no activan llamadas ni gastan saldo.

## Ajustes por proyecto, máquinas y acceso

- **Proyectos y agentes** muestra destinos registrados, alcance, última comprobación de capacidades y actividad retenida. El lugar donde se cambia el modelo depende de la CLI o sesión del ejecutor. Los controles de vínculo, disponibilidad y recuperación usan la ficha de su máquina.
- **Conexiones y frecuencias** muestra el intervalo de entrada Git y el de las fuentes de retorno. Enlaza al editor existente con el proyecto o fuente seleccionados. Cada editor guarda su propia revisión. El ciclo CONTROL y los horarios se gestionan en sus fichas.
- **Máquinas y conexiones** enlaza al inventario, altas, autorización explícita y contratos Git. Las sugerencias conocidas por AIO, las capacidades observadas y el alcance autorizado tienen etiquetas distintas.
- **Acceso y sistema** enlaza a las identidades autorizadas y al mantenimiento. Muestra el origen de la zona horaria, el reloj, el modo de revisión y la pausa de despacho. Los enlaces conservan los controles del operador en sus pantallas.

Prueba de aceptación enfocada en Ajustes desde Windows.

## «Por qué espera este encargo»

El detalle de cada ejecución muestra una lectura consistente de SQLite, con fecha, sin consultar Herdr ni modelos. Explica pausa, dependencias de la **revisión guardada en esa ejecución**, recursos reservados, ejecución ocupante, estado técnico y siguiente paso informativo.

- Dependencias: usa la última ejecución por `created_at` y `rowid`, igual que la regla existente. `succeeded` satisface esa regla técnica; no representa aceptación del modelo. Una revisión posterior de la tarea no reemplaza las dependencias del encargo ya creado.
- Reservas: distingue propias y ajenas; enlaza al ocupante conocido. Una reserva no demuestra actividad del agente en vivo ni se libera desde el panel. Una reserva persistente de un trabajo terminal sigue visible para conciliación.
- Pausa: afecta a nuevos despachos, no se presenta como causa de bloqueo de una ejecución ya en marcha o terminada. Sin bloqueo registrado no se promete hora ni turno: pueden cambiar recursos y otras ejecuciones.
- Envío previo/incierto, permiso, decisión y cancelación pendiente se distinguen. La explicación no reintenta, aprueba, cancela ni ejecuta la sugerencia.
- Destino y horario: son datos guardados, no una comprobación de identidad remota. El próximo disparo corresponde a otra ocurrencia; no retrasa ni cancela automáticamente una ejecución ya materializada. Pausar una programación no cancela lo ya encolado.

No es otro scheduler: sólo SELECT y transacción de lectura. El panel no tiene botones de ejecución nuevos. Los controles existentes y sus comprobaciones permanecen donde estaban.

## Validación y entrega

Pruebas sintéticas HTTP/SQLite, SDK real interceptado con DNS/sockets bloqueados y DOM sobre HTML real; sin red a proveedores ni agentes. Las credenciales de los tests son ficticias y sólo existen en el proceso de prueba. Se conservan las pruebas de revisiones, deduplicación, seguridad, programación y correcciones Windows previas.

```sh
python -m pytest -q
PYTHONPATH=.:tests python tests/export_settings_dom_independent.py /tmp/orq-settings-dom
JSDOM_PATH=/ruta/aislada/a/jsdom node tests/test_settings_dom_independent.cjs /tmp/orq-settings-dom .
```

No se despliega desde este trabajo. La siguiente campaña funcional debe comprobar la instalación, Jev y agentes reales, colas y programaciones dentro de la autorización que reciba el ejecutor. Estos tests no acreditan esas integraciones reales ni una aceptación Windows. Los detalles estéticos no bloquean la campaña funcional; se conserva la accesibilidad básica.

## Ayuda contextual y vocabulario

La interfaz distingue **versión de tarea** (instrucciones y criterios guardados), **recibo de resultado** (declaración del agente con comprobación técnica) y **revisión de entrega** (valoración manual en modo sombra). Un recibo técnicamente válido o la columna «Hecha» no representan aceptación independiente de la entrega. No se cambian estados guardados ni se reescriben resultados históricos para cambiar estas etiquetas.

El componente compartido «Estado registrado / Siguiente paso» se usa en el detalle de ejecución, las tarjetas y las alertas. En el resumen enlaza al motivo registrado; no calcula otra causa, promete un turno ni ejecuta la sugerencia. El detalle conserva su lectura de dependencias, reservas y tiempos. Estas ayudas no añaden acciones ni un segundo sistema de estados.

Los campos de horario se muestran según el tipo elegido. JavaScript conserva las opciones inactivas en el borrador y al ir a vista previa/volver, pero evita que sus validaciones de navegador bloqueen el tipo activo. Sin JavaScript todos siguen disponibles y el servidor valida el tipo elegido. El fin de recurrencia no se interpreta para un encargo de una sola vez. Los errores de Nuevo encargo vuelven al mismo formulario con los valores y una clave válida de deduplicación conservados; no se crea trabajo hasta superar la validación. «Añadir a la cola», «Guardar sin activar» y los avisos de pausa describen sus efectos sin prometer envío inmediato.
