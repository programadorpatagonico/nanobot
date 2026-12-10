# Nanobot gratis en Render, con estado en GitHub — guía completa del montaje

Esta guía documenta, paso a paso y con los errores reales que fuimos encontrando, cómo quedó montado Nanobot en el **plan gratuito de Render** (sin disco persistente), usando un **repo privado de GitHub como “disco”** (`~/.nanobot` sincronizado con git), más la conexión opcional a **MongoDB vía MCP**.

> [!WARNING]
> Es un workaround para no pagar hosting, no un sustituto de un servidor siempre encendido. El resumen de límites está al final (§11). Para el despliegue oficial con disco pago, ver [deployment.md](./deployment.md#render).

## 1. El problema y la idea

- El `render.yaml` oficial de HKUDS/nanobot declara un **disco persistente** y el plan **starter**: Render no ofrece discos en el plan free, así que el Blueprint oficial exige método de pago.
- Nanobot guarda todo su estado como archivos en `~/.nanobot` (`config.json`, sesiones, memoria, cron, workspace, canales). No usa Postgres ni Mongo para su estado: Neon/Postgres no serviría sin reescribir su capa de almacenamiento.
- **La solución:** declarar el servicio en `plan: free` sin disco, y tratar a un repo **privado de GitHub** como disco: al arrancar, el contenedor clona el repo de estado y lo copia a `~/.nanobot`; mientras corre, pushea los cambios cada 180 segundos y una vez más al apagarse.

```
                     ┌──────────────────────────── Render (free, sin disco) ───────────────────────────┐
                     │                                                                                  │
   WebUI ───────────▶│  entrypoint.sh ──restore──▶ ~/.nanobot ──▶ nanobot gateway (WebUI :8765)          │
                     │       ▲                          │   ▲                                            │
                     │       │ supervisor (trap TERM)   └───┘ watcher: push cada 180 s + al apagar      │
                     └───────┼──────────────────────────┼──────────────────────────────────────────────┘
                             │ clone / restore          │ commit + push (config.json saneada)
                             ▼                          ▼
                    programadorpatagonico/nanobot-state-render   (repo PRIVADO, solo accesible con PAT)
                             ▲
                             │ MCP stdio (mongodb-mcp-server, Node 22 en la imagen)
                             └──────────────▶ MongoDB Atlas (cluster remoto, red 0.0.0.0/0)
```

## 2. Cuentas y repos necesarios

| Cuenta/repo | Para qué |
|---|---|
| Cuenta de GitHub con permiso de escritura (en nuestro caso `programadorpatagonico`) | Fork del código + repo de estado |
| Fork `programadorpatagonico/nanobot` | Desde ahí deploya Render; debe contener el `render.yaml` modificado |
| Repo **privado y vacío** `programadorpatagonico/nanobot-state-render` | Guarda `~/.nanobot` (config, sesiones, memoria, cron, workspace) |
| Cuenta de Render (plan free) | Web service |
| (Opcional) MongoDB Atlas | Base de datos para consultar vía MCP |

### Trampa n.º 1: la cuenta de `gh` en tu PC

En esta PC había tres cuentas en `gh`: `suzzenelson` (activa, pero su token es de integración **sin scopes**: `X-Oauth-Scopes:` vacío → 403 al forkear/crear repos), `s3uz-dev` (token inválido) y `programadorpatagonico` (con scope `repo`). Todo se hizo con esta última:

```bash
gh auth switch --user programadorpatagonico
gh repo fork HKUDS/nanobot --clone=false   # o forkeá desde la web
gh repo create programadorpatagonico/nanobot-state-render --private   # vacío, sin README
```

### Trampa n.º 2: git pushea con la credencial equivocada

El primer `git push` falló con `Permission to ... denied to urbimportaciones`: el credential helper global era `store` con una cuenta vieja guardada. La API de GitHub decía que el token sí era `programadorpatagonico` con permiso de push. Solución:

```bash
gh auth setup-git --hostname github.com   # git pasa a pedir el token a gh
```

## 3. Cambios de código (ya están en el fork, commits `2105e7a78`, `d27bec3ac`, `fbbe4c7bc`)

| Archivo | Cambio |
|---|---|
| `render.yaml` | `plan: free`, sin bloque `disk:`; env vars `NANOBOT_STATE_REPO_URL` y `NANOBOT_STATE_TOKEN` (`sync: false`), `NANOBOT_STATE_BRANCH=main`, `NANOBOT_STATE_SYNC_INTERVAL=180` |
| `scripts/render_state_sync.py` | El sincronizador: `restore` / `push` / `watch` (ver §4) |
| `entrypoint.sh` | En Render: restaura el estado antes de crear la config template; corre gateway + watcher supervisados, con push al recibir SIGTERM. Fuera de Render, comportamiento intacto (`exec` directo) |
| `Dockerfile` | Copia el script de sync; instala **Node 22** en la imagen final; preinstala **`mongodb-mcp-server`** global (ver §8) |
| `nanobot/agent/tools/mcp.py` | Crea el `cwd` de un servidor MCP stdio si no existe (ver §8) |

## 4. Cómo funciona el sincronizador (`render_state_sync.py`)

- **restore** (al boot): clona el repo de estado en `~/state-repo`, hace pull y copia el contenido a `~/.nanobot`. Si falla, loguea y el gateway arranca igual con la config template — nunca bloquea el deploy.
- **push** (cada 180 s y al apagar): trae lo remoto (`fetch` + `rebase`; si hay conflicto, salta el ciclo en vez de force-pushear), espeja `~/.nanobot` → repo, commitea y pushea. Con un solo escritor (una única instancia) no debería haber conflictos.
- **Saneamiento de secretos:** antes de commitear, todo valor de una variable de entorno “secreta” que aparezca en `config.json` se reemplaza por `${NOMBRE}`; Nanobot re-expande los placeholders al arrancar. Cuentan como secretas las variables `*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, `*_URI`, `*CONNECTION*` **y cualquier valor que sea una URI con credenciales embebidas** (`scheme://usuario:password@host`), tenga el nombre que tenga. Los directorios `.git`, `logs/`, `run/`, `updates/` y los sidecars `-wal`/`-shm` de sqlite quedan fuera; los `.sqlite3` se copian con la API de backup de sqlite.
- **Tokens nunca impresos en logs.**

## 5. El PAT de estado (el paso que más trampas tuvo)

El contenedor necesita un *fine-grained personal access token* para clonar/pushear el repo de estado:

1. https://github.com/settings/personal-access-tokens/new
2. **Resource owner:** tu cuenta del fork (`programadorpatagonico`).
3. **Repository access:** *Only select repositories* → `nanobot-state-render` (**el repo de estado, no el fork del código** — confundirlos fue nuestro primer 403).
4. **Repository permissions → Contents: Read and write** (explícito; por defecto queda en “No access”).
5. Copialo con el botón *Copy* en la pantalla de creación (única vez que se ve completo; empieza con `github_pat_`).

**Probalo en tu PC antes de pegarlo en Render** (no lo pegues en ningún chat):

```bash
git clone https://x-access-token:PEGAR_TOKEN@github.com/programadorpatagonico/nanobot-state-render.git /tmp/nb-state-test
cd /tmp/nb-state-test && echo ok > README.md && git add . \
  && git -c user.email=a@b -c user.name=t commit -m test && git push origin HEAD:main
```

> [!IMPORTANT]
> Errores típicos de este token, todos vistos en nuestros logs:
>
> | Mensaje | Causa | Fix |
> |---|---|---|
> | `Write access to repository not granted` (403) | Token válido pero **sin permiso sobre ese repo** (creado para el fork, repo no seleccionado, o Contents sin acceso) | Regenerar con el repo de estado seleccionado y Contents *Read and write* |
> | `Invalid username or token` | Token **no reconocido**: copiado enmascarado/truncado, con comillas/espacios, o viejo | Copiar con el botón *Copy* al crearlo, pegarlo sin comillas, y probar localmente primero |
> | Funciona local pero no en Render | Pegado con espacios/comillas en el dashboard | Re-pegar el valor exacto del token que probaste en local |

## 6. Variables de entorno en Render

En el Blueprint del fork aparecen las declaradas en `render.yaml`; estas van con `sync: false` y se completan en el dashboard (*Environment*):

| Variable | Valor |
|---|---|
| `ANTHROPIC_API_KEY` | Tu key de Anthropic (`render-config.json` apunta a Anthropic por defecto). **Si falta, el gateway sale con código 1 y Render lo reinicia en loop**: `Environment variable 'ANTHROPIC_API_KEY' is not set` |
| `NANOBOT_WEB_TOKEN` | Secreto de la WebUI, p. ej. `openssl rand -hex 32`. Es también el **código de acceso** a la WebUI (§7) |
| `NANOBOT_STATE_REPO_URL` | `https://github.com/programadorpatagonico/nanobot-state-render.git` (sin token en la URL) |
| `NANOBOT_STATE_TOKEN` | El PAT del §5 |
| `MDB_MCP_CONNECTION_STRING` | (Solo Mongo, §8) La URI completa, igual que en la WebUI |

## 7. Deploy y primer acceso

1. Desde tu fork: https://render.com/deploy?repo=https://github.com/programadorpatagonico/nanobot → crear el Blueprint (servicio `free`, sin disco). `autoDeploy: false` a propósito: los updates se hacen con *Manual Deploy → Deploy latest commit*.
2. Completar las variables del §6. Al guardar un cambio de env var, Render redeploya solo.
3. Logs esperados al arrancar: `[state-sync] cloning state repo…` → `restored state…` / `watching every 180s` → `state pushed`. En `nanobot-state-render` aparece el primer commit (`config.json`, `sessions/`, `workspace/`…) — esa es la señal de que el “disco” quedó montado.
4. **Acceso a la WebUI sin shell:** la página pide un código de acceso a quien no puede correr `nanobot webui --no-open` en una terminal (en el plan free no hay shell web). El código es directamente el valor de **`NANOBOT_WEB_TOKEN`** de Render, porque la config trae `"tokenIssueSecret": "${NANOBOT_WEB_TOKEN}"`. Si lo olvidás, el dashboard lo muestra al editar la variable; si querés rotarlo, cambiás la variable en Render y redeployás (el `config.json` restaurado guarda el placeholder, no el secreto).

## 8. MongoDB vía MCP (lo último que montamos)

1. **Atlas:** cluster levantado y *Network Access* permitiendo `0.0.0.0/0` (la IP de salida de Render es dinámica).
2. **Cadena de conexión:** `mongodb+srv://<usuario>:<password>@cluster0.xbkovdh.mongodb.net/` — va en **dos lugares**: el campo del preset en la WebUI **y** la variable `MDB_MCP_CONNECTION_STRING` en Render (§6). Lo segundo es importante: el sanitizer (§4) detecta URIs con credenciales y reemplaza el literal en `config.json` por `${MDB_MCP_CONNECTION_STRING}`; como ese nombre no estaba en la lista original de patrones (`*_KEY`…), la primera versión la dejaba en texto plano dentro del repo privado. Ojo: el scrub limpia el archivo actual, pero **el historial de commits conserva las versiones viejas** — si eso te preocupa, rotá la contraseña del usuario de Atlas.
3. **Por qué fallaba con `FileNotFoundError: 'npx'`:** la imagen final no tenía Node (Node solo existía en la etapa de build de la WebUI), y el preset oficial de MongoDB lanza el servidor con `npx -y mongodb-mcp-server@latest`. Fix en el `Dockerfile`: Node 22.14 (tarball oficial según arquitectura) + `npm install -g mongodb-mcp-server@latest` con symlink en `/usr/local/bin`. Verificamos experimentalmente que `npx -y` **ignora** lo instalado global y descarga en cada boot, así que el arreglo robusto es invocar el binario directo.
4. **Por qué fallaba incluso con Node:** el preset guarda `cwd=/home/nanobot/.nanobot/mcp/mongodb`, un directorio vacío que **git no versiona**: tras restaurar el estado, el directorio no existe y el spawn muere. Fix en `nanobot/agent/tools/mcp.py`: `_ensure_stdio_cwd()` crea el `cwd` si falta, antes de spawnear.
5. **Config final recomendada** (WebUI → Apps → MongoDB): `command = mongodb-mcp-server`, `args = ["--readOnly"]` (sin `-y` ni nombre de paquete), `env.MDB_MCP_CONNECTION_STRING` cargada, `toolTimeout` a gusto. Señal de éxito en logs: `MCP hot reload: ... connected=['mongodb']`.

## 9. Verificación rápida (checklist)

- [ ] Logs de Render sin errores `[state-sync]`, servicio **Live** estable (sin loops de reinicio).
- [ ] `nanobot-state-render` con commits nuevos cada ~180 s mientras hay actividad (y al apagar/dormir).
- [ ] `config.json` en el repo de estado con placeholders `${ANTHROPIC_API_KEY}`, `${NANOBOT_WEB_TOKEN}`, `${MDB_MCP_CONNECTION_STRING}` — **nunca** secretos literales.
- [ ] WebUI accesible con `NANOBOT_WEB_TOKEN`; sesiones/memoria sobreviven a un *Manual Deploy*.
- [ ] MongoDB: `connected=['mongodb']` en logs y el agente puede listar colecciones.

## 10. Operación diaria

- **Actualizar el bot:** `git push fork main` con el commit nuevo → *Manual Deploy → Deploy latest commit* en Render. El estado se restaura desde el repo de estado; no se toca.
- **Rotar secretos:** cambiar el valor en Render (env vars) y redeployar. Para la URI de Mongo, actualizar también el campo en la WebUI si la cambiaste en Atlas.
- **Reset de fábrica:** vaciar el repo de estado (p. ej. push de un commit huérfano vacío a `main` desde tu PC, con la instancia detenida) y redeployar: el próximo boot recrea la config template.
- **Cuidado con editar el repo de estado a mano:** la instancia que corre pushea su `~/.nanobot` cada 180 s y pisa cualquier edición externa; solo editar con el servicio detenido, y redeployar enseguida.
- **Un solo escritor:** no correr dos instancias (local + Render) contra el mismo repo de estado a la vez.

## 11. Límites del plan gratuito (asumilos antes de apoyarte en esto)

- **Duerme tras ~15 min sin tráfico.** Mientras duerme: no corren cron jobs ni responden canales por polling/WebSocket (Telegram, Discord, WhatsApp) hasta que un request HTTP lo despierte. Si necesitás reactividad, un ping externo cada ~10 min a la URL pública lo mantiene despierto.
- **Ventana de pérdida ≤ 180 s:** lo hecho después del último push se pierde si el contenedor muere de golpe (kill duro). Bajá `NANOBOT_STATE_SYNC_INTERVAL` para achicarla, pagando más commits.
- **Git como base de datos:** media y binarios crecen en el historial; el repo de estado es privado y debe tratarse como portador de credenciales (auth de canales incluida).
- **Primer arranque tras despertar/redeploy:** descarga de dependencias MCP si no están en la imagen, y el tiempo de clonado del estado — unos segundos extra.
- El config template de Render (`render-config.json`) apunta a Anthropic; para otro proveedor, editá ese archivo en tu fork o configurá el proveedor desde la WebUI (recordando la advertencia del scrub de §4: solo se saneаn valores que existan como variables de entorno en Render).

## 12. Mapa de archivos tocados

- `render.yaml` — plan `free` sin disco + env vars de estado.
- `scripts/render_state_sync.py` — restore/push/watch, saneamiento, backup de sqlite.
- `entrypoint.sh` — restore al boot + supervisor con push al apagar (solo Render).
- `Dockerfile` — Node 22 runtime, `mongodb-mcp-server` global, copia del script de sync.
- `nanobot/agent/tools/mcp.py` — `_ensure_stdio_cwd()` para servidores stdio.
- `tests/test_render_state_sync.py`, `tests/agent/test_mcp_connection.py` — tests de saneamiento/roundtrip y del `cwd`.
- `docs/deployment.md` — sección corta del tema; esta guía es la versión completa.
