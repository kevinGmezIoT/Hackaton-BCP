# Vigía y FrontendHackatonCIO en servidores separados

La criticidad del incidente se comunica separada del riesgo de la acción. En `detectar_anomalia.resultado`, `criticidad=alta`, `impacto_actual=true` y `minutos_para_cruce=0` indican una medición que ya iguala o supera el umbral, incluso con meseta, tendencia descendente, z-score pequeño o pocas muestras. El estado de proyección es `threshold_exceeded`: el impacto ya fue observado y no depende de una extrapolación. La ausencia de muestras mantiene la latencia desconocida. El mensaje final conserva el diagnóstico completo y ante métricas sobre el umbral comienza con «Servicio degradado — criticidad alta», aunque no haya un rollback nuevo que proponer. La UI original no consume estos campos para su insignia de estado; el resumen y el texto del agente sí expresan la degradación sin modificar el frontend. Un revert en GitHub o respuestas HTTP 200 no prueban recuperación ni identifican la versión cargada en el servidor local.

El frontend y su puente conservan el contrato de `FrontendHackatonCIO/api/README.md`. Las adaptaciones viven en Vigía. El navegador accede al servidor del frontend. Ese servidor recibe eventos del agente y hace las llamadas opcionales de chat e investigación hacia el servidor de Vigía.

## Configuración de las dos laptops

| Proceso | Archivo de configuración | Valores que deben acordarse |
| --- | --- | --- |
| Vigía | `.env` en la raíz del agente | `VIGIA_HOST=0.0.0.0`, `VIGIA_PORT=8001`, `VIGIA_BRIDGE_URL=http://IP_FRONTEND:8000` y `VIGIA_BRIDGE_TOKEN`. Las rutas de ingesta, decisión y salud usan las variables de la plantilla del agente. |
| Puente del frontend | `api/.env` en su servidor | `VIGIA_TOKEN` debe coincidir con `VIGIA_BRIDGE_TOKEN`. Para activar chat y revisión manual, `AGENTE_URL=http://IP_AGENTE:8001`. |
| Navegador | Compilación live del frontend | `npm run build:live`, seguido de `npm run puente` en el servidor del frontend. `VITE_API_URL` vacío permite usar el mismo origen que sirve la UI. |

El equipo configura las IP de red que sean accesibles entre ambas máquinas. `localhost` hace referencia a la propia máquina de cada proceso. El token permanece en los servidores. El puerto 8000 del puente y el 8001 de Vigía son ejemplos configurables. Para conservar el expediente y la posición de entrega, configurar `VIGIA_DB_PATH` con una ruta persistente.

El servicio canónico del piloto es `consulta_estado_cuenta`. El catálogo `config/services.yaml` lo registra con ese nombre y conserva los alias de la UI anterior para traducir sus peticiones. Configurar `VIGIA_CATALOG_PATH=./config/services.yaml`, `VIGIA_SERVICE=consulta_estado_cuenta` y `VIGIA_BRIDGE_SERVICE=consulta_estado_cuenta`. En `VIGIA_GITHUB_REPOS`, la clave del servicio también debe ser `consulta_estado_cuenta`.

El catálogo del piloto autoriza únicamente ese servicio. Su diagrama `config/consulta_estado_cuenta.drawio` no declara dependencias hasta que se confirmen las reales. Las rutas de diagramas se resuelven junto al catálogo y, para configuraciones anteriores, se conserva la búsqueda en `VIGIA_FIXTURES_DIR`. Configurar `VIGIA_INCIDENTS_PATH=./config/incidents.json` y `VIGIA_RUNBOOKS_DIR=./config/runbooks` para separar el conocimiento real del piloto de los incidentes y runbooks de ejemplo sobre `pagos-core`. Estas fuentes comienzan vacías y deben llenarse con antecedentes reales. Reiniciar Vigía y abrir un caso nuevo después de cambiar las fuentes; los expedientes anteriores conservan su historial.

