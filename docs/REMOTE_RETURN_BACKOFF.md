# Recuperación pasiva de retornos remotos (F4.3 parcial)

La consulta automática de resultados conserva su cadencia normal de 60 segundos.
Cuando una consulta obtiene un error de transporte o un recibo que no se puede
validar, espera progresivamente: 60, 120, 240, 480 segundos, hasta 64 veces la
cadencia normal. Es el mismo patrón acotado del puente Git administrado, sin un
segundo reloj ni nuevas opciones de configuración.

`return_failures`, `return_last_attempt` y `return_next_check` quedan en el mismo
registro JSON de cada encargo remoto dentro de `remote-machines.sqlite`. Reiniciar
el proceso no reinicia el contador ni adelanta una consulta retenida. Los jobs
antiguos, sin estos campos, conservan su próximo chequeo original basado en
`updated_at + 60`. Un fallo de un job no cambia la fecha de otro.

Una respuesta válida, incluso obtenida por la consulta manual existente, borra
la racha de errores y vuelve inmediatamente a la cadencia normal. La consulta
manual no espera al plazo automático. Una respuesta fallida atrasada no puede
sobrescribir una respuesta válida más reciente ni restaurar su demora anterior.

Un error no significa `NO_CHANGE`, proceso muerto ni fracaso técnico del trabajo:
se conservan el último recibo, identidad, cursor y estado técnico junto al error.
Pausar nuevos despachos permite seguir conciliando; deshabilitar la máquina
mantiene detenidas las consultas automáticas, sin borrar historial ni plazos.

Sólo se repite la lectura pasiva `results`. Nunca se repite `dispatch`, no se crea
otro ID, no se llama al modelo, no se aceptan entregas ni se cambian cuotas.
Un envío incierto sigue incierto hasta obtener evidencia o conciliarlo por el
mecanismo existente. Este cambio no impone un timeout de ejecución ni dice que
una falta de respuesta implique que el agente se detuvo.

Las pruebas son SQLite y transporte inerte. Esta unidad no sustituye los límites
de recursos/gasto, las pruebas reales del proveedor ni la aceptación instalada
del resto de F4.3.
