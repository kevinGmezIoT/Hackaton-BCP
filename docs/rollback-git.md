# Revert de código aprobado desde la UI

El agente puede revertir un commit del repositorio del banco y hacer merge de un PR después de que la persona pulse Aprobar. El servidor local sigue necesitando `git pull` y recarga manual. Un merge en GitHub no confirma que el servidor haya cambiado de versión.

## Flujo

1. Vigía consulta métricas y cambios recientes, y revisa el diff del SHA candidato.
2. Cuando la evidencia permite proponer la reversión, publica una propuesta de riesgo alto con el SHA, repositorio, rama y explicación de la incertidumbre. No hay escrituras en GitHub durante el diagnóstico.
3. Al recibir Aprobar, el backend valida caso, propuesta, versión, modo de ejecución y destino. Una propuesta antigua creada en modo simulado no se puede ejecutar como una escritura real.
4. El ejecutor clona el repositorio en un directorio temporal aislado y comprueba que el SHA aprobado pertenece a la historia de la rama configurada. Ejecuta `git revert --no-commit`; para un commit de merge usa `-m 1`, coherente con el diff respecto al primer padre. Crea un commit nuevo y conserva los cambios posteriores compatibles. No hace reset ni force push.
5. Publica una rama `vigia/revert-<operacion>`, crea un PR y solicita su merge comprobando que su HEAD corresponde exactamente al revert preparado. Respeta las protecciones de GitHub. Los conflictos detienen la operación; un PR bloqueado queda pendiente para revisión y puede completarse manualmente.
6. La UI recibe un paso de Acción con `simulada=false`, referencia al PR y SHA resultante. El texto indica que falta actualizar el servidor local.
7. Una persona ejecuta `git pull --ff-only` en el repositorio del servidor y recarga la aplicación según su forma de arranque.
8. Vigía vuelve a consultar métricas cada 15 segundos, sin invocar al LLM. Solo confirma recuperación cuando encuentra lecturas saludables posteriores a la operación con los criterios de tráfico y cobertura del catálogo. Si vence la espera, publica un mensaje con recuperación sin confirmar y conserva el expediente abierto.

Rechazar registra la decisión y envía un mensaje, sin escribir en GitHub ni crear tickets.

## Configuración

Todas las opciones del ejecutor se leen de `.env`:

```dotenv
VIGIA_ACTION_EXECUTOR=github_revert
VIGIA_ALLOW_UNVERIFIED_ROLLBACK=true
VIGIA_GITHUB_API_URL=https://api.github.com
VIGIA_GITHUB_REPOS=consulta_estado_cuenta=OWNER/REPO
VIGIA_GITHUB_WRITE_TOKEN=
VIGIA_REVERT_BRANCHES=consulta_estado_cuenta=@default
VIGIA_GIT_BASE_URL=https://github.com
VIGIA_REVERT_WORK_DIR=./data/revert-workspaces
VIGIA_REVERT_JOURNAL_PATH=./data/git-reverts.db
VIGIA_REVERT_AUTHOR_NAME=Vigia
VIGIA_REVERT_AUTHOR_EMAIL=vigia@users.noreply.github.com
VIGIA_REVERT_MERGE_METHOD=merge
VIGIA_RECOVERY_POLL_SECONDS=15
VIGIA_RECOVERY_TIMEOUT_SECONDS=600
```

Si `VIGIA_GITHUB_WRITE_TOKEN` está vacío, se utiliza `VIGIA_GITHUB_TOKEN`. El token debe tener acceso al repositorio y permisos de escritura de contenido y pull requests; también debe cumplir las reglas de la rama. No se conceden permisos adicionales ni se desactivan protecciones automáticamente. Git debe estar instalado y disponible en PATH. `@default` consulta la rama predeterminada de GitHub y guarda la rama resuelta en la propuesta; también se puede indicar una rama explícita. Para repositorios que solo permiten squash, configurar `VIGIA_REVERT_MERGE_METHOD=squash`.

Reiniciar el agente y abrir una investigación nueva después de cambiar de ejecutor. Las propuestas conservan su modo, repositorio y rama, y cualquier cambio de destino exige volver a solicitar aprobación. Para volver a la demostración sin escrituras externas, configurar `VIGIA_ACTION_EXECUTOR=simulated`.

El journal persiste la identidad de operación, rama, SHA y PR, sin credenciales. Repetir la misma decisión no genera otro revert. Si se pierde la respuesta de merge, la reconciliación consulta GitHub antes de confirmar el resultado y no vuelve a crear ni integrar cambios. Si el proceso se interrumpe antes de completar el PR, puede requerirse revisión manual de la rama que haya quedado creada; nunca se intenta resolver conflictos automáticamente.

Un caso nuevo tampoco convierte un commit ya revertido en una nueva HU. `listar_cambios` incorpora `prior_revert_reference` y `prior_revert_base`, y su evidencia informa al modelo del revert previo, respetando el corte temporal del caso. Antes de registrar otra propuesta, el backend consulta la rama: si sigue exactamente en el merge de ese revert, bloquea el mismo objetivo y devuelve la referencia al PR existente. Si hay commits posteriores, Git comprueba el estado real en el clon y, cuando la reversión no produce cambios, lo informa antes de intentar crear un commit vacío. No se genera un segundo PR ni se declara una nueva reversión ejecutada. Para repetir la demo con una nueva degradación, registrar un cambio nuevo y revisar su SHA; si la latencia sigue alta sin cambios nuevos en GitHub, comprobar primero el `git pull` y la recarga del servidor local.

Mientras falta el despliegue manual, los pasos de verificación no cierran la UI. Se emite el mensaje final al confirmar recuperación o vencer la espera. La UI actual interpreta cualquier mensaje posterior a aprobar como cierre visual, incluso cuando `recuperado=false`; el expediente y el texto del agente conservan el resultado real.

La integración no expone el token en argumentos de Git, URLs ni archivos. Las credenciales se pasan mediante configuración de Git en variables de entorno del subproceso y cabeceras HTTP. Las pruebas usan repositorios Git locales y una API de GitHub simulada; no escriben en el repositorio remoto del banco.

Referencias: [Git revert y mainline](https://git-scm.com/docs/git-revert), [GitHub Pull Requests API](https://docs.github.com/en/rest/pulls/pulls).
