# Dependencias sin corte por antigüedad

El formulario de programación usa el catálogo completo de tareas. Antes mostraba
sólo las 200 más recientes y reutilizaba ese recorte para validar los IDs. Una
dependencia antigua podía desaparecer del formulario de edición o ser rechazada
como desconocida, aunque siguiera existiendo.

El selector conserva ahora todas las tareas y su última ejecución informativa en
una consulta que recorre el historial de ejecuciones una sola vez. Validar IDs no
consulta ese historial. No genera una lista de parámetros SQL del tamaño del catálogo. La
tarea que se está editando no se ofrece como su propia dependencia. Los IDs que
ya no están disponibles se muestran seleccionados y con aviso, en vez de quitarlos
silenciosamente. La validación sigue rechazándolos hasta su corrección o retirada
expresa; no se inventa una tarea ni se permite eludir el gate.

La búsqueda local permite encontrar título o ID, sin distinguir mayúsculas o
acentos. Sólo oculta opciones no seleccionadas que no coinciden. Nunca borra
opciones, cambia selecciones ni añade una petición de red. Un contador informa
de coincidencias y selecciones. Borrar el filtro devuelve el catálogo completo.
Sin JavaScript, el selector nativo sigue mostrando todas las tareas. Las
selecciones se conservan en el borrador por pestaña y al volver desde preview.
Si el borrador contiene un ID no disponible tras un error, volver a abrir la
edición lo mantiene visible y seleccionado; escribir otro campo no lo elimina.

No hay un nuevo límite de tareas, dependencia, tiempo o ejecución. Se conservan
las validaciones existentes, los conflictos de revisión, la detección de ciclos,
CSRF, deduplicación y la comprobación de dependencias justo antes del envío.
Esta corrección no activa horarios, modifica históricos ni consulta agentes.
No cambia contratos remotos, CONTROL, configuración, permisos o esquema SQLite.

Las regresiones usan catálogos sintéticos de más de 200 y 1000 tareas y HTTP/DOM
locales con transporte inerte. No equivalen a aceptación Windows ni instalación.
