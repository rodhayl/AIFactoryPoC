# Un equipo. Dos solicitudes. Una reserva. / One device. Two requests. One booking.

Ejemplo funcional independiente de la historia de AIFactoryPoC: calendario, API HTTP y SQLite comparten una regla comprobable. No presenta una ejecución acreditada de AIFactoryPoC ni un sistema de reservas listo para producción.

Standalone working example for the AIFactoryPoC story: a calendar, HTTP API and SQLite share a testable rule. This is not an accredited AIFactoryPoC run or a production-ready booking system.

## Ejecutar / Run

Python 3.10 o posterior, sin paquetes adicionales. / Python 3.10 or later, no extra packages.

```sh
python3 app.py
```

Abre / Open **http://127.0.0.1:8765/**. En Windows, usa `py app.py` si `python3` no está disponible. / On Windows, use `py app.py` if `python3` is unavailable.

1. Elige un día y un hueco libre. / Choose a day and an available slot.
2. Pulsa **Enviar dos solicitudes simultáneas**. Son dos peticiones reales: una recibe **201**, la otra **409**. / Click **Send two concurrent requests**. Two real requests return **201** and **409**.
3. El calendario muestra una sola reserva. Cancélala y repite: el hueco vuelve a estar libre. / The calendar shows one booking. Cancel it and retry: the slot is available again.
4. Recarga o reinicia el servidor: la reserva activa se conserva. / Reload or restart the server: the active booking persists.

La interfaz incluye español e inglés. / The interface supports Spanish and English.

## Comprobar / Test

```sh
python3 -m unittest -v test_app.py
```

Seis pruebas del servidor HTTP real: carrera concurrente; cancelación y nuevo uso conservando historial; independencia de horas y días; rechazo de entradas inválidas; persistencia tras reinicio; entrega del calendario.

Six tests through the real HTTP server: simultaneous requests; cancellation and rebooking with history; independent slots and dates; input rejection; restart persistence; calendar delivery.

## La decisión importante / The important decision

La disponibilidad mostrada puede quedar obsoleta. La base de datos decide mediante un índice único para `(equipo, día, hora)` **sólo en reservas activas**. No basta con consultar si el hueco está libre y después insertar. La cancelación cambia el estado sin borrar el historial.

Displayed availability can become stale. A unique database index on `(equipment, day, start)` for **active bookings only** selects the winner. Checking availability before inserting is insufficient. Cancellation changes status without deleting history.

## Alcance / Scope

- Un equipo sintético; franjas de una hora de 09:00 a 17:00, horario local del equipo. No interpreta husos ni convierte horas. / One synthetic resource; one-hour slots from 09:00 to 17:00, equipment-local time. No timezone conversion.
- Base local `reservations.sqlite3`, creada al iniciar. Para empezar de cero, detén el servidor y elimina ese archivo. / Local `reservations.sqlite3`, created at startup. To reset, stop the server and delete that file.
- El servidor escucha sólo en `127.0.0.1`. **Sin autenticación: sólo datos ficticios; no exponer a Internet.** / Loopback-only server. **No authentication: fictional data only; do not expose it to the Internet.**
- No incluye despliegue, usuarios reales, correo, facturación ni integración con modelos. / No deployment, real users, email, billing or model integration.
- Material original del ejemplo, licencia MIT. / Original example material under the MIT license.
