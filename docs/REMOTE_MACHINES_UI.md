# Máquinas remotas: interfaz privada

La navegación **Máquinas** abre `/machines`. Usa los mismos controles de identidad Tailscale, origen, CSRF y biblioteca visual que el resto de AIOrchestrator. Los GET no sondean máquinas ni ejecutan comandos.

## Alta y alcance

1. Registra un ID estable, nombre visible y nombre/IP Tailscale. El puerto corresponde al puente HTTPS privado, no a SSH.
2. Selecciona proyectos existentes o escribe IDs de proyectos remotos. Una VM independiente **no necesita directorios ni copias de esos proyectos en el coordinador**. Registrar guarda el destino y un alcance explícito de sondeo, sin conexión ni instalación.
3. La ficha muestra el comando real de enrolamiento y su alternativa mediante SSH existente. Los ejecuta el responsable local. El enrolamiento sin `--install-service` deja la configuración desactivada; con esa opción muestra un plan y sólo instala al confirmar su commit. La selección admite varios proyectos/agentes y la ficha ofrece el comando `--add-bindings` para ampliar sin reemplazar lo anterior. No se crean permisos ni se guardan claves en formularios o borradores de navegador.
4. Pulsa **Verificar conexión y capacidades**. El inventario es una observación fechada, no prueba de disponibilidad actual. Los agentes observados aparecen desmarcados.
5. Autoriza proyectos/agentes explícitamente. Cambiar el alcance invalida la verificación; verifica otra vez y habilita la máquina. Un destino sólo puede recibir encargos si coincide la terna de proyecto, agente e hilo observado con la autorización de la máquina y el permiso de despacho del puente.

Los formularios guardan la revisión que se abrió. Una edición obsoleta muestra conflicto y conserva la selección para revisarla, sin adoptar silenciosamente otra revisión. Los errores no muestran contraseñas, tokens ni salidas completas de herramientas. Los campos concretos de capacidad se proyectan con una lista permitida; informes parciales/malformados no crean permisos.

## Encargos y retornos

`/machines/<id>/jobs` permite enviar instrucciones con criterios verificables y, opcionalmente, dependencias de entregas remotas aceptadas del mismo proyecto. El formulario guarda en la misma cola principal y despierta al despachador existente; no tiene un emisor alternativo. El selector fija proyecto/agente/hilo; no ofrece shell ni permite inventar otro hilo. Enviar exige una confirmación explícita del destino y contenido. Cada solicitud tiene una identidad conservada; repetirla no vuelve a despachar.

La pantalla separa:

- llamada enviada o incierta;
- resultado técnico del recibo;
- cierre CONTROL observado de su propietario;
- revisión asesora, si la hay;
- aceptación explícita por el operador;
- aptitud para desbloquear dependencias.

**Consultar retorno sin reenviar** nunca repite el despacho. Un retorno de éxito técnico no se acepta automáticamente. La aceptación requiere evidencia íntegra, resultado satisfactorio y, cuando corresponda, FINISHED del propietario CONTROL. El operador debe explicar la evidencia que revisó. La revisión usada es la del cierre, no la de configuración de la máquina. Un conflicto conserva su nota y la revisión original. Una opinión de Jev no acepta ni libera dependencias.

## Cola, programación y agenda compartidas

El formulario permite **Encolar ahora** o **Crear programación**. La programación reutiliza `timing.Spec` y las tablas `tasks`, `schedules`, `occurrences` y `jobs` del orquestador; no crea otra cola, cron ni reloj. El modo remoto es un destino fijo de la misma tarea. Los enlaces generales de tarea, ejecución y programación llevan a su ficha de máquina, también cuando el proyecto sólo existe en la VM.

- Una vez: fecha/hora local en zona IANA explícita.
- Cada intervalo: pasos UTC con unidad minutos, horas o días de 24 horas.
- Horas locales: una o varias horas y días de semana opcionales. Conserva las reglas de hora repetida/inexistente de la agenda existente.
- Guardar sin marcar **Activar la programación** la deja pausada. Puede prepararse pausada con máquina pausada si su destino sigue verificado. Activar o reanudar exige máquina habilitada.
- Pausar/reanudar usa la revisión de la programación; una pestaña obsoleta no sobrescribe estado. La pausa no cancela trabajo ya encolado o enviado.
- La vista muestra el siguiente instante de una programación activa en su zona, como previsión, no envío. Una programación pausada no muestra un disparo activo.
- Cambiar de modo o tipo desactiva los campos temporales irrelevantes para que no bloqueen la validación del formulario. Sus valores quedan sólo en el DOM, no en almacenamiento persistente del navegador.

