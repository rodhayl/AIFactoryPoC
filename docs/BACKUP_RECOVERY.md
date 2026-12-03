# Copia operativa y ensayo de restauración (F4.2)

`python -m orchestrator.backup` permite crear, comprobar y restaurar una copia
**en un destino nuevo de ensayo**. Usa sólo la biblioteca estándar de Python.
No arranca servicios, no llama a agentes/proveedores, no consulta Git y no modifica
estados, intenciones, cursores ni decisiones. No instala nada ni restaura en sitio.

## Qué resuelve, frente a las copias existentes

Las migraciones y `remote_lifecycle` ya conservaban copias parciales previas a sus
operaciones. No se sustituyen. Este comando añade un conjunto operativo verificable:

- Todo el estado central bajo `data_dir`: `app.sqlite`, `checkpoints.sqlite`,
  revisiones, máquinas/cierres remotos y otras bases/archivos que existan. No fija
  una versión de esquema ni una lista de tablas: conserva también tablas futuras,
  reservas, deduplicación, aceptación, solicitudes administrativas y referencias.
- Cada base se copia con la API de backup SQLite. Se incorpora el WAL confirmado,
  nunca se copia sólo el archivo principal ni se trunca/checkpointa el WAL origen.
  `integrity_check`, versión y recuentos de **todas** las tablas se verifican.
- Un manifiesto inventaría SHA-256, tamaños, bases, fuentes y exclusiones. No es
  una firma: alguien con permiso para sustituir copia y manifiesto puede alterarlos.
- La configuración puede conservarse con `--config`. Las referencias a evidencias
  quedan intactas dentro de las bases/configuración; no se siguen rutas, URLs,
  credenciales, repositorios ni destinos remotos implícitamente.
- `--include etiqueta=ruta` añade un archivo o directorio local concreto, como evidencias
  o el `state_dir` de un puente. Un puente remoto requiere su propia copia en la
  máquina propietaria, no se accede a él desde este comando.

Se excluyen directorios llamados `backups`, archivos `*.lock` y `csrf.key`.
El directorio raíz `review-credentials/` de los datos queda fuera de la copia.
SQLite conserva sus referencias. Al recuperar en otro host, custodia los
archivos de claves por separado o vuelve a introducirlas desde **Ajustes**.
Los locks son handles de proceso, no estado restaurable; `csrf.key` es la clave
local que firma tokens CSRF, no una sesión de autenticación; no hace falta para este ensayo. Los sidecars SQLite se
incorporan por la API y no se restauran como WAL antiguos. Una DB corrupta, un
sidecar huérfano, symlink, hardlink o archivo especial cancela la copia.

## Consistencia y preparación

1. Identificar `data_dir`, configuración y el conjunto de evidencias/diarios que
   se necesita. Mantener el software y las dependencias de la versión respaldada.
2. Detener de forma ordenada **los escritores participantes** por el procedimiento
   operativo autorizado. Pausar la cola no basta: un encargo en marcha puede
   continuar. Los agentes externos no se detienen por parar AIOrchestrator; sus
   resultados que cambien durante la copia requieren esperar o copiar evidencias
   ya inmutables. No usar un límite de tiempo como prueba de que murieron.
3. El comando toma `orchestrator.lock` antes de leer datos y conserva el mismo
   inode, sin truncarlo ni borrarlo. Si un servicio conserva el lock, falla antes
   de crear la copia. Añadir con `--lock` los locks nativos de otros propietarios
   que participen. No mata procesos ni cambia permisos del origen.
4. Para administración SSH, incluir los `.remote-admin-<machine_id>.lock` centrales
   existentes y `.admin.lock` del `state_dir` remoto si aplica. Para puentes Git,
   incluir ambos locks del Git common directory: `aiorchestrator-bridge-owner.lock`
   y el `lock_name` configurado. El directorio de estado, su marcador
   `<state_directory>.initialized` y sus bindings deben conservarse juntos en
   una copia seleccionada explícitamente. No copiar todo `.git` por comodidad.
5. Para el puente de máquina, conservar `journal.sqlite`, `admin-requests.json`,
   configuración y diario lifecycle. No recuperar un diario viejo por separado
   sobre una base actual. Las claves externas siguen en su ubicación existente;
   no se siguen referencias `secret_file`/variables de entorno.

Las rutas incluidas deben ser disjuntas y el destino debe quedar fuera de todas
ellas. Se comprueba que las fuentes no cambiaron durante el proceso. Sólo el
`-shm` asociado a una DB se excluye de esa comparación: SQLite puede escribir su
contabilidad de lectores al abrir en `mode=ro`; no contiene transacciones durables.
La base y su WAL sí se comparan. Para un WAL asociado se comprueban inode,
tamaño, mtime, propietario, grupo, permisos y SHA-256. SQLite ejecutado como root
puede renovar sólo su ctime mediante un fchown al propietario existente al abrir
en lectura; ese ctime no invalida bytes y metadatos durables idénticos. También
puede crear un WAL vacío, sin transacciones confirmadas: su presencia o ausencia
no invalida la copia. Un WAL nuevo no vacío, bytes cambiados aunque se restaure
el mtime, sustitución de inode o cambio de permisos siguen rechazándose.
Los locks protegen los escritores que los respetan;
no hay una transacción distribuida con agentes externos ni entre máquinas.

