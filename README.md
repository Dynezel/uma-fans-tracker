# Uma Fans Tracker

Aplicación Flask para el club Uma Musume. Consulta la API de Uma.moe, guarda los fans del mes de cada integrante en PostgreSQL y muestra rankings, progreso y objetivos. **Cualquier integrante del club puede cambiar su objetivo** desde la web.

## Qué cambió en esta versión

- **Objetivo editable por cualquier integrante.** El panel principal tiene un selector "Ver el progreso de…" y un formulario para cambiar el objetivo de la persona elegida. También se puede desde su perfil. El objetivo de cada miembro se guarda en la base y se ve en el ranking mensual. `MONTHLY_GOAL` queda solo como valor por defecto del jugador principal (`PLAYER_ID`).
- **Código del club opcional (`EDIT_CODE`).** Si lo definís, hace falta para cambiar un objetivo; con 8 intentos fallidos desde la misma IP en 10 minutos se bloquea esa IP un rato. Si lo dejás vacío, edita cualquiera que tenga el enlace.
- **Registro de cambios.** Cada cambio de objetivo guarda valor anterior y nuevo (se ven los últimos 5 en el perfil), para poder deshacer una edición ajena.
- **Corrección para PostgreSQL:** los fans acumulados pasaban de 2.147 millones y no cabían en `INTEGER`; en SQLite no se notaba, pero en PostgreSQL la sincronización habría fallado. Ahora son `BIGINT`.
- **Arranque seguro en producción** (`APP_ENV=production`): no inicia sin `SECRET_KEY`, PostgreSQL, `SYNC_TOKEN` y `UMAMOE_API_KEY`, y el botón de sincronización manual queda cerrado.
- **`/internal/sync` responde enseguida** (202) y sincroniza en segundo plano, porque los cron gratuitos cortan a los 30 s. `?wait=1` espera el resultado (útil para probar con curl).
- **`/healthz`** para mantener despierto el servicio sin tocar la base.
- **Capturas solo cuando hay cambios** (`SNAPSHOT_ONLY_ON_CHANGE`), para no llenar la base gratuita y para que el historial cubra semanas y no horas.
- Índices en la base, cabeceras de seguridad, textos de "local/SQLite" quitados de la página pública. El cálculo de fans (slots JST, promedio, checksum) no se tocó.

## Despliegue gratuito paso a paso

Combinación elegida (todo gratis, según las páginas oficiales de cada servicio consultadas el 8-dic-2026; los planes gratuitos cambian, revisá los límites al registrarte):

| Pieza | Servicio | Límites relevantes |
|---|---|---|
| Web | **Render** (Free web service) | Se duerme tras 15 min sin tráfico (despierta en ~1 min); 750 horas de instancia al mes; disco efímero |
| Base de datos | **Neon** (Free) | 1 GB; 100 CU-horas/mes; se suspende tras 5 min sin uso; sin vencimiento |
| Cron | **cron-job.org** | Gratis; intervalo mínimo 1 min; POST con cabeceras; corta a los 30 s |

**No uses el PostgreSQL gratuito de Render:** vence a los 30 días (con 14 de gracia) y borra los datos y objetivos.

### 1. Subir el código a GitHub
Creá un repositorio (puede ser privado) y subí el contenido de esta carpeta. El `.gitignore` ya excluye `.env` y las bases `.db`; no subas claves.

### 2. Crear la base en Neon
1. Registrate en neon.com y creá un proyecto (región cercana a la de Render).
2. Copiá la cadena de conexión (`postgresql://usuario:clave@host/base?sslmode=require`). Es tu `DATABASE_URL`.

### 3. (Opcional) Llevar los datos de tu SQLite actual
Con la app local cerrada, desde tu PC:

```
pip install -r requirements.txt
python migrate_sqlite_to_postgres.py --sqlite "D:\ruta\uma_fans.db" --postgres-url "postgresql://USUARIO:CLAVE@HOST/BASE?sslmode=require"
```
Copia miembros, objetivos, capturas y registros. Se niega a escribir si el destino ya tiene datos. Probado con PostgreSQL 16. Si omitís este paso, la base arranca vacía y se llena con la primera sincronización.

### 4. Crear el servicio en Render
1. New → Web Service → elegí tu repositorio (o usá `render.yaml` como Blueprint).
2. Runtime Python, plan **Free**.
3. Build command: `pip install -r requirements.txt`
4. Start command: `gunicorn app:app --workers 1 --threads 4 --timeout 120`
5. Health check path: `/healthz`
6. Variables de entorno:

