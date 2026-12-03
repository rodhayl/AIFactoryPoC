# Copia offline administrada y ensayo de recuperación

El helper `offline_maintenance.OfflineMaintenance` es una operación finita ejecutada
por el SSH/supervisor ya autorizado, no un daemon nuevo. La integración GUI usa el
prepare/apply y recibos de administración existentes. Nunca debe ejecutarse dentro
de la unidad AIO que detendrá: el preflight compara `/proc/self/cgroup` con la
unidad y rechaza ese caso. La GUI cae durante una copia central. Para volver a
ver el recibo hay que reconectar cuando el supervisor externo haya restaurado el
estado activo previo. Una GUI parada no puede arrancarse a sí misma.

## Perfil fijado por el administrador

El perfil local JSON, no editable por grupo/otros, fija `config`, `data_dir`,
`unit` (`aiorchestrator.service`), `scope` (`system` o `user`), `backup_root`,
`restore_root`, `state_dir`, `includes` opcionales y `locks` opcionales.
Los tres directorios administrativos deben existir y ser privados. Deben quedar
separados entre sí y fuera de los datos. El journal queda fuera de lo respaldado.
No hay rutas/órdenes arbitrarias desde el navegador, nuevas claves, permisos o SSH.
Si falta perfil, directorios o confianza de host, falta ese requisito explícito;
no se finge una copia completa ni se intenta crear privilegios.

La configuración debe identificar exactamente `data_dir`; la unidad debe ejecutar
`python -m orchestrator --config` con esa configuración. No se opera sobre otra
unidad. Otros escritores/evidencias necesitan sus locks e includes explícitos.
Los ledgers Git y marcadores se seleccionan juntos según BACKUP_RECOVERY.md, sin
copiar `.git` completo. El helper no detiene Herdr ni otros servicios: si un dueño
externo conserva su lock, la copia falla y se recupera el estado del servicio AIO.

## Efectos y recuperación

- `backup`: intención durable, parada observada de AIO (no sólo retorno del comando),
  backup existente mediante API SQLite incluyendo WAL confirmado, verificación y
  recuperación del estado activo inicial. Si AIO estaba parado, permanece parado.
- `backup_verify`: comprueba una copia identificada de este perfil; no llama a
  systemd ni agentes.
- `restore_test`: crea destino nuevo protegido por `.aiorchestrator-restore-test`,
  conserva nonces/estados/inciertos y no inicia red, servicios o despachos. No existe
  restauración de producción en este módulo.
- `review`: lee el intento/copia/unidad actuales; no reenvía ni arranca.
- `recover_service`: acción explícita para una copia incierta. Restaura sólo el
  estado activo anterior de la misma unidad y revalida la copia si existe. Nunca
  repite la copia. Un intento terminado no autoriza arrancar un servicio que otra
  persona haya parado después.

Mismo ID devuelve el mismo intento retenido, aunque la respuesta SSH se pierda.
Otro contenido con el mismo ID es conflicto. Un intento incompleto exige lectura
antes de una recuperación explícita. Una copia no acreditada no se convierte en
éxito porque el servicio haya vuelto a arrancar. Los informes públicos contienen
identidad/recuentos/estado, no filas, nonces, configuración ni secretos.

## Evidencia y límites

Tests del helper: SQLite/WAL reales y systemd simulado, pérdida de respuesta,
restauración inerte, cambios de identidad/plan, locks, relectura sin duplicado y
recuperación limitada. No demuestran systemd/SSH real, acceso desde GUI instalada,
ni que los propietarios externos estén detenidos. La integración/nativa debe
probarse por el ejecutor autorizado después de preservar la versión instalada.

La identidad de ExecStart usa ejecutable, argv y ignore_errors. El texto de
`systemctl show` también contiene PID, fechas y código de salida que cambian al
parar sin cambiar la unidad; esos datos no son identidad. Los diarios anteriores
se concilian verificando su hash original y la misma identidad estable, nunca
reescribiendo sus efectos ni tomando el reinicio como prueba de backup.

## AIO central sin puente de despacho (iteración Linux)

`Operación → Copia central y ensayo de recuperación` (`/operation/maintenance`)
usa `[central_maintenance]` en el TOML central. Es un destino administrativo,
no una entrada de Máquinas: no crea agente, puente, endpoint, HMAC ni permiso de
trabajo. La ausencia del perfil queda visible sin sondeo automático. El perfil
admite únicamente `review`, `offline_backup`, `offline_verify` y
`offline_restore_test`. Sus campos SSH son los mismos ya comprobados para
mantenimiento remoto: `address`, `user`, `port`, `checkout`, `config`,
`known_hosts`, `identity_file` opcional, `scope`, `actions`, `maintenance_config`.
Aquí `config` es el TOML central real, no un JSON de puente.

