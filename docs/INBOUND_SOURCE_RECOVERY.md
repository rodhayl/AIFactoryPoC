# Recuperación pasiva de fuentes configuradas (F4.3)

La bandeja conserva su reloj existente y consulta una fuente habilitada por tick. Una lectura válida mantiene la frecuencia configurada (60 s por defecto, o la frecuencia local/TOML de esa fuente). No se crean hilos, agentes, envíos ni consultas adicionales.

Si una lectura falla, conserva el checkpoint y toda evidencia anterior, muestra `UNKNOWN` y retrasa el próximo intento automático: un intervalo tras el primer fallo, dos tras el segundo, cuatro tras el tercero, hasta un máximo de 64 intervalos. El contador y `next_refresh_at` sobreviven al reinicio. Este estado no significa `NO_CHANGE`, proceso muerto ni encargo fallido.

Una consulta manual sigue permitida antes del siguiente intento automático. Cuando cualquier lectura válida termina, incluido un resultado con más páginas pendientes, elimina el error, pone el contador a cero y recupera el intervalo normal. No duplica eventos ni adelanta el cursor si la lectura falla. Un fallo tardío de una consulta cuyo cursor ya fue reemplazado por un éxito concurrente se descarta; no sobrescribe el éxito ni su siguiente fecha.

Cambiar la frecuencia local mantiene su comportamiento anterior: agenda un intento a un nuevo intervalo desde el cambio, sin borrar el historial de fallos. El siguiente fallo usa esa frecuencia actual y el contador conservado; el siguiente éxito recupera esa frecuencia sin backoff. Una edición mientras la lectura está en curso no pierde la preferencia ni descarta un resultado válido. Repetir el mismo valor no pospone la consulta.

El contador utiliza `settings` con una clave interna `inbound.failures.<identidad>`, separada de `inbound.interval.<identidad>`. No hay migración, archivo nuevo de estado ni cambio de interfaz. Se aísla por vínculo completo, no por un nombre reutilizable de fuente. Un contador corrupto se conserva y bloquea sólo la lectura afectada antes de E/S; el reloj puede seguir atendiendo otras fuentes sanas. No se reinicia a cero silenciosamente ni se modifica su fecha; si ninguna fuente sana está pendiente, la consulta mantiene el error explícito. Deshabilitar una fuente conserva evidencia y contador sin consultarla.

Esto sólo limita reconsultas de fuentes de retorno ya configuradas. No reintenta envíos inciertos, no cambia cuotas ni presupuestos, no interpreta un timeout como terminación y no amplía permisos. Los límites globales de recursos y proveedores siguen fuera de este delta.
