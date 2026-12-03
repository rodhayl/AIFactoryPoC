# Agentes observados y destinos configurados

La página **Agentes y reservas** consulta una vez `herdr agent list` mediante el
adaptador existente. Muestra todas las sesiones que devuelve Herdr, aunque no
figuren en la configuración de AIOrchestrator, además de los destinos
configurados sin sesión observada. No tiene una ventana de 100 o 200 agentes.

- **Sólo observado:** se ve en Herdr, pero no se incorpora a los formularios ni
  obtiene permiso de despacho por aparecer aquí.
- **Configurado para encargos:** existe una relación explícita de perfil y
  proyecto Herdr en la configuración. No significa disponible ni autorizado
  para un encargo concreto. El despachador conserva sus comprobaciones.
- **Estado y reservas:** se separan el estado que Herdr comunica, la pausa de
  nuevos despachos y las reservas de agente, proyecto y conversación. Un agente
  inactivo o un turno terminado no acreditan un objetivo cumplido.

La unión usa exclusivamente el nombre gestionado exacto
`orq-<perfil>-<proyecto>`. No deduce permisos o proyectos por la carpeta, el tipo,
un prefijo parecido o un nombre normalizado. Los duplicados idénticos se
colapsan; un nombre repetido con datos distintos se muestra como ambiguo, no
como disponible. Las filas identificables de una respuesta incompleta se
conservan con aviso. Un error conserva la configuración y muestra estado
desconocido, nunca una lista vacía confirmada o una observación anterior.

La consulta lleva fecha. **Ver todos / actualizar** relee Herdr y limpia los
filtros. Proyecto y perfil sólo filtran relaciones configuradas; la búsqueda
incluye nombres, tipos y ubicaciones observadas. Se muestran únicamente campos
de identidad/estado/ubicación, no payloads completos, variables de entorno,
prompts o conversaciones. El contenido observado se escapa como texto.

Es una vista de sólo lectura: no escribe configuración, estado o reservas; no
arranca, reanuda ni envía trabajo; no consulta terminales, conversaciones ni
procesos; no hace llamadas a modelos. La portada conserva su resumen de
destinos configurados. El inventario completo está en **Agentes**.

## Validación

`tests/test_agent_catalog.py` cubre proyección, respuestas parciales/erróneas,
deduplicación, filtros, 250 sesiones, pausa/reservas, HTML y protección de acceso,
lectura única, ausencia de escrituras/efectos y rechazo de un destino externo
no configurado. El límite CLI se prueba con transporte inerte. Son pruebas de
desarrollo sintéticas, no una campaña real sobre un servidor Herdr instalado.

Tras integrar e instalar el candidato, contrastar la página con `herdr agent
list` en ese servidor usando el mismo socket. Comprobar que las sesiones
externas aparecen sólo observadas y que los destinos configurados siguen
separados. No enviar encargos ni arrancar agentes para comprobar este catálogo.
