# Consultar horarios con especificación ilegible

Alcance acotado: JSON de `schedules.spec_json`. No es una migración, un editor de
JSON ni una reparación automática de la base. No certifica cualquier corrupción
de otros JSON, relaciones o columnas de SQLite.

En la base `99b7a1d`, un solo `spec_json='[]'` rompe con HTTP 500 el listado de
programaciones, tablero, lista, agenda, detalle y editor. La recuperación del
reloj no basta si la persona pierde acceso a los registros y horarios sanos.

La nueva proyección distingue una especificación legible de una desconocida:
comprueba forma y tipos, aritmética finita, zona y fechas representables, con las
reglas existentes de Spec. No aplica mínimos del formulario ni impone otro límite
de intervalo. Nunca convierte datos dañados en UTC, horario vacío o recurrencia
válida por defecto. El reloj y `_fire` no se cambian.

- Listado, tarjetas, tarea, centro de control y agenda siguen mostrando los
  registros sanos. Un horario ilegible se marca y enlaza a su registro conservado.
- La agenda mantiene las ocurrencias ya registradas pero omite las predicciones
  de ese horario, con advertencia explícita. No omite ni avanza nada en SQLite.
- Una tarea sin trabajo activo y con horario desconocido requiere comprobación;
  no se presenta como horario terminado ni éxito global por su última ejecución.
  Los trabajos activos o inciertos mantienen su estado y atención previa.
- El detalle degradado muestra identidad, estado registrado, vínculos de
  ocurrencias/trabajos y tipos/fechas de eventos. No renderiza el JSON inválido ni
  textos técnicos del historial. No afirma un próximo disparo válido.
- No abre el editor con valores inventados: devuelve una explicación 409 y enlace
  al registro. Conserva la acción explícita de pausa existente, con identidad y
  CSRF habituales; no añade reanudación, omisión o reparación sobre datos ilegibles.

Todos los GET siguen sin escrituras, reparación, encolado o envío; no añaden
consultas a Herdr o remotos. La navegación sana, redirecciones remotas y controles
existentes se conservan. Este cambio no modifica los endpoints de escritura ni
promete procesar formularios antiguos contra cualquier registro corrupto.

Las pruebas HTTP usan SQLite real y adaptadores inertes: datos malformados, tipos
JSON erróneos, fechas imposibles, NaN, tipos numéricos inválidos, estados inciertos,
no duplicación, CSRF, pausa explícita y equivalencia de datos antes/después del GET.
La prueba DOM añade semántica con y sin JS, no aceptación visual nativa/Windows.
No hay cambios de esquema, configuración, proveedores ni despliegue.

## Aritmética representable de la vista

Un JSON con forma válida también puede desbordar al calcular candidatos. Detalle
(cinco previsiones) y agenda (300 dentro del periodo, como antes) aíslan esa
excepción por horario, descartan el prefijo incompleto y muestran advertencia.
Una agenda que termina antes del candidato extremo conserva su resultado válido;
no afirma que el horario completo sea interpretable. El detalle pasa a la consulta
de registros sin fechas inventadas. Se detecta también falta de avance por
redondeo flotante para no quedar atrapado en un intervalo retenido diminuto.
No se exige un intervalo mínimo nuevo ni se cambia la aritmética del reloj.
El editor conserva sus validaciones existentes si la especificación tiene forma
legible; un fallo de predicción no reescribe ni sustituye sus datos.