Para la fuente REST de métricas, configurar `VIGIA_METRICS_API_URL=http://10.233.43.117:8009/api/v1/metricas/historico.txt` y dejar `VIGIA_METRICS_SERVICE_MAP` vacío. Aunque termina en `.txt`, la respuesta contiene JSON. El agente descarga el histórico sin parámetros y selecciona `consulta_estado_cuenta` dentro de `servicios`. Aplica localmente la ventana solicitada por la herramienta y su fecha de corte; si el servidor conserva menos historia, devuelve únicamente lo disponible y refleja la cobertura real. Las respuestas anteriores con pares `[fecha, valor]` también son compatibles.

Cada objeto de `puntos` aporta `desde_utc`, `hasta_utc`, `peticiones`, `errores` y `latencia_p95_ms`. El agente usa el p95 en milisegundos, fecha cada lectura al final del intervalo y suma los contadores de los intervalos completos incluidos. Convierte las fechas con su zona horaria y excluye intervalos parciales o posteriores al corte. Los huecos, los servicios sin puntos y las latencias nulas no generan ceros ni lecturas inventadas. Conserva los contadores conocidos incluso cuando no hay p95 medido. La consulta de otras métricas no disponibles devuelve ausencia de datos. La verificación de recuperación descarta los intervalos que comenzaron antes de ejecutar la acción y exige continuidad entre ventanas saludables.

Para los logs, configurar `VIGIA_LOGS_API_URL=http://10.233.43.117:8009/api/logs`, sin parámetros. El agente agrega `servicio=consulta_estado_cuenta` y `limite=500`; el ejemplo manual con `limite=10` usa la misma API. La respuesta admite una lista JSON o un objeto con una lista `logs`. El patrón `*` selecciona registros de error dentro de la ventana consultada: si la conexión funciona pero no encuentra errores, devuelve `no_results`, no `connector_unavailable`. Reiniciar el agente tras cambiar `.env`.

El resultado de logs distingue `registros_recibidos`, `registros_revisados`, `total` de coincidencias y `muestra_registros`. Una muestra puede incluir peticiones HTTP 200 aunque haya cero errores. Los ejemplos de coincidencias y la primera ocurrencia siguen correspondiendo al filtro solicitado. Si se alcanza el límite de la API, `limitado=true` advierte que los registros recientes no prueban lo ocurrido durante toda la ventana; la cobertura temporal se limita al tramo observado. Para consultas manuales en CMD, encerrar la URL entre comillas: `curl "http://10.233.43.117:8009/api/logs?servicio=consulta_estado_cuenta&limite=10"`.

`listar_cambios` consulta tanto GitHub Deployments como los commits recientes de la rama predeterminada del repositorio autorizado en `VIGIA_GITHUB_REPOS`. Un merge, squash o commit directo en esa rama puede aparecer sin que exista un despliegue. El agente recibe SHA, primer padre, fecha del commit y título, y puede consultar su diff. Los commits se etiquetan `code_commit` y `deployment_status=unverified`; conservan su separación de las versiones activas para que no se ejecuten rollbacks basados únicamente en un merge. Las fechas corresponden al committer, no certifican cuándo se desplegó ni cuándo se integró cada commit ancestral. La consulta usa la ventana y el corte del caso, pagina hasta 300 commits e informa si alcanza ese límite. La UI sigue recibiendo una lista en `listar_cambios.resultado`: los commits llevan `tipo=codigo`, `cambiado_en`, `sha` y `previous_sha`; los despliegues llevan `tipo=despliegue` y `desplegado_en`. Todas las solicitudes usan `VIGIA_GITHUB_API_URL` y el repositorio configurado; no se agregan URLs propias del servidor de la HU.

