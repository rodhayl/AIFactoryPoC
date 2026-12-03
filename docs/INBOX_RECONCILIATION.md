# Conciliación de fuentes por proyecto, sin reiniciar evidencia

## Qué aporta este cambio

La página existente `/inbox?project=...` y su API de lectura muestran, por fuente:

- Identidad **de la configuración activa**: origen `active_configuration`, huella,
  ruta del proyecto y campos exactos que utiliza su adaptador. No es una identidad
  descubierta ni verificada con el productor por hacer un GET.
- Estado de la última lectura, error separado de ausencia de novedades, fallos
  consecutivos, multiplicador de espera y siguiente intento automático. Las
  lecturas manuales siguen pudiendo anticipar el backoff existente.
- Siguiente acción específica para Herdr, Codex, recibo Git o estado de puente.
  `LOCAL_STATE_INVALID` identifica ajuste/cursor ilegible sin borrar el original,
  ocultar las observaciones ya conservadas ni bloquear otro proyecto sano.
- Resumen de evidencia de vínculos anteriores o retirados dentro del mismo proyecto
  y filtros de agente/encargo. No la atribuye al vínculo actual. Las versiones
  anteriores no guardaban el binding completo junto al cursor: su huella, etiquetas
  y número de observaciones no permiten reconstruir la identidad original. Filas
  sin ningún evento no se atribuyen a un proyecto por adivinación.

La acción existente **Consultar** exige `refresh_revision` de esa ficha. Se verifica
contra el vínculo y estado actuales, incluidos fallos y ajustes, en la transacción
previa a la lectura. Un formulario obsoleto responde 409 sin consultar otro destino
ni modificar su estado. Campos ausentes, extra o duplicados responden 400. No se
crea una API de cambio de identidad, otro loop, almacén, dueño ni reconciliación
automática de efectos inciertos. La protección es de la acción vista por el
operador; la lectura automática continúa usando el reloj y CAS ya existentes.

## Las dos fuentes Demo de Linux

El informe previo dice que fallaban por identidad antigua. Esta copia de código
**no contiene la configuración ni la DB originales** y no demuestra su causa
exacta, las identidades correctas ni su recuperación. No copiar UUID, pane, socket,
assignment o `expected_source` de un ejemplo u otro proyecto para volverlas verdes.

Paso concreto del ejecutor autorizado, en la instancia Linux correcta:

1. Identificar el checkout/config activos mediante
   `systemctl cat aiorchestrator.service` y `git rev-parse HEAD` desde ese checkout.
   No ejecutar esto en PC/VM ajena ni asumir que la ruta del ejemplo sigue activa.
2. Abrir `/inbox?project=demo` en la instancia correcta y conservar estado/error de
   **cada fuente**, por separado. El candidato añade el diagnóstico de arriba;
   para inspeccionar una instalación anterior, este comando local sólo carga su
   TOML y abre su SQLite en modo lectura, sin constructor DB, migración, agentes ni
   red. Ejecutarlo desde el checkout con la ruta TOML activa ya identificada:

   ```sh
   AIO_CONFIG=config/orchestrator.toml .venv/bin/python -B - <<'PY'
   import hashlib, json, os, sqlite3
   from dataclasses import asdict
   from pathlib import Path
   from orchestrator.config import load
   cfg = load(Path(os.environ['AIO_CONFIG']))
   db = sqlite3.connect((cfg.data_dir / 'app.sqlite').resolve().as_uri() + '?mode=ro', uri=True)
   db.row_factory = sqlite3.Row
   try:
       for source in cfg.inbound_sources.values():
           if source.project_id != 'demo':
               continue
           key = source.key(cfg)
           row = db.execute('SELECT checkpoint,version,status,refreshed_at,next_refresh_at FROM inbound_sources WHERE source_key=?', (key,)).fetchone()
           retained = dict(row) if row else None
           if retained is not None:
               retained['checkpoint_sha256'] = hashlib.sha256(retained.pop('checkpoint').encode()).hexdigest()
           count = db.execute('SELECT COUNT(*) FROM inbound_events WHERE source_key=?', (key,)).fetchone()[0]
           print(json.dumps({'configured_source': asdict(source), 'project_path': str(cfg.projects['demo'].path),
               'herdr_socket': cfg.herdr_socket if source.kind == 'herdr' else None,
               'binding_fingerprint': key, 'retained_state': retained, 'retained_observations': count}, ensure_ascii=False))
   finally:
       db.close()
   PY
   ```

   Es información privada del proyecto. No publica textos, payloads, credenciales,
   nonces ni cursores opacos. No atribuye a Demo filas huérfanas sin etiquetas.