Guardar un encargo inmediato o una ocurrencia no llama al puente. La reserva y el despacho pasan por la cola/worker principal; sólo el consumo explícito del trabajo inicia la llamada. Las pruebas de interfaz simulan ese consumo con la reserva principal y `dispatch_queued`, sin ejecutar agentes reales.

### Edición, clonación y omisión de ocurrencias

Cada programación remota ofrece **Editar**, **Clonar** y, cuando tiene un próximo instante activo, **Omitir próxima ocurrencia**. Los enlaces generales `/schedules/<id>/edit` abren el editor remoto correspondiente, sin exigir rutas del proyecto en el coordinador.

Editar carga título, instrucciones, criterios, dependencias, destino exacto, fecha/hora, zona IANA y estado activo/pausado. La revisión base combina tarea y horario. Al guardar se conserva la identidad de máquina/proyecto; se puede escoger explícitamente otro agente/hilo autorizado del mismo proyecto. Las ediciones usan las revisiones de `scheduling.edit`: no alteran lo ya enviado y conservan las ocurrencias históricas. Cambiar contenido reemplaza únicamente las ocurrencias sin enviar correspondientes a la revisión anterior. Una edición obsoleta devuelve conflicto y conserva el borrador, la clave de solicitud y la revisión original.

Clonar abre una copia editable, **pausada por defecto incluso si la original está activa**. Guardar crea una tarea y programación independientes; no copia ejecuciones, recibos ni aceptaciones. Puede elegirse otro proyecto autorizado de la misma máquina. El UUID de solicitud en la URL sirve sólo para deduplicación, no es una credencial; permanece estable al recargar o volver por historial. Repetir la misma solicitud no crea otra copia. Activar exige marcarlo explícitamente y tener la máquina habilitada.

Un destino ya no autorizado no se cambia por otro automáticamente. Las dependencias guardadas que hayan perdido su aceptación siguen visibles, marcadas como no disponibles: el operador debe resolverlas o retirarlas explícitamente. La omisión de la próxima ocurrencia usa el registro y la revisión existentes, no ejecuta el trabajo ni crea otro reloj.

Los POST al editor local genérico no alteran una programación remota: indican cómo abrir su editor específico. Las acciones genéricas remotas exigen una revisión válida y delegan en el manager remoto; un formulario antiguo sin revisión no omite los controles de concurrencia.

## Pausa y mantenimiento

Pausar impide nuevos envíos, sin cancelar lo ya iniciado. Deshabilitar conserva registros y evidencias. Los comandos de mantenimiento **preparan planes**. Si existe un perfil SSH autorizado, el panel de instalación y mantenimiento permite además consultar y aplicar Lifecycle tras confirmar el commit y token. La ficha muestra el comando de consulta del plan. La CLI local automatiza preflight, respaldo, unidad propia, activación y salud sólo con confirmación del commit y token de plan; el comando de alta guiada puede completar ese recorrido en una sesión, por SSH existente o en la VM. Sin ese perfil, la web conserva la vía de comandos para el responsable. El acceso SSH existente, su destino y sus operaciones se fijan fuera del navegador; ver GUI SSH. Mostrar un comando no equivale a aplicarlo. No hay acción de borrar evidencias.

## Pruebas y límites

- `tests/test_remote_web.py`: HTTP y estados simulados, permisos, formularios, conflictos, repetición, contenido escapado y capacidades malformadas.
- `tests/test_remote_schedule_edit_web.py`: edición/clonado HTTP con registro/DB reales y transporte inerte, GET sin efectos, copia inactiva y deduplicada, conflictos, historia conservada, guards de rutas generales y omisión de ocurrencia.
- `tests/test_remote_schedule_web.py`: tipos temporales, DST, borradores, activación explícita, pausa/reanudación con conflictos y enlaces generales de proyecto remoto sin checkout local.
- `tests/test_remote_web_service.py`: formularios con registro/almacén de cierre reales y transporte inerte; incluye VM sin proyectos ni agentes locales en el coordinador.
- `tests/test_remote_web_wire.py`: formularios hasta transporte central y BridgeService firmados en proceso, journal, recibo, aceptación y un segundo encargo dependiente. El adaptador de ejecución es simulado y el HTTP usa `httpx.MockTransport`.
- `tests/export_remote_dom.py`: exporta siete pantallas sintéticas para comprobaciones DOM de controles, etiquetas, CSRF, vuelta por historial y restauración de botones.

Estas pruebas no acreditan Tailscale, SSH, TLS real, instalación, servicios nativos, una máquina remota real ni modelos/proveedores reales. No abren el ordenador del usuario, no despliegan y no publican.
