# Observación pasiva de agentes desde GUI

## Contrato

La ficha de una máquina separa cuatro hechos: capacidades del puente, autorización
central, identidad nativa observada y actividad fechada. `Verificar conexión y
capacidades` conserva su significado anterior. `Consultar agentes ahora` realiza
un POST explícito protegido por identidad, origen, CSRF, revisión y clave de
solicitud, y usa exclusivamente `discover_agents` del puente HTTPS/HMAC existente.
No se añade un servicio, un reloj, un sondeo al abrir páginas ni otro adaptador.

La consulta requiere capacidades registradas para comparar el proyecto/agente/hilo
esperado. No modifica permisos, habilitación, cola, reservas, sesiones, comandos,
resultados ni aceptación. Un doble clic con la misma clave no vuelve a consultar.
La intención se guarda antes de la red, sin mantener locks ni transacciones
durante la consulta. Un formulario antiguo o una respuesta tardía no pisan una
revisión posterior. Un intento interrumpido queda desconocido; la misma clave
no lo repite y una consulta explícita nueva puede sustituirlo. GET, recarga y navegación
muestran sólo la observación retenida, su fecha de consulta central y antigüedad.
No se aplica un TTL arbitrario ni se presenta una señal retenida como estado vivo.

## Interpretación y fallos

- Herdr `observed=true` y un vínculo exacto acreditan que la comprobación nativa
  del puente encontró la identidad esperada durante esa consulta. `idle`, `done`,
  `working` y `blocked` se muestran como inactivo, turno terminado, ocupado y
  bloqueado **observados**, nunca como una garantía de disponibilidad.
- El contrato actual del puente devuelve `observed=false` tanto ante un agente
  ausente como ante una identidad nativa cambiada. La GUI dice «No verificada:
  agente ausente o identidad cambiada», sin inventar cuál ocurrió.
- Ausencia del vínculo, cambio de hilo/backend, duplicados ambiguos, estado no
  reconocido, respuesta incompatible y fallo de lectura permanecen desconocidos.
  No se vuelve a usar la observación positiva de la consulta anterior.
- Un fallo de un proyecto no impide conservar la observación del siguiente. No
  existe una señal global de «todos libres» ni una inferencia por cero jobs.
- El backend CONTROL sólo acredita observación del canal, no la identidad ni la
  actividad de un hilo nativo. Su protocolo y propietario no cambian.
- Sólo se conservan campos y estados permitidos. Errores y valores arbitrarios
  del transporte/runtime no se guardan ni se muestran; el diagnóstico ofrece
  acciones fijas y no contiene credenciales ni capturas del agente.
- Guardar alcance o volver a verificar capacidades invalida la observación de
  agentes anterior. Consultar no autoriza agentes descubiertos.

## Envío

La consulta no introduce un requisito de refresco ni un gate central de envío.
El preflight existente del puente sigue siendo la autoridad final inmediatamente
antes del envío: identidad nativa, actividad, reservas y trabajo local pendiente.
Incluso tras observar `idle`, un cambio de hilo, un agente ocupado o un trabajo
pendiente impiden un nuevo prompt. Esta consulta no acredita ejecución ni acepta
la entrega de una tarea.

## Evidencia y límites

Las pruebas usan transportes inertes y el `BridgeService`/`LocalAdapter` real con
Herdr simulado. Cubren estados, ausencia/identidad cambiada, respuesta fallida o
malformada, fecha, antigüedad, aislamiento de proyectos, sanitización, doble clic,
revisión, GET sin I/O, CSRF y preflight que bloquea tras una observación inactiva.
No equivalen a una observación de la VM instalada ni a aceptación Windows.