3. Contrastar con el propietario real **sólo el adaptador de cada fuente**:
   - Herdr: socket, nombre, `pane_id`, `terminal_id`, `workspace_id` actuales.
     No basta que siga existiendo el mismo nombre; no aprobar permisos ni arrancar
     otra terminal para obtener coincidencia.
   - Codex: endpoint existente autorizado y `thread_id` exacto. La lectura oficial
     vuelve a comprobar el hilo. No abrir un app-server nuevo, leer sus bases
     internas, iniciar/reanudar hilos ni enviar prompts para reparar el vínculo.
   - Git: ref **local**, ruta y esquema del recibo; terna proyecto/agente/encargo
     o contrato técnico explícito. Una ref no actualizada se concilia con su
     propietario, no mediante fetch improvisado desde la bandeja.
   - Puente: `state_path`, `expected_source`, `thread_id`, checksum e identidad del
     ledger original. `QUEUE_ATTEMPTED`/`QUEUE_UNCERTAIN`, STOP y cambios de binding
     se concilian con su propietario. No limpiar intentos ni repetir queue.
4. Antes de una corrección local, conservar configuración y copia consistente del
   estado mediante el procedimiento existente de [backup](BACKUP_RECOVERY.md).
   Cambiar **sólo los valores demostrados** en las entradas originales. Validar
   con `.venv/bin/python -B -m orchestrator --config RUTA_TOML_ACTIVA --check-config`
   y aplicar por el mantenimiento Linux autorizado. Esta entrega no instala ni
   reinicia servicios. Sin identidad acreditada, conservar el bloqueo de esa fuente
   y continuar las demás.
5. Si se restauró **exactamente el binding original**, vuelve a utilizarse su misma
   huella, cursor, fallos, preferencias y evidencia. Si el destino cambió realmente,
   es otra identidad: el historial anterior sigue separado y conservado. No copiar
   cursores ni reatribuir recibos a la nueva identidad para simular continuidad.
6. Recargar la ficha y usar **Consultar**. Tras un 409, leer el estado nuevo antes
   de actuar otra vez. Una lectura válida puede continuar `MORE`; eso no es fallo.
   Confirmar una observación vinculada y contrastarla con su origen; observar luego
   los intentos automáticos del reloj existente. `CURRENT_SNAPSHOT` no confirma
   recepción de un encargo ni aceptación del proyecto.

## Límites existentes, sin una cuota ficticia nueva

| Ámbito | Contrato conservado | Lo que no acredita |
|---|---|---|
| Despacho local/remoto/CONTROL | Reserva durable `project:<id>`: un job reservado por proyecto. `dispatch.max_reserved_jobs` global es opt-in; ausente no añade tope global. | No mide consumo CPU/RAM, GPU ni saldo externo. Un dueño incierto no se libera por tiempo. |
| Retorno pasivo | Una fuente por tick en el job existente; intervalo por fuente 30–3600 s, ajuste durable y backoff hasta 64×. Errores conservan cursor/eventos. | No es SLA ni límite global de consultas manuales simultáneas. El CAS conserva un batch válido, no elimina las lecturas concurrentes. |
| Lecturas de adaptador | Límites de bytes/texto y plazos finitos de las consultas ya presentes en `agent_inbox.py`; Codex puede continuar páginas sin saltarlas. | No limita ni mata el trabajo del agente; terminar una consulta no prueba terminación remota. |
| Puente Git administrado | Una operación en vuelo por canal, locks y ledger originales, frecuencia/backoff por proyecto; sin reenvío de efecto incierto. | Una llamada de cola en curso no se mata por timeout; no se conoce su gasto. |
| Revisor opcional | Conserva perfil explícito y límites propios de tiempo/tokens. | No cubre cuota de Codex/Herdr, gasto total por proyecto ni presupuestos de proveedores que no expongan medición. |

No se añade otro límite de concurrencia por proyecto porque la reserva ya lo
serializa. No se añaden cuotas de dinero, comandos o duración sin datos/contrato
que permitan aplicarlas honestamente. Para un presupuesto adicional real harían
falta la capacidad/métrica del ejecutor y el presupuesto autorizado, sin confundir
rechazar nuevas admisiones con matar operaciones en curso.

Pruebas: SQLite temporal, fuentes inertes y clientes HTTP locales de prueba. Cubren
identidad visible, vuelta al binding original sin migración, separación de proyectos,
corruptos aislados, revisión obsoleta por éxito/fallo/configuración y ausencia de
despacho. No acreditan acceso ni conciliación efectiva de las fuentes Demo reales.
