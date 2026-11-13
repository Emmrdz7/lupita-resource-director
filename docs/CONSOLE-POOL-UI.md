# Panel de recursos de la consola — 3.6.1

Este parche recupera el panel del pool mientras se escribe y mientras se ejecuta una tarea. El frontend utiliza el backend protegido existente: Jev conserva la selección, el director programático permanece en shadow y cada proveedor mantiene su conversación y sus comprobaciones de ejecución.

## Uso

- El pie muestra cuotas y reinicios disponibles, Jev, Obsidian, Bridges y el estado remoto del proyecto abierto. Los porcentajes describen las bolsas compartidas; un modelo no obtiene una cuota independiente por aparecer en el catálogo.
- `/usage` muestra el detalle del pool. `/command` abre la selección local de modelo; no envía ese texto a un proveedor. `/status` permite consultar la actividad registrada.
- Enter envía una solicitud; Alt+Enter agrega una línea. El texto pegado se revisa antes de enviarlo. El panel conserva el espacio del editor y ajusta sus líneas al ancho de la terminal.
- Durante el trabajo, una sola vista coordina la salida y el pie. Una aprobación devuelve temporalmente el control al editor. Ctrl+C conserva la interrupción y sus evidencias; no reenvía automáticamente la solicitud.

## Datos y colores

`console_display.py` lee cachés y recibos locales del proyecto, con tamaño y tiempo acotados. El refresco visual puede releer esos archivos; no consulta cuotas remotas, ejecuta proveedores, abre navegadores ni recupera documentos de Obsidian. Los contadores del director usan evidencia disponible y acotada, no acreditan por sí solos un modelo entrenado.

Las etiquetas de los recursos y los indicadores de consumo tienen funciones distintas. Las cuotas conservan verde intenso desde 75%, amarillo desde 50% y rojo desde 25%; debajo de 25% se alterna el rojo y a cero aumenta la frecuencia. La representación depende de las capacidades y la profundidad de color de la terminal. Los datos ausentes o antiguos se identifican como tales; no se convierten en disponibilidad ni saldo cero.

Obsidian muestra su configuración y los recibos de lectura existentes. Los Bridges muestran las evidencias de su transporte. Una URL remota antigua no basta para declarar una conexión activa. El panel no inicia verificaciones pagadas para mejorar esos indicadores.

## Módulos y entrega

- `scripts/console_display.py`: lectura y presentación del estado local.
- `scripts/console_live.py`: propietario de la salida mientras trabaja el ejecutor, sin consumir el teclado ni iniciar tareas.
- `scripts/console_input.py` y `scripts/project_console.py`: editor y enlace con la vista, conservando el identificador y contexto de cada solicitud.
- `templates/project-cli-kit`: exige los dos módulos visuales y los incluye en el proyecto de Visual Studio, manifiesto y artefacto 3.6.1.

Para instalaciones existentes se prevé actualizar únicamente el host de la consola verificado. Los controladores, adaptadores, cuentas, reglas de ejecución, memorias y conversaciones mantienen sus bindings. La actualización se aplica con la consola inactiva, sin detener tareas ni restaurar historiales. Una versión de host 3.6.1 puede acompañar a un controlador 3.6.0: son componentes distintos.

Antes de publicar, sincronizar el frontend terminado, regenerar el manifiesto y el artefacto, y ejecutar las pruebas de presentación, empaquetado aislado y preservación. Los archivos visuales deben coincidir byte a byte con sus copias selladas. Esta entrega mejora la visibilidad; los estados de conexión y cuotas siguen dependiendo de evidencia real.