En Vigía se mantienen las rutas de callback `/chat`, `/investigar` y `/decision`, que el puente ya usa. Sus equivalentes de configuración son `VIGIA_BRIDGE_CHAT_PATH`, `VIGIA_BRIDGE_INVESTIGATE_PATH` y `VIGIA_BRIDGE_NOTIFY_PATH`. Conservar esos valores cuando se use el frontend original. `VIGIA_BRIDGE_SERVICE` permite fijar el servicio al que se refieren las preguntas del chat. `VIGIA_BRIDGE_UTC_OFFSET=-05:00` presenta las marcas del agente en hora de Lima.

## Compatibilidad implementada en el agente

| Canal | Comportamiento |
| --- | --- |
| Pasos de herramientas | Se publican con ID estable, `hora`, resumen en español y un rol que la UI admite. Las consultas de arquitectura y código se agrupan en Diagnóstico. |
| Marca de despliegue | `listar_cambios.resultado` es una lista con ID y hora de cada despliegue. La UI original requiere una lista para crear el marcador. |
| Primer error | `buscar_logs.resultado.primera_ocurrencia` contiene la hora local del primer registro observado. |
| Acción | El nombre visible conserva `revertir_cambio`, `escalar_capacidad` u otra acción admitida. Se publica como ejecutada cuando el ejecutor confirma su resultado. |
| Cierre | Tras una verificación, el agente envía el paso con métricas y un mensaje final con `recuperado` y `estado_caso`. Si no hay recuperación confirmada, el texto lo indica y el expediente permanece abierto. La UI original interpreta cualquier mensaje posterior a aprobar como cierre visual, incluso si `recuperado=false`; el mensaje no certifica recuperación. |
| Riesgo bajo y sombra | Se publican como pasos de recomendación. Se evita generar una tarjeta que el frontend convertiría en botones de aprobación. |
| Reconexión del puente | Se consultan su salud y la posición de entrega. Si pierde todos los eventos, se reenvía el expediente con los mismos IDs. Una decisión ya confirmada se reconstruye para que el historial conserve su secuencia. |

## Chat e investigación manual

El puente envía `POST /chat` con `{mensaje}`. Vigía selecciona el caso más reciente del servicio configurado, incorpora el expediente y devuelve `{respuesta, herramientas, fuentes}`. Una pregunta que requiere nuevas consultas se encola en el trabajador existente. La respuesta HTTP espera hasta `VIGIA_BRIDGE_CHAT_TIMEOUT` segundos, por defecto 45, dentro del límite de 60 segundos del puente. Si sigue pendiente, el agente devuelve 504 y el caso conserva el trabajo en curso.

Las preguntas libres, como «cómo van los logs del servicio» o «cuánto fue la última latencia registrada», se envían al modelo con servicio, métrica, diagnóstico, evidencias y conversación previa. Los mensajes cortos pueden apoyarse en ese contexto. El modelo puede responder con datos del expediente o consultar herramientas de lectura. Una pregunta informativa conserva la propuesta y la revisión diagnóstica vigentes, incluso si la aprobación está bloqueada por una reevaluación. La consola registra la intención y el estado del turno con el prefijo `[vigia-chat]`.

El callback `POST /investigar` recibe `{servicio}` y abre una investigación con una hora de corte nueva. Si la fuente carece de muestras o falla, responde igualmente 202 y registra esa limitación en la alerta. Vigía continúa con logs, cambios, código y procedimientos. La latencia actual y el margen quedan pendientes de medición. La respuesta `{caso}` identifica el expediente que luego aparece por sus eventos.

El callback `POST /decision` confirma la recepción del aviso directo del puente. El voto definitivo se consume por long-poll, con una sola ruta para invocar al servicio de aprobaciones. Los tres callbacks exigen `X-Vigia-Token` con el secreto acordado.

## Reevaluaciones con el contrato original

