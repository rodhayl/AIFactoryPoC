# Ampliar vínculos desde GUI

La ficha ofrece una consulta SSH explícita del inventario, selección de destinos
existentes y preparación del mismo plan de Lifecycle. GET sólo muestra registros
retenidos. La consulta no amplía permisos ni arranca agentes o conversaciones.

## Identidad y permiso

- El wizard nuevo usa exclusivamente `agent_session.value` declarado por Herdr,
  con identidad completa de pane/terminal/workspace y tipo compatible. No llama
  `conversation_of`, no activa su fallback de procesos y no cambia ese mecanismo
  legado utilizado por otros recorridos.
- La procedencia se muestra: `herdr_agent_session`, `configured_binding` o
  `control_source`. Si no se acredita identidad actual, los vínculos existentes
  siguen conservados y aparecen como registrados/desconocidos. No se inventa un
  hilo sustituto ni se bloquean otras opciones válidas del inventario.
- Un nombre/ruta sólo hace compatible una opción. La selección explícita fija el
  proyecto, agente e hilo mediante hash de toda la identidad; se vuelve a observar
  antes del plan y de aplicar. Cambio de identidad o tipo no se acepta por alias.
- Por defecto, añadir prepara sólo observación. Habilitar despacho exige marcar
  ese permiso y confirmar el relevo del hilo existente. La confirmación de alcance
  central es independiente y visible: suma sólo proyectos seleccionados y, si se
  habilita despacho, sus agentes exactos. Conserva todos los permisos anteriores.

## Aplicación y recuperación

Guardar alcance central no modifica todavía el puente. Si el plan remoto falla,
la GUI indica que el alcance se guardó y que los vínculos no se aplicaron. Se
conserva la selección para corregirla. No hay secretos, rutas o ejecutables
editables en el formulario.

Aplicar usa `Lifecycle.plan/execute(add_bindings=...)` y `merge_bindings` existentes,
con backup/journal y confirmación de SHA/token. En un puente ya instalado utiliza
su release actual, nunca vuelve por accidente al checkout antiguo del perfil.
No se sustituyen vínculos ni se cambian permisos de los que ya existían. El
inventario no ofrece «Aplicar». La recarga compartida requiere pausar nuevas tareas
y muestra el alcance del plan. Después hay que verificar capacidades y habilitar
explícitamente. No se envía un prompt de prueba como efecto del alta.

Las pruebas usan Lifecycle real con systemd/Herdr inertes: inventario sin efectos,
identidad nativa sin fallback, ausencias/tipo incompatible, preservación de vínculos,
merge readonly/dispatch, release actual, CSRF, autorización explícita, repetición y
formularios obsoletos. No equivalen a instalación ni aceptación en una VM real.
