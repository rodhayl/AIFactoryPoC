# Agentes ACP en un proyecto

El puente usa ACP v1 por stdio para Antigravity, Factory Droid y Claude. Codex
conserva su app-server nativo. Los proyectos pueden tener varios destinos con
distinto agente y sesión, y los encargos inmediatos y programados conservan el
destino exacto. La reserva de escritura del checkout sigue siendo compartida.

| Backend | Perfil visible | Ejecutable absoluto en el host del puente |
| --- | --- | --- |
| `antigravity` | `agy`, `agy2` … `agy7` | Lanzador existente del perfil, seguido por `acp` |
| `droid` | `droid` | Binario `droid`, seguido por `exec --output-format acp` |
| `droid` | `droid-alt` | `scripts/droid-alt-acp` de la instalación del puente |
| `claude` | `claude` | `claude-agent-acp` de la distribución independiente fijada del adaptador |

## Configuración

Para Antigravity se conserva `agy_launcher` en los vínculos existentes. En
destinos nuevos puede usarse `acp_launcher` para cualquier proveedor ACP. Usa
uno de esos campos, junto con el mismo proyecto, agente y `thread_id` exacto
autorizados. El navegador muestra el perfil, sin exponer la ruta del ejecutable.

- **En el servidor central**, una entrada por destino en `[[local_project_bridges]]`.
  Usa un `machine_id`, `agent_id` y `thread_id` distintos por destino, con el mismo
  `project_id` y `project_path` cuando comparten un checkout. El lanzador define
  el proveedor. Conserva `enabled`, `dispatch_enabled` y `handoff_confirmed`
  según el alcance de la cesión.
- **En una máquina con puente remoto**, usa `backend` y `acp_launcher` en el
  vínculo y configura el agente del proyecto como `agy`, `droid` o `claude`.
  Completa la autorización y verificación central desde **Máquinas**. Un agente
  anunciado no se añade al alcance automáticamente.
- **Droid alternativo** usa el perfil preparado por la instalación existente, con su
  `HOME` y configuración propios, su binario `~/.local/libexec/droid` y los enlaces de
  historial que ya existan. El lanzador ACP no ejecuta las reparaciones del
  alias interactivo. Rechaza credenciales de perfil enlazadas o duplicadas
  y la coincidencia de cuenta detectada por la caché. No elimina credenciales,
  modifica el historial ni activa una cuenta.
- **Claude** usa la distribución independiente `0.108.0` verificada durante la
  integración. Conserva juntos `claude-agent-acp` y su `claude` adyacente.
  AIO comprueba la sesión de cuenta con `claude auth status --json` sin mostrar
  su respuesta. Si no hay login, la consulta muestra ese motivo y el puente
  rechaza el encargo antes de enviar un prompt. La aplicación no hace login.
  [Releases de Claude ACP](https://github.com/agentclientprotocol/claude-agent-acp/releases/tag/v0.108.0)

El puente comprueba el proveedor, el directorio y la sesión mediante ACP, y
usa `session/resume` o `session/load` antes de un único `session/prompt`. La
conversación debe existir y estar cedida al puente. Si dos perfiles ven el
mismo historial, vincula cada conversación sólo una vez. No uses una sesión
que siga recibiendo mensajes en otra interfaz. Los permisos que requieren
intervención siguen a cargo del operador.

**Máquinas → Consultar agentes ahora** comprueba identidad y capacidad sin
enviar trabajo. **Nuevo encargo** conserva el perfil, proyecto e hilo elegidos.
El retorno se valida por sesión, despacho, proveedor y resultado del
protocolo. Un reinicio puede releer un terminal retenido. Si el efecto del
envío quedó incierto, el puente conserva el registro sin repetir el prompt.
La aceptación sigue siendo una decisión del operador.



## Perfiles visibles antes de vincular una sesión

En un proyecto de pruebas se puede configurar un perfil local ACP con
`thread_id = ""`. Deja `enabled`, `dispatch_enabled` y `handoff_confirmed` en
falso y omite `state_dir`. El perfil aparece en **Agentes**, **Máquinas** y
**Nuevo encargo**. El botón **Comprobar** negocia ACP y, en Claude, comprueba el
login sin iniciar un turno ni crear sesiones. El resultado fechado queda visible
en las lecturas posteriores, sin volver a consultar el proveedor. Un perfil sin vínculo no se
registra como máquina despachable. Cuando tengas la sesión exacta, completa
el vínculo y usa la verificación y habilitación habituales del puente.