## Comandos (rutas de ejemplo)

El padre del destino debe existir. Ni la copia ni el ensayo pueden sobrescribir
un directorio existente, aunque esté vacío.

```sh
python -m orchestrator.backup create \
  --data-dir /ruta/AIOrchestrator/var \
  --config /ruta/AIOrchestrator/config/orchestrator.toml \
  --destination /respaldo/aiorchestrator-20261113-001

python -m orchestrator.backup verify /respaldo/aiorchestrator-20261113-001

python -m orchestrator.backup restore-test \
  /respaldo/aiorchestrator-20261113-001 \
  --destination /ensayos/aiorchestrator-20261113-001

python -m orchestrator.backup retention /respaldo --keep 3
```

Ejemplo opcional para un `state_dir` local de puente ya detenido:

```sh
python -m orchestrator.backup create \
  --data-dir /ruta/AIOrchestrator/var \
  --include bridge=/ruta/estado-del-puente \
  --lock /ruta/estado-del-puente/.admin.lock \
  --destination /respaldo/aiorchestrator-con-puente-001
```

Todos los archivos de salida se crean privados (`0600`, raíz `0700`). La
configuración y evidencia pueden contener información privada: no subirlos ni
publicarlos. No hay cifrado incorporado. El comando imprime sólo identidad y
recuentos, nunca filas de datos ni el contenido de configuración.

## Comprobar la recuperación sin reenvíos

La copia y el ensayo llevan `.aiorchestrator-restore-test`. El arranque principal,
el servidor del puente y las acciones Lifecycle rechazan esa ubicación o una
configuración situada bajo ella **antes** de migrar, reservar o arrancar servicios.
Es una barrera contra errores accidentales, no un control contra quien edita o
extrae los archivos deliberadamente. La integración con administración SSH aplica
la misma barrera antes de crear intentos o efectuar acciones.

`restore-test` verifica primero el manifiesto y las bases, copia únicamente los
archivos inventariados, verifica otra vez y genera `recovery-report.json`. Mantiene
los estados originales, incluso cola activa, envíos inciertos, horarios vencidos
y reservas: no los cambia para conseguir un ensayo verde. No crea un dispatcher,
scheduler, DB migrable o cliente de red. La configuración original se conserva
como evidencia, **no** como configuración lista para arrancar.

Para inspeccionar tablas del ensayo usar SQLite en sólo lectura, por ejemplo
`sqlite3 'file:/ensayos/.../data/app.sqlite?mode=ro&immutable=1'`. No abrir la copia
con `DB(...)` ni iniciar servicios para probarla. La integridad/recuentos y los
hashes acreditan restauración de datos, no disponibilidad de cada evidencia externa
ni un ejercicio de conmutación a producción. La recuperación real requiere un
plan separado de sustitución/conciliación con los propietarios actuales.

### Conciliación CONTROL y envíos inciertos

- Conservar IDs, nonces, intenciones, recibos, cursores y marcadores de inicialización.
- Comparar los recibos/destinos actuales por sus mecanismos existentes de lectura.
  `ACCEPTED_PENDING`, entrega de transporte, actividad y éxito técnico no son
  aceptación ni cierre del trabajo.
- Si hubo envíos después de la copia, no restaurar sus diarios viejos encima del
  estado actual. Nunca borrar un ledger, rebobinar un cursor ni crear un ID nuevo
  para que una operación incierta parezca inédita.
- Resolver por las acciones de conciliación ya existentes y con evidencia. Este
  comando no edita CONTROL, no confirma recepción y no reenvía automáticamente.

## Retención sencilla

Por defecto, `retention --keep 3` propone conservar las tres copias completas
verificadas más recientes y enumera las antiguas como candidatas a archivo.
Ignora directorios ajenos, incompletos o corruptos y **no borra ni mueve nada**.
Archivar las antiguas sólo después de verificar el ensayo y conservar las copias
necesarias para incidentes abiertos. No hay purga automática ni ahorro de espacio
garantizado; un disco lleno devuelve error y conserva el estado original.

Una interrupción abrupta puede dejar un destino parcial. No se considera respaldo
válido hasta pasar `verify`; debe conservarse para inspección y usarse otro destino
en el siguiente intento. Los errores controlados retiran sólo su salida parcial,
nunca fuentes ni un respaldo anterior.


## Política de acceso y downgrade

La copia de `app.sqlite` conserva la política `settings.web_access.v1` y los
eventos `web_access.changed` cuando existan. Mantenerla coherente con su TOML.
Un runtime anterior al editor ignora esa fila y vuelve a la lista TOML: tras una
edición GUI, bajar versión puede reautorizar bajas o excluir altas. No borrar la
fila ni sobrescribir una DB actual con otra antigua. La conciliación exacta y su
aprobación de seguridad son parte de la recuperación de acceso.
