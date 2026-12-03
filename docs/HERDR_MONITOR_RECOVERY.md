# Recuperación pasiva del monitor Herdr (F4.3 parcial)

Un fallo persistente de `agent get` ya no provoca una lectura y un evento de error
cada tres intervalos para siempre. El primer reintento conserva tres intervalos;
los siguientes esperan 6, 12, 24, 48 y como máximo 64 intervalos. Este techo limita
la demora entre lecturas, no el tiempo de trabajo ni el número de reintentos.
Usa el intervalo de consulta configurado, sin una nueva opción ni otra cola.

La racha, el próximo instante y una categoría de error quedan en el SQLite de la
aplicación, bajo una clave `herdr_monitor:<job_id>` de `settings`. No cambia el
esquema. Un reinicio conserva ese plazo. Cada trabajo tiene su propio estado y
las transacciones rechazan fallos tardíos que pretendan pisar una lectura válida.
Una lectura válida puede resolver un fallo concurrente, pero no sustituir una
lectura válida más reciente ni un registro corrupto. El primer éxito restablece
la cadencia normal. Se conservan un evento inicial y uno de recuperación; la misma
caída no llena el historial con el mismo texto. No se guarda el error bruto.

Durante la espera se sigue comprobando el recibo local ligado al encargo en cada
intervalo habitual. Si llega, se procesa sin esperar a que Herdr vuelva. Su validez
no depende de esta lectura ni significa que una captura de consola sea completa.
Un estado durable corrupto se conserva, bloquea sólo las lecturas de ese monitor y
se señala una vez; no impide comprobar el recibo ni atender los demás trabajos.

No se repite el prompt, no se crean agentes, no se libera una reserva por un
error, no se cancela el proceso y no se interpreta el timeout como proceso muerto.
Los estados `idle`, `done`, agente perdido y permiso pendiente mantienen el flujo
anterior: no se convierten en éxito, cuota agotada ni autorización nueva. La pausa
de nuevos despachos no interrumpe la conciliación de lo que ya estaba enviado.
No cambia la recuperación de envíos inciertos, la captura final, Inbox, CONTROL ni
el retorno remoto. No se añaden límites de cuota, dinero, CPU, GPU o ejecución.

La comprobación RED de la base muestra siete lecturas en veinte segundos lógicos
con un intervalo de un segundo; este cambio realiza tres, sin reenviar ni perder
reservas. Las pruebas portables usan SQLite real, reloj controlado y transporte
inerte. No acreditan Herdr, proveedor ni host instalados, ni cierran F4.3 completo.
