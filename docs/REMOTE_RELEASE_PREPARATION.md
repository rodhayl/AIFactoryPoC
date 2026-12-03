# Preparación aislada de releases desde la GUI

## Alcance

Esta fase prepara código y dependencias. **No instala, actualiza ni arranca el
servicio**, no habilita una máquina y no crea agentes o hilos. Usa el journal
administrativo y el transporte SSH existentes. El código, el venv y el estado
anteriores permanecen intactos; no se resetea, limpia ni adopta otro checkout.

El formulario permite seleccionar únicamente un SHA Git completo de 40 caracteres.
Un perfil propiedad del usuario remoto fija el repositorio privado autorizado,
releases_root, state_dir, Python 3.12 y uv ya existentes. El ejemplo de esquema es
`config/examples/remote-release-preparation.json`; sus valores son placeholders,
no acceso configurado ni prueba de privacidad de un repositorio real. No contiene
secretos. La afirmación de repositorio privado debe comprobarse en el proveedor
antes de configurar un destino real.

La preparación requiere permisos `prepare_release` y `review` del perfil SSH y
la ruta fija `release_config`. `bootstrap_python` puede fijar el intérprete 3.12
existente; por defecto se intenta `/usr/bin/python3`. No hay instalación automática
de Python, uv, confianza SSH, credenciales, Serve o permisos. Cada requisito
faltante queda pendiente; no equivale a preparado.

## Máquina sin checkout AIO

`remote_bootstrap.build_bootstrap` transfiere por el SSH autenticado un conjunto
cerrado de fuentes stdlib del propio candidato, su SHA256 y la misma solicitud
administrativa. El comando Python aislado tiene forma fija. Valida allowlist y
hash, materializa un paquete temporal privado y llama al mismo
`remote_admin.handle`. No se crea otro instalador, daemon ni journal. No se
incluyen TOML/JSON de configuración, claves o credenciales en el bundle.

La ausencia de Python o del perfil local puede identificarse antes de entrar en
el handler como requisito faltante. Después de entrar, un fallo es incierto hasta
conciliar; nunca se interpreta una respuesta perdida como permiso para repetir.
Esto necesita la integración del selector `prepare_release` y sus ancestros de
recuperación en `remote_admin`/`remote_admin_ssh`, incluida en la unidad Lifecycle.

## Plan, aplicación y recuperación

1. Consultar el plan comprueba versiones de Git/uv/Python y acceso de lectura al
   Git privado con la autenticación existente. Rechaza reescrituras de URL.
2. El plan fija máquina/autoridad, SHA, ruta aislada y token. No crea checkout,
   venv, estado ni instala dependencias.
3. Aplicar guarda intención y progreso durable antes de los efectos. Crea un
   checkout nuevo `releases_root/SHA` y usa `fetch`/checkout detached de ese SHA.
4. Valida ficheros Git requeridos, lock Python 3.12, fuentes PyPI oficiales y
   hashes de artefactos. `uv lock --check --offline` comprueba coherencia sin
   regenerar el lock; `uv sync --frozen` instala en la venv propia sin descargar
   Python ni usar configuración ambiental de uv.
5. Verifica SHA, árbol seguido limpio, lock preservado y dependencias presentes.
   El recibo declara **preparada**, no instalada. El historial GUI conserva estado,
   diagnósticos y progreso; GET no abre SSH.
6. Una preparación interrumpida conserva checkout y recibo parcial. La revisión
   administrativa puede conciliarla sin repetir descargas. Un nuevo plan explícito
   puede reanudar un checkout propio y limpio; jamás hace reset/clean sobre cambios.
   Un checkout incompleto no verificable permanece bloqueado y conservado.

Preparar una release es independiente del servicio en ejecución y no requiere
pausarlo. Instalar o actualizar usando la release preparada es otra operación con
los controles de impacto/actividad existentes. La recuperación no acredita éxito
de la preparación ni acepta el trabajo de una aplicación.

## Verificación y límites de esta unidad

Pruebas con repositorios Git locales temporales reales, comandos de dependencias
inertes y Python aislado para el bootstrap. Cubren plan sin efectos, SHA y entorno
fijados, requisitos faltantes, checkout ajeno, fallos parciales/reanudación,
sanitización, digest del bundle, rechazo de fuentes alteradas, CSRF y formulario.
No se ha contactado una VM, usado credenciales reales ni instalado dependencias.

La GUI incluye un wizard separado de vínculos existentes. La preparación de
código no constituye por sí sola el alta completa: seleccionar identidad,
autorizar el alcance y aplicar el plan de vínculos son operaciones diferenciadas.

Los subprocesos finitos de preparación crean artefactos nuevos con umask 0077,
sin cambiar permisos existentes ni la máscara del servicio. Una preparación
parcial insegura se conserva y requiere conciliación. La GUI permite confirmar
review aunque muestre requisitos pendientes: review no repite descargas ni
instalación y no declara preparada la release. Un nuevo intento sigue necesitando
otro plan explícito una vez resuelto su requisito.