El puente correlaciona los votos exclusivamente por `caso`. Para impedir que una decisión de una tarjeta anterior autorice otra revisión, el adaptador publica cada revisión nueva bajo un identificador distinto. Por ejemplo, `CASE-1042` y `CASE-1042-R2` corresponden a revisiones del mismo expediente interno. El frontend selecciona el caso del evento más reciente.

Si la revisión mantiene la acción, publica una propuesta en `CASE-1042-R2` y consulta la decisión de ese identificador. Si retira el rollback o queda inconclusa, publica el hallazgo en esa revisión y conserva el bloqueo correspondiente en Vigía. Un clic en una pestaña antigua puede quedar registrado en el puente, pero no autoriza la revisión nueva. El agente revalida estado y versión antes de ejecutar.

La pantalla original calcula la banda de margen mediante una regresión sobre las métricas que recibe el puente. Vigía entrega además `minutos_para_cruce` como resultado de herramienta. Para que ambas cifras representen el mismo fenómeno, acordar métrica, umbral, ventanas y definición del p95. El gráfico del puente calcula p95 sobre solicitudes exitosas y cuenta los errores aparte.

## Verificación y alcance

Las pruebas del agente usan el puente real del directorio frontend, levantan ambos servidores HTTP en puertos distintos y comprueban token, aprobación, rechazo, chat, revisión de hipótesis, tarjetas anteriores y reenvío del historial. El código del frontend queda en su versión original.

El ejecutor por defecto es simulado. `VIGIA_ACTION_EXECUTOR=github_revert` permite crear un revert y mergear un PR tras aprobación humana; el servidor local necesita `git pull` y recarga manual. La propuesta y los pasos distinguen el modo real del simulado. Ver [rollback-git.md](rollback-git.md). El envío de métricas crudas sigue a cargo del emisor acordado, por ejemplo el generador de usuarios. El agente evita duplicarlas automáticamente.

## Aprobación de un commit sin despliegue confirmado

`VIGIA_ALLOW_UNVERIFIED_ROLLBACK=true` habilita la política de demo en modo `assisted`. El valor por defecto es `false`. Si las métricas citadas del caso igualan o superan el umbral de impacto y el modelo identifica en un diff el mecanismo de degradación, puede proponer `rollback_change` sobre el SHA de un commit obtenido con `listar_cambios`. El backend exige evidencias de métricas con valor estructurado, del commit y del diff correspondiente al mismo SHA y repositorio autorizado. Un SHA inventado, la falta de diff o una latencia bajo el umbral bloquean esa excepción. Se mantiene la regla de no atribuir al despliegue errores que ya lo precedían cuando existe esa evidencia.

La propuesta tiene riesgo alto, declara explícitamente que el despliegue no se confirmó y publica `tipo=propuesta`, `accion=revertir_cambio`, `objetivo=<SHA>`, evidencias y versión de propuesta. También incorpora `despliegue_confirmado=false` y `commit_objetivo`. El modelo recibe instrucciones de solicitar aprobación en este caso en vez de sustituir la recomendación por una notificación automática. Mientras espera no se ejecuta nada. El puente conserva su long-poll y el agente valida la versión y la idempotencia de la decisión.

Al aprobar, un objetivo sin despliegue confirmado puede pasar al ejecutor simulado o al ejecutor explícito `github_revert`, que modifica el repositorio y requiere despliegue manual. Otros ejecutores reales no admiten esa excepción. El modo, repositorio y rama quedan vinculados a la propuesta. Luego se consultan las métricas reales posteriores y se comunica el resultado. Una simulación no cambia la latencia del servidor ni prueba recuperación. Al rechazar, no se ejecuta rollback ni se crea un ticket automáticamente: se registra la decisión y se envía un mensaje final, conservando el caso abierto para seguimiento. Los rollbacks sobre despliegues confirmados mantienen su validación habitual. Reiniciar el proceso y abrir una investigación nueva después de cambiar estas opciones; los casos anteriores conservan su propuesta y evidencias originales.
