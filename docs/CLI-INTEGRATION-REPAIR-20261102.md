# Reparación operativa de las cuatro CLI — 2 noviembre 2026

Se instalaron versiones selladas en RPMINC, PERSONAL, LupItA Station y TCNA.
Se conservaron los proyectos, sus namespaces y conversaciones. TRR, Worker y
los servicios web de Station no forman parte de esta intervención.

## Estado instalado

| CLI | Release activa | Ejecución real comprobada |
| --- | --- | --- |
| RPMINC | v3-project-cli-70e25c210ccc | 20261102-133512-5be9e753 |
| PERSONAL | v3-project-cli-f78cc0fe1bc0 | 20261102-133415-687c2f55 |
| Station | v3-project-cli-c526bfb582b2 | 20261102-133706-2062103e |
| TCNA | v3-project-cli-fec0d15d0d3c | 20261102-133512-de4b1706 |

Las cuatro ejecuciones: elección real de Jev, trabajador Codex Personal,
salida cero, respuesta comprobada con `LUPITA_POOL_OK`, recibo de resultado
asociado a la decisión y entrega automática a Obsidian después de salir el
controlador. Son pruebas sintéticas de integración, no certificación de tareas
empresariales futuras. El estado correcto es `RESPONSE_READY`, no una afirmación
de verificación independiente de un cambio en producción.

## Causas corregidas

1. Las versiones instaladas seguían en R12/asesoría guarded, mientras las mejoras
   de Master y del kit estaban sólo en fuente. Wrappers, hooks, descriptor,
   configuración privada y registro del footer apuntan ahora a la misma release.
2. Faltaba el transporte Jev en el kit y el modo director se interpretaba como
   Shadow. Se activa Jev por proyecto; el algoritmo conserva autoridad Shadow.
3. Una opción `hold` competía con 63 trabajadores intercambiables. Jev ahora
   decide viabilidad y trabajador por separado, en una única consulta.
   El catálogo excluye candidatos no disponibles, identidades/modelos/efforts
   incompatibles. Las guardas operativas no sustituyen la selección de Jev.
4. Shadow registra decisiones y resultados reales, aprende frecuencias por
   contexto y produce predicciones observacionales. No se ha demostrado mejora
   de calidad ni se habilita relevo automático al agotarse Jev.
5. Codex Personal tenía sesión vencida. El usuario la renovó; se comprobó su
   identidad y cuota. El panel muestra las ventanas efectivamente publicadas,
   incluida una ventana de 30 días si el proveedor la usa, sin llamarla semanal.
6. El panel de TCNA podía caer en una ruta genérica y tenía un argumento duplicado.
   Se valida el binding sellado y se conserva el registro compartido de RPM.
   Las cuotas se actualizan en un proceso separado, con bloqueo y límite de
   frecuencia de 15 minutos. El renderizado no espera consultas de proveedores.
7. Obsidian usaba una ruta de salud distinta al panel y un plazo insuficiente para
   arrancar MCP. Las tareas ordinarias admiten una lectura acotada a seis segundos;
   las reuniones mantienen la ruta rápida. Lectura, entrega y antigüedad se ven
   en el footer. Station conserva memoria local `station` y vault `ultron-station`.
8. La entrega automática da un plazo completo por escritura, hasta tres nuevas
   por lote, prioriza el recibo propio y conserva los intentos inciertos.
9. Se conservó el mecanismo de TCNA para reanudar una conversación registrada
   cuyo `workspace_uris` está vacío. Se compararon los 4,385 pasos anteriores,
   sin pérdidas ni cambios. La terminal vuelve a estar conectada al mismo historial.
10. Los lanzadores verifican SHA256 con .NET: no dependen de que `Get-FileHash`
    esté disponible en una sesión nueva de Windows PowerShell. Footer en UTF-8.

## Validación y evidencia

- Suite completa: 474 pruebas, 473 aprobadas y una omitida.
- Pruebas adicionales posteriores de wrapper/integración y footer aprobadas.
- Cuatro sellos y cuatro paneles comprobados; Enterprise/GitLab permanecen retirados.
- Cuatro pruebas MCP de lectura/escritura/contexto y cuatro entregas automáticas
  reales de resultados, sin enqueue/flush manual para estas últimas.
- Un tercer trabajador simultáneo fue bloqueado por el límite local de dos
  ejecuciones de la cuenta. No ejecutó nada; Station se comprobó después, al
  liberarse capacidad. No se saltó ese límite.
- RPM conserva un registro histórico incierto con un intento. No fue reenviado.
  Los checkpoints nunca intentados sí pueden entregarse por el proceso normal.

Evidencias privadas y respaldos: `C:\LupItA-Backups\20261102-cli-integrations`.
Ver `accepted/all-tests.log`, `accepted/panel-and-seals.json`,
`accepted/tcna-resume.json`, `memory-acceptance.json` y
`memory-automatic-outcome-acceptance.json`. No publicar esos respaldos.

## Mantenimiento

Fuente común: `templates/project-cli-kit`. Instalador:
`scripts/repair_project_integrations.py`. Crear una nueva release con pruebas y
sellos; cerrar sólo la sesión de destino en un punto seguro antes de activarla.
Conservar los recibos y la conversación de ese proyecto. No editar archivos
dentro de una release activa ni reiniciar solicitudes históricas inciertas.

Rama local: `fix/four-cli-director-20261102`. Esta intervención no hace push,
merge ni cambios de facturación. Los Bridges conservan sus conexiones anteriores;
sus contadores no equivalen a una nueva certificación de conectividad.
