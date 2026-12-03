# Elegir un destino de ejecución

| Destino | Configuración del operador | Comprobante que conserva AIO |
|---|---|---|
| Herdr | Proyecto con checkout, agente gestionado o sesión existente y socket local autorizado | Estado de cola, reserva y fichero de resultado vinculado al encargo |
| Codex nativo | Puente con proyecto, directorio, ejecutor, hilo exacto y app-server verificados | Intención anterior al envío, identificador de turno y resultado terminal correlacionado |
| ACP | Lanzador permitido del proveedor, directorio, sesión verificada y cesión explícita | Journal de despacho anterior a `session/prompt`, proveedor, sesión y resultado |
| Git | Repositorio y remoto explícitos, rama de entrada, rama de retorno y vínculo con el propietario | Solicitud, commit observado, cursor y recibo vinculado |
| CONTROL | Proyecto en modo `control`, lector y propietario existentes, destino de publicación explícito | Encargo inmutable por ocurrencia y referencia con digest en el CONTROL |

El planificador, el reloj y la cola usan SQLite. Conserva el directorio de datos, los checkpoints y los journals al actualizar. Un propietario ocupado, un resultado ilegible o un acuse perdido requieren consultar el intento original. La aceptación del operador es una decisión independiente que puede seguir pendiente después de recibir un resultado técnico.

Para registrar una máquina remota, parte de `config/remote-bridge.example.json`. El ejemplo empieza deshabilitado. Ajusta la ruta de configuración, la identidad de la autoridad, el directorio de estado y el vínculo del destino que controla ese operador. La variable de secreto se aprovisiona aparte. Confirma la identidad y los permisos del puente antes de habilitar un despacho. [Vínculos de máquinas](REMOTE_BINDINGS_WIZARD.md) · [Perfiles ACP](ACP_PROVIDERS.md)

Un proyecto con CONTROL necesita su propio checkout y un propietario que ya lea el canal. Este fragmento muestra el formato de la entrega programada. Conserva los permisos de la rama y de la identidad Git que la actualizaría.

```toml
[[projects]]
id = "example"
label = "Proyecto con CONTROL"
path = "/ruta/existente/al/proyecto"
mode = "control"
control_state = "/ruta/existente/al/estado/state.json"

[projects.control_delivery]
enabled = false
remote = "origin"
remote_url = "git@github.com:organizacion/repositorio-privado.git"
branch = "coordination/authorized-branch"
control_path = "docs/coordination/CONTROL.md"
assignments_dir = "docs/coordination/scheduled-assignments"
```