| Variable | Valor |
|---|---|
| `APP_ENV` | `production` |
| `PYTHON_VERSION` | `3.12.8` |
| `DATABASE_URL` | la cadena de Neon |
| `UMAMOE_API_KEY` | tu clave de Uma.moe |
| `SECRET_KEY` | secreto largo (ver abajo) |
| `SYNC_TOKEN` | otro secreto distinto (ver abajo) |
| `EDIT_CODE` | el código que vas a compartir con el club (recomendado) |
| `PLAYER_ID`, `CIRCLE_ID`, `TIMEZONE`, `MONTHLY_GOAL` | los de tu `.env` |

Para generar un secreto: `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Si falta algo obligatorio, el servicio no arranca y el log de Render dice qué falta.

### 5. Crear los dos cron en cron-job.org
Los dos hacen falta; cada uno cumple una función distinta:

1. **Mantener despierto:** `GET https://TU-APP.onrender.com/healthz`, cada **10 minutos**. No toca la base, así que Neon puede dormirse.
2. **Sincronizar:** `POST https://TU-APP.onrender.com/internal/sync`, cabecera `X-Sync-Token: <tu SYNC_TOKEN>`, cada **15 minutos**.

Por qué 15 y no 5 minutos: Neon se suspende tras 5 min sin consultas. Sincronizar cada 5 minutos lo mantendría despierto todo el mes y, con un cómputo de 0.25 CU, consumiría unas 186 CU-horas (estimación nuestra) contra las 100 del plan gratuito; al agotarlas, Neon suspende la base hasta el mes siguiente. Cada 15 minutos queda en ~65 CU-horas más las visitas. Vigilá el panel de uso de Neon el primer mes y, si te acercás al límite, pasá a cada 30 minutos.

Mantener el servicio despierto las 24 h usa ~744 de las 750 horas gratuitas de Render: sirve para este único servicio, no para un segundo.

### 6. Comprobar
1. Abrí `https://TU-APP.onrender.com/healthz` → `{"ok": true}`.
2. Primera sincronización a mano (puede tardar hasta un minuto si el servicio estaba dormido):
   `curl -X POST -H "X-Sync-Token: TU_TOKEN" "https://TU-APP.onrender.com/internal/sync?wait=1"`
3. Abrí la página: deben aparecer los miembros. Cambiá un objetivo de prueba.
4. Compartí con el club el enlace **y el `EDIT_CODE`** (por privado).

## Cómo cambia el objetivo cada integrante
1. Entra a la página, elige su nombre en "Ver el progreso de…" y pulsa Ver.
2. En la tarjeta de objetivo escribe el nuevo valor (acepta `700000000` o `700.000.000`) y el código del club.
3. Guardar. Rango permitido: 0 a 2.000.000.000. Un objetivo en 0 vuelve al valor por defecto (el jugador principal) o a "sin definir" (el resto).

## Variables de entorno
Ver `.env.example`. Obligatorias en producción: `APP_ENV=production`, `DATABASE_URL`, `SECRET_KEY`, `SYNC_TOKEN`, `UMAMOE_API_KEY`.

## Desarrollo local en Windows
1. Copiá `.env.example` a `.env` y completá `UMAMOE_API_KEY`.
2. Dejá `DATABASE_URL=sqlite:///uma_fans.db` y `APP_ENV` sin definir.
3. Ejecutá `run.bat` y abrí `http://127.0.0.1:5000`. El botón "Sincronizar ahora" está disponible en local.

## Notas de seguridad y límites
- Sin `EDIT_CODE`, cualquiera con el enlace puede editar los objetivos de todos. Con código, solo quien lo conozca. No hay cuentas individuales: el código es compartido.
- El límite de intentos es por IP y vive en memoria (un solo proceso de Gunicorn). Se apoya en `X-Forwarded-For` (`TRUSTED_PROXIES=1`); si tras desplegar notás que todos comparten el mismo límite, ajustá ese valor.
- La API de Uma.moe y su frecuencia de actualización no se pudieron consultar desde donde se preparó esta versión; la sincronización se probó contra un servidor simulado con la misma estructura que usa el código. Probá la primera sincronización real con el paso 6.
- Render puede reiniciar el servicio gratuito en cualquier momento; no pierde datos porque todo está en Neon.
