# Instalación Linux

Usa un checkout propio y Python 3.12. El instalador comprueba el lock, prepara el intérprete de la aplicación y conserva un manifiesto local para la retirada. Requiere acceso a las distribuciones oficiales de uv y a las dependencias de PyPI cuando faltan en la máquina.

```sh
cp config/local.example.toml config/local.toml
# Edita public_origin, allowed_hosts y allowed_logins para tu instalación.
./install.sh --config config/local.toml
./python.sh -m orchestrator --config config/local.toml --check-config
./run.sh --config config/local.toml
```

El servidor escucha en loopback. La interfaz confía en la identidad que inserta el proxy autorizado de Tailscale Serve y comprueba el origen de las operaciones. Protege el host frente a clientes locales que pudieran falsificar las cabeceras. El ejemplo empieza sin proyectos, agentes, puentes ni llamadas de modelo habilitadas. Cada operador configura sus propias rutas y permisos. La base, los diarios y las credenciales se generan en la instalación del operador.

Para desarrollo, crea un entorno separado con `uv sync --locked --python 3.12`. Ejecuta las pruebas desde ese checkout sobre directorios desechables. Mantén los datos de cualquier instancia operativa fuera del ensayo.