No copiar un ejemplo de dirección/clave como acceso existente. Linux debe
reutilizar el propietario, destino Tailscale, confianza de host y perfil externo
ya autorizados. No se crean claves, permisos, sudo, reglas de red ni servicios.
Si falta acceso real, parar sólo esa prueba y devolver el requisito concreto.

El JSON privado apuntado por `maintenance_config` conserva los campos anteriores
y añade la identidad explícita, con la autoridad real mostrada por esta GUI:

```json
"admin_identity": {
  "machine_id": "central-maintenance",
  "authority_id": "AUTORIDAD_REAL_EXISTENTE"
}
```

El destino comprueba esta identidad, el TOML y su `data_dir`, scope y ExecStart de
`aiorchestrator.service`. No exige una instalación de puente central ficticia.
El plan fija checkout/commit, perfil, configuración y estado previo. La cola debe
estar pausada para copiar, pero no para verificar o ensayar una copia existente.
Pausar no mata trabajos; sus reservas y resultados se conservan. Una aplicación
incierta impide reanudar desde la GUI hasta conciliarla, incluso si después falta
el perfil. Nunca se libera una reserva por tiempo transcurrido.

### Continuidad durante la caída prevista de la GUI

Para estas operaciones centrales, el adaptador SSH inicia un **trabajador finito**
del mismo paquete fuera de la unidad AIO, con sesión y stdio separados. Retiene la
solicitud privada, una reclamación única y la respuesta en `state_dir`, fuera de
los datos copiados. No es un daemon, un scheduler ni otro instalador. Una
reclamación sin respuesta no se lanza otra vez: usa la recuperación del journal
existente, que concilia o cancela antes de efecto y nunca repite una copia.

La pérdida de la página, del ACK o del cliente SSH no acredita éxito. Tras volver
la GUI, preparar `review` y confirmar ese plan obtiene el recibo retenido. Si el
servicio no vuelve, la misma vía SSH externa permite conciliar el intento sin
restaurar producción. La política de sesiones del host sigue siendo un requisito
nativo: Linux debe verificar que ese propietario externo sobrevive a la parada de
AIO. No se cambia su política de seguridad para forzar una prueba.

Pruebas de fuente: página real ASGI/CSRF, perfil cerrado, ausencia de máquina de
despacho, pausa/revisión y recuperación, SQLite/WAL real con systemd/SSH inertes,
reclamación única del trabajador. No son aceptación de SSH/systemd instalados.

## Supervisor local existente cuando no hay SSH central

El backup anterior hecho por un supervisor directo **no acredita** una clave SSH
ni confianza guardada para la propia máquina. No hay que inventarlas para usar la
GUI. El perfil central admite ahora `transport = "local_supervisor"` y sólo estos
campos: `checkout`, `config`, `maintenance_config`, `scope` y `actions`. Se usan
las rutas reales y el JSON privado anterior, incluida su `admin_identity`.
No se introducen `address`, `user`, `known_hosts` ni `identity_file` en este modo.
Los datos de ese perfil deben coincidir con los de la instancia GUI local.

El propietario actual usa su **systemd existente** para iniciar un servicio
transitorio finito fuera del cgroup de AIO, no un daemon ni una unidad instalada
persistente. `systemd-run --no-ask-password --no-block --collect` ejecuta el mismo
checkout/venv y protocolo administrativo, con stdin/stdout/stderr desconectados.
No se instala dependencia, modifica polkit, usa sudo, crea credencial ni cambia
el usuario. Para scope `system`, AIO ya debe ser root; para `user`, se usa sólo su
manager de usuario existente. Si falta esa capacidad, la GUI informa del requisito
sin elevar privilegios. No crear una política para hacer que el test pase.

Plan y aplicación tienen solicitudes y reclamaciones privadas distintas. Una
reclamación sin respuesta no se relanza. El worker guarda respuesta saneada y
utiliza los locks/journal de mantenimiento actuales. El límite de observación HTTP
(180 segundos, igual que el transporte SSH existente) **no limita ni mata la
operación**: el proceso externo continúa y se concilia después por su mismo ID.
Una unidad transitoria ya terminada sin recibo es incertidumbre, no éxito ni un
motivo para repetir. Los fallos conocidos antes de abrir el supervisor pueden
corregirse y volver a confirmar el plan sin efecto.

La política SSH previa sigue disponible y sin cambios para destinos que ya la
tengan. La nueva vía elimina la necesidad artificial de SSH hacia sí mismo, no
permite administrar otra instancia ni reemplaza la aceptación nativa en Linux.

La aplicación de una copia central entrega la observación HTTP al lanzar el worker
finito: no espera su resultado desde el servidor que debe detenerse. La espera
mantendría la petición en el cierre graceful de uvicorn y agotaría TimeoutStopSec.
El intento queda incierto hasta Comprobar / recuperar; no se relanza la copia ni
se amplía el timeout de parada. Preparar, verificar y ensayar no detienen AIO y
conservan su observación acotada habitual.
