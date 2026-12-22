# API de Preboletas

API (FastAPI, Python 3.12+) de Preboletas de SICAR, en el puerto **7230**. Es la **única** pieza que habla con la base `sicar` y con Dataverse:

- **Escribe** en el esquema `preboletas`.
- **Lee** el esquema `core`.
- **Consulta** proveedores y frutas directo en Dataverse.

El panel (7301) y la app móvil solo hablan con esta API.

## Instalación

```cmd
cd backend-api-preboletas
python -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
```

## Configuración

Copia `.env.example` en dos archivos. Ninguno va a Git.

- **`.env`:** configuración sin secretos.
- **`.env.local`:** secretos (`BD_URL`, `CORE_API_KEY`, `DATAVERSE_CLIENT_ID`, `DATAVERSE_CLIENT_SECRET`).

El detalle de cada variable está en `CLAUDE.md` §8.

Revisa (solo lectura) que la base tenga lo necesario:

```cmd
.venv\Scripts\python -m scripts.revisar_catalogos
```

El script revisa:
- los tipos de movimiento y de pago;
- la app `preboletas` en `core.apps`;
- la fecha de implementación, la tolerancia y las cajas por unidad.

## Arrancar

```cmd
.venv\Scripts\uvicorn app.main:crear_app --factory --reload --port 7230
```

- **Swagger:** <http://localhost:7230/docs> (se apaga en producción).
- **Contrato:** `openapi.json`. Se regenera con `.venv\Scripts\python -m scripts.exportar_openapi`.
- **Salud:** `GET /salud` muestra la base y el estado de las escuchas.
- **Un solo worker:** corre con uno. Los tickets del WebSocket viven en memoria.
- **WebSocket `/ws`:** se abre con un ticket de `POST /ws/ticket` (un uso, 60 s) en el primer mensaje. Cada
  conexión vive como máximo **15 min** y se cierra con el código **4001**: el cliente pide un ticket nuevo y se
  reconecta, y así se vuelven a validar su token, roles, unidad y permisos. 4401 = falta el ticket o no sirve.

### Producción

Detrás de Apache con HTTPS (`https://<ip-publica>:<puerto-api>` → `127.0.0.1:7230`, incluido el WebSocket `/ws`; la dirección real está en la documentación de despliegue).
Desde `backend-api-preboletas\` (la API lee `.env` y `.env.local` **de la carpeta actual**: si corre como
servicio de Windows, su carpeta de trabajo debe ser esta):

```cmd
.venv\Scripts\uvicorn app.main:crear_app --factory --host 127.0.0.1 --port 7230 --workers 1 --proxy-headers --forwarded-allow-ips 127.0.0.1 --no-access-log
```

- `--factory`: el punto de entrada es la fábrica `app.main:crear_app` (sin `--reload` en producción).
- `--host 127.0.0.1`: solo Apache (y el panel, en el mismo servidor) la alcanzan; no se expone directo.
- `--workers 1`: obligatorio (tickets del WebSocket en memoria y un solo juego de hilos de fondo).
- `--proxy-headers --forwarded-allow-ips 127.0.0.1`: uvicorn llena `request.client.host` con la IP de
  `X-Forwarded-For` solo si la petición viene de Apache o del panel (127.0.0.1). **No** cambia el encabezado.
- **Límite de la página pública del QR (`ip_cliente`):** se cuenta por la **última** entrada de `X-Forwarded-For`,
  que es la que agrega Apache (o la única que reenvía el panel); las anteriores las puede escribir el cliente y se
  ignoran. Sin el encabezado, `request.client.host`. Supone **un solo** proxy delante (Apache): con un balanceador
  antes, la última entrada sería la del balanceador y todos compartirían el cupo.
- `--no-access-log`: el log de accesos no se necesita y no debe guardar rutas con tokens (ej. `/publico/qr/<token>`).
- En el `.env`: `ENTORNO=produccion` (apaga `/docs`, `/redoc` y `/openapi.json`). Valores de producción en `.env.example`.
- Apache debe permitir el WebSocket hacia `/ws` (`mod_proxy_wstunnel`, o `upgrade=websocket` en `ProxyPass`).

Al arrancar se levantan cuatro hilos:

| Hilo | Qué hace |
|---|---|
| `escucha-core_boletas` | `LISTEN core_boletas` → el motor liga cada boleta de D365 |
| `barrido-boletas` | Cada 5 min repasa las boletas de las últimas 48 h. Usa el candado `72300001`, así que corre una sola copia |
| `escucha-preboletas_eventos` | `LISTEN preboletas_eventos` → reparte los eventos por WebSocket según el rol |
| `envio-notificaciones` | Cada 30 s envía los avisos por push (Expo). El correo queda `fallida` / `correo_no_configurado` mientras no haya buzón |

## Pruebas, tipos y estilo

Las pruebas usan un **PostgreSQL real** temporal; nunca tocan `sicar`. Cada corrida:
1. crea `preboletas_pruebas_<azar>` a partir de `database/esquema_sicar.sql`;
2. copia los catálogos de `sicar` (solo lectura);
3. opera con el rol `preboletas_api`;
4. borra la base al terminar.

`PRUEBAS_BD_ADMIN_URL` (usuario `postgres` o uno que pueda crear bases) va en `.env.local` o en la terminal:

```cmd
.venv\Scripts\pytest
.venv\Scripts\mypy app tests scripts
.venv\Scripts\ruff check app tests scripts
```

Sin `PRUEBAS_BD_ADMIN_URL`, solo corren las pruebas que no usan la base.

## Probar el flujo completo a mano

1. En el panel, o con Swagger y un token del registro "Preboletas", prepara una unidad:
   - Admin: fecha de implementación (`PUT /unidades/{id}/implementacion`).
   - Admin: tolerancia del limón (`PUT /unidades/{id}/tolerancias/01`).
   - Admin: una caja permitida para el limón (`POST /tipos-caja` y `PUT /tipos-caja/{id}/frutas/01`). Una caja nueva
     nace permitida en todas las unidades (`DELETE /tipos-caja/{id}/unidades/{unidad}` para quitar una).
2. Como Comprador, crea la preboleta (`POST /preboletas`).
3. Como Basculista, indica el peso (`POST /preboletas/{id}/recepciones`). La báscula queda OCUPADA.
4. Manda la boleta como lo haría Power Automate: `POST /boletas` de **CoreAPI** con la llave `LLAVE_POWERAUTOMATE`.
   - Primero con bruto > 0: el motor liga la boleta y libera la báscula.
   - Después con tara: la preboleta se cierra.

## Estructura

```
app/
  main.py            Fábrica, hilos de fondo y /salud
  config.py          Variables de entorno (.env y .env.local)
  bd.py              Pool de psycopg (síncrono) y conexiones dedicadas para LISTEN
  errores.py         Errores { codigo, mensaje, id_solicitud }
  dependencias.py    Servicios, IdentidadActual, UsuarioActual
  usuario.py         Roles y permisos (Admin, Comprador, Basculista)
  seguridad/         Token de Entra (local), tickets de WebSocket, límite de la página pública
  integraciones/     Dataverse (SDK), CoreAPI (/internas/acceso/verificar), Expo push
  servicios/         Reglas de negocio: preboletas, cantidad (incidencias y cierres), recepciones,
                     propuestas, conciliación, configuración, colaboradores, consultas
  motor/             Motor de boletas, escuchas de NOTIFY y barrido
  trabajos/          Envío de avisos por correo y push
  tiempo_real/       Hub de WebSocket (reparto por rol)
  rutas/             Endpoints por tema
scripts/             exportar_openapi, revisar_catalogos
tests/               pytest contra PostgreSQL temporal
```

## Reglas que conviene saber

- **Login sin depender de CoreAPI:** `GET /yo` reconoce al colaborador **leyendo** `core.colaboradores`.
  - Primero por su cuenta de Microsoft (`entra_oid`).
  - Si aún no se vincula, por su correo, entre los colaboradores sin cuenta ligada.
  - Si el correo pertenece a un colaborador ligado a otra cuenta de Microsoft, no entra.
  - **Riesgo aceptado (V1):** el correo sale del token (`email`, `upn`, `preferred_username`), que en invitados,
    cuentas B2B, @gmail o @outlook no es un dominio verificado. No se rechazan esas cuentas. Para auditarlo, la
    primera vez que una cuenta entra por correo queda un `WARNING` en el log de esta API
    (`Cuenta reconocida por correo (primera vinculación): colaborador_id=… correo=… entra_oid=…`), una vez por
    cuenta mientras el proceso siga vivo. CoreAPI registra lo mismo al guardar el vínculo.

  Después le pide a CoreAPI **en segundo plano** que guarde el vínculo, el nombre y la copia de roles. Si CoreAPI está caída, la gente igual entra. Solo se atrasa la copia de roles, que se usa para los avisos a Admin y basculistas, y se pone al día en el siguiente login. Dar de alta colaboradores sí requiere CoreAPI (panel de SICAR Core).

  - **Se reenvía el token del usuario:** a `POST /internas/acceso/verificar` va la llave (`X-Api-Key: CORE_API_KEY`)
    **y** el mismo access token que llegó a `/yo` (`Authorization: Bearer`). CoreAPI lo vuelve a validar con
    audiencia = registro "Preboletas" y toma de él `oid`, correo, nombre y roles, no del cuerpo: así la llave sola
    no sirve para tocar la identidad de nadie (H1, `CoreAPI/docs/propuesta-verificar-con-token.md`).
    En CoreAPI, `CLIENTES_ENTRA__PREBOLETAS` debe ser igual al `ENTRA_CLIENT_ID` de esta API.
  - El token **nunca** se guarda ni se escribe en el log; solo vive en la tarea de sincronización en curso.
    Trátalo como un secreto: **`CORE_URL` debe ser red interna** (`http://127.0.0.1:7220` en el mismo servidor)
    **o `https://`**, nunca `http://` a otra máquina. La configuración lo exige: con `http://` hacia un host
    que no sea `127.0.0.1`, `::1` o `localhost`, la API no arranca.
  - Si CoreAPI responde `401 token_expirado` (la sincronización se atrasó) o un 5xx, queda un aviso y se
    reintenta en el siguiente login. `401 llave_invalida`, `token_audiencia`, `token_invalido` y `403` son de
    configuración: quedan como error en el log (`core_configuracion`).

- **«Actualizar boleta»** (`POST /recepciones/{id}/actualizar-boleta` → CoreAPI `POST /internas/boletas/{folio}/actualizar`):
  quien la usa ve un mensaje claro y el detalle técnico (HTTP, código y mensaje de CoreAPI, y su `X-Request-ID`)
  queda **solo en el log**.

  | CoreAPI responde | Esta API responde | Mensaje |
  |---|---|---|
  | No contesta (conexión o tiempo) | 503 `core_no_disponible` | «No se pudo actualizar la boleta: CoreAPI no responde. Inténtalo en un momento.» |
  | 404 `boleta_no_encontrada` | 404, el mismo código | «La boleta {folio} no existe en D365.» |
  | 404 sin código (la ruta no existe: revisa `CORE_URL`), 401 o 403 (revisa `CORE_API_KEY`) | 502 `core_configuracion` | «No se pudo actualizar la boleta por un problema de configuración. Avisa a Sistemas.» |
  | 409 (`boleta_inconsistente`, `recid_duplicado`) o 400 (`sitio_desconocido`, `proveedor_incompleto`…) | 409, el código de CoreAPI | «D365 trae la boleta {folio} con datos que no se pueden guardar. Avisa a Sistemas.» |
  | 502 o 503 `dataverse_*` | Su mismo estado y código | El mensaje de CoreAPI, que ya está redactado para el usuario |
  | 500, otro 5xx (incluido el HTML de un proxy) o cualquier otro estado | 502 `core_error` | «No se pudo actualizar la boleta {folio}. Avisa a Sistemas.» |

- **Visibilidad:**
  - Admin ve todo.
  - Comprador ve sus preboletas; las incidencias de cantidad y las conciliaciones, de todas las unidades.
  - Basculista ve su unidad.
  - **Propuestas de precio:** solo las ven el Admin, quien tiene `autorizar_precios` en la unidad de la propuesta,
    quien la propuso y el comprador dueño de la preboleta. Nadie más: ni el basculista ni otro comprador, aunque vean
    la preboleta. Aplica en `GET /propuestas`, en el detalle de la preboleta (`propuestas`, `propuesta_pendiente` y
    `propuestas_pendientes`, también en la lista), en la bitácora (movimientos `propuesta_*`) y en los eventos
    `propuesta.*` del WebSocket. Autorizar o rechazar una que no ves responde 404; una que ves sin el permiso, 403.
  - Lo demás responde **404**.
- **Riesgo aceptado (V7): `NOTIFY preboletas_eventos` sin control de origen.** El hub reenvía al WebSocket el JSON
  de ese canal tal como llega, y en PostgreSQL cualquier rol conectado a `sicar` puede hacer `NOTIFY` (por ejemplo
  `core_api` o Power Automate). Un rol ajeno podría inyectar eventos con un `destinatario_id`, `comprador_id` o
  `propuesto_por_id` arbitrario. El impacto es bajo: los eventos solo llevan ids, los clientes solo vuelven a pedir
  los datos por REST (que aplica sus propios permisos) y el socket no ejecuta acciones. Mitigación: que solo
  `preboletas_api` y los roles de confianza puedan conectarse a `sicar`.
- **Contenido de los push:** se ven en la pantalla de bloqueo y pasan por Expo y FCM, así que llevan **solo** el tipo
  de aviso (título) y el folio (cuerpo), ej. "Nueva propuesta de precio" / `PB-0123`. Nunca precios, proveedor,
  cajas, kilos ni observaciones. El `data` lleva solo los ids para abrir la pantalla (`preboleta_id`,
  `incidencia_id`, `propuesta_id`). La campana (`GET /notificaciones`) y el correo conservan el texto completo.
- **Prioridad de los push:** todos salen con `priority: "high"` y `channelId: "avisos"` (`CANAL_ANDROID`), el canal
  de importancia alta que crea la app. `tests/test_push_prioridad.py` cuida, de punta a punta, que los de
  incidencias de cantidad (nueva, autorizada y rechazada) nunca la pierdan.
- **Estado y marca de incidencia** (migraciones 0008 y 0009 de DB Core): `estado` es `pendiente`, `en_bascula`,
  `en_proceso`, `terminado` o `cancelada`. `con_incidencia` dice si una **terminada** tiene sobre-entrega, faltante o
  cierre a mano sin cancelar (las de conciliación no cuentan). La calcula `v_preboletas`; no se guarda.
- **Cancelar preboleta** (`POST /preboletas/{id}/cancelar`, cuerpo `{motivo}`): su comprador o un Admin, y **solo sin
  cargas vigentes** (las canceladas no cuentan). Nunca cancela una carga por su cuenta. No se deshace.
  - Si no se puede, 409: `preboleta_en_bascula` (cancela primero la entrada), `preboleta_con_boletas` (ciérrala a mano),
    `conciliacion_pendiente`, `carga_sin_boleta` (la revisa y cancela un Admin), `preboleta_cerrada`,
    `preboleta_cancelada` o `propuesta_en_uso` (alguien está resolviendo su propuesta: reintentar).
  - El detalle avisa desde antes: si una carga lo impide (los cuatro primeros códigos), `acciones.cancelar` es falso e
    `impedimento_cancelar` trae el mismo código y mensaje del 409. Los dos salen de `preboletas.impedimento_cancelar`.
    Solo va para quien podría cancelarla (su comprador o un Admin) y con la preboleta abierta; si no, `null`.
    En `carga_sin_boleta` el mensaje depende de quién lee: al comprador, que lo pida a un Admin; al Admin, que la cancele.
  - Cancela sus propuestas e incidencias de cantidad pendientes, deja el movimiento `preboleta_cancelada` y avisa al
    comprador y a los Admin, sin quien canceló.
  - Una cancelada **no se reabre ni se modifica**: toda acción responde 409 `preboleta_cancelada`
    (`comun.exigir_no_cancelada`). Tampoco entra por QR, ni es candidata en Conciliación, ni cuenta para la sugerencia
    del proveedor. La página pública del QR trae `cancelada: true`.
- **Cancelar una carga** (`POST /recepciones/{id}/cancelar`): en báscula, el basculista de la unidad o un Admin. Fuera de
  báscula, **solo un Admin** y solo una carga suelta: sin boleta, sin conciliación pendiente y con la preboleta abierta.
  Cada carga del detalle trae `puede_cancelar`. Si las demás cargas ya están completas, la preboleta se cierra sola.
- **Cerrar a mano** (`POST /preboletas/{id}/cierre-manual`): solo con alguna boleta ligada (si no, 409
  `cierre_sin_boletas`: se cancela). Si queda debajo del mínimo, quien cierra acepta el faltante:
  - Se crea **ya autorizado**, resuelto por quien cerró en ese momento, con el comentario
    `Autorizado al cerrar a mano: <observación>`. Si ya había un faltante **pendiente** (nació al entrar a báscula),
    se autoriza igual. Uno ya autorizado o rechazado no se toca.
  - Bitácora a nombre de quien cerró: `incidencia_faltante` (si se crea) e `incidencia_autorizada`.
  - **No** se avisa "Faltante en PB-XXXX…" (no queda nada por decidir). Sí siguen "X cerró a mano…" y
    "PB-XXXX se cerró con incidencias", como antes.
  - Ya no se puede autorizar ni rechazar (409 `incidencia_resuelta`).
  - El **cierre automático** no cambia: si se cierra sola debajo del mínimo, su faltante nace **pendiente** y avisa.
  - **Al reabrirse** (llega una carga, se concilia una boleta o D365 cancela una) el faltante autorizado se cancela
    como cualquier faltante vigente (comentario `… | Cancelada: Preboleta reabierta`). Si después el motor la cierra
    solo debajo del mínimo, nace un faltante **pendiente** nuevo: la autorización era de un cierre que ya no aplica.
    Con múltiples cargas queda abierta hasta que alguien la vuelva a cerrar a mano (y su faltante vuelve a nacer autorizado).
- **Cajas permitidas** (migración 0007 de DB Core, tabla `preboletas.tipos_caja_unidades`): una caja se ofrece y se
  acepta solo si está activa, permitida para la fruta y permitida en la unidad; si no, 400 `caja_no_permitida`.
  - `GET /tipos-caja?producto_codigo=&unidad_negocio_id=` filtra por las dos; cada caja trae `frutas` y `unidades`.
  - Admin: `PUT` / `DELETE /tipos-caja/{id}/unidades/{unidad_id}`. Quitar una unidad siempre se puede: ninguna
    preboleta apunta a esa tabla y las ya creadas conservan su caja. Cada cambio deja un movimiento `tipo_caja` con la
    unidad afectada. Una caja nueva nace permitida en todas las unidades (como dejó la 0007 a las que ya existían).
  - Se revisa al crear y, al editar, solo si cambia la caja (contra la unidad de la preboleta).
- **Sugerencia al elegir el proveedor** (`GET /proveedores/{cuenta}/sugerencia`): unidad, fruta, caja y tipo de
  negociación (kilos o cajas) de su última preboleta no cancelada. La caja, solo si sigue activa, permitida para la fruta y
  permitida en la unidad sugerida (sin unidad sugerida, no se sugiere caja). La cantidad nunca se llena.
- **Fecha de llegada** (al crear y al editar): el Comprador usa hoy o una fecha futura (hora de México); una fecha
  anterior responde 400 `fecha_pasada`. El Admin puede usar cualquier fecha, también pasadas (por ejemplo, para crear
  tarde una preboleta y conciliar una boleta que quedó sin preboleta). Vacía al crear = hoy.
- **Editar preboleta** (`PATCH /preboletas/{id}`, cuerpo
  `{tipo_negociacion?, cantidad?, tipo_caja_id?, fecha_llegada?, producto_codigo?}`, todo opcional; lo que no se manda
  no cambia):
  - **Quién:** el comprador dueño o un Admin. Otro comprador no la ve (404); el basculista, aunque la vea, nunca edita (403).
  - **Cuándo:** solo con la preboleta `pendiente`: sin cargas activas (las canceladas no cuentan, igual que en
    `v_preboletas`) y sin camión en báscula. Si no, 409 `preboleta_con_cargas`, `preboleta_en_bascula`,
    `preboleta_cerrada` o `preboleta_cancelada`. Toma la báscula de la unidad antes que la preboleta (orden de candados), así no entra un
    camión mientras se revisa.
  - **Qué:** cantidad y tipo de negociación (si cambia el tipo, hay que mandar la cantidad; conversión kilos ↔ cajas
    igual que al crear), caja (activa y permitida para la fruta y la unidad de la preboleta, `caja_no_permitida`, solo si cambia; en kilos las cajas se recalculan
    con los kg de la nueva caja) y fecha de llegada (regla de arriba). Mínimo y máximo los recalcula la base con la
    tolerancia **de la propia preboleta**, no con la global actual.
  - **Precio:** no se copia. `v_preboletas` toma precio y tipo de pago del día de la fecha de llegada para lo que la
    preboleta no tenga propio: si sigue el precio del día, con la nueva fecha toma el de ese día (o queda sin precio y
    lo toma cuando se capture); con precio propio lo conserva. Una propuesta pendiente sigue pendiente.
  - **Otra fruta** (`producto_codigo`): se valida en Dataverse solo si cambia (si no responde, 503 y nada se guarda).
    Toma la tolerancia **vigente** de esa fruta (400 `sin_tolerancia` si no hay); la caja, cambie o no, debe estar
    permitida para ella (400 `caja_no_permitida`). Se quitan el precio y el tipo de pago propios (sigue el del día) y se
    cancela la propuesta pendiente (409 `propuesta_en_uso` si alguien la está resolviendo).
  - **Bitácora:** un movimiento por campo que cambió, con antes y después en la descripción y en `datos`:
    `fruta_preboleta`, `tipo_negociacion`, `cantidad_preboleta`, `caja_preboleta`, `fecha_preboleta`, y
    `precio_preboleta` si el cambio de fecha o de fruta movió el precio o el tipo de pago vigentes. Sin cambios reales: 200 sin movimientos.
  - El detalle trae `acciones.editar` (dueño o Admin, y `pendiente`) y al guardar sale `preboleta.actualizada`.
- **Listas que se cortan: `X-Total-Count`.** `GET /incidencias`, `GET /propuestas`, `GET /notificaciones` y
  `GET /notificaciones/envios` aceptan `limite` y `desplazamiento` (opcionales) y responden el total que cumple los
  filtros en el encabezado `X-Total-Count`. El cuerpo sigue siendo la misma lista y los topes por omisión no
  cambian (300, 300, 50 y 100), así que la app móvil no se entera.
- **Filtros de la lista** (`GET /preboletas`), todos opcionales y combinables: `folio` (`PB-0012`, `pb 12` o `12`,
  exacto; si no es un folio, 400), `proveedor` (nombre o cuenta, «contiene»), `proveedor_cuenta` (exacta, la de
  siempre), `producto_codigo`, `comprador_id`, `unidad_negocio_id`, `estados[]`, `atrasadas`, `con_incidencia`, y `desde`/`hasta`, que
  aplican a `tipo_fecha`: `llegada` (la programada, por omisión) o `creacion` (día de México). Ni la unidad ni
  `tipo_fecha` solos cuentan como filtro. `primera_carga_at` es la llegada real (primera entrada no cancelada).
  `GET /preboletas/frutas` da las frutas de las preboletas visibles, para el filtro, sin consultar Dataverse.
- **Exportar a Excel** (`GET /preboletas/exportar`): los mismos filtros, visibilidad y orden de la lista, sin `limite`.
  - Tope: 10,000 filas. Si hay más, 400 `demasiadas_filas`: nunca se corta en silencio.
  - Los totales en dinero solo van para Admin y Comprador; quien es Comprador y Basculista, solo en las suyas.
  - Lo genera `XlsxWriter` (en `requirements.txt`). **Al desplegar, corre `pip install -r requirements.txt` antes de
    reiniciar:** sin la librería la API no arranca.
  - No deja movimiento en la bitácora: quién exportó y cuántas filas quedan en el log.
- **Boletas de D365** (`GET /boletas`, `X-Total-Count`): filtros `desde`/`hasta` (día de México de la 1ra pesada; sin
  ella, creación en D365 o recepción), `unidad_negocio_id` y `proveedor` («contiene»).
  - **Quién ve cuáles:** Admin, todas; Basculista, las de su unidad; Comprador, las de su unidad y las ligadas a sus
    preboletas en cualquier unidad. Si la preboleta ligada no es visible para quien consulta, no se dice cuál es.
  - `vinculo`: `ligada`, `por_conciliar`, `no_relacionada` (conciliación descartada), `fuera_de_operacion` (unidad sin
    fecha de implementación o 1ra pesada anterior) o `sin_vincular`.
- **Incidencias de cantidad** (`GET /incidencias`): filtros opcionales `desde` y `hasta` (días de México, por
  fecha de creación), `unidad_negocio_id`, `comprador_id`, `tipos[]` (`sobre_entrega`, `faltante`, `cierre_manual`)
  y `proveedor` (nombre o cuenta, «contiene»; `%`, `_` y `\` se buscan como texto). **Las fechas no esconden las
  pendientes:** solo filtran las resueltas, registradas o canceladas, así la lista y el globito de la pestaña
  coinciden. Cada fila trae `puede_resolver`. `GET /incidencias/{id}` da una sola (compradores y Admin; 404 si es de
  conciliación) con `creado_por` (quien originó el movimiento, o «Sistema») y cómo va hoy su preboleta
  (`cajas_acumuladas_actual`, `estado_preboleta`).
- **Conciliación:** `GET /conciliaciones?proveedor=` filtra pendientes y resueltas por nombre o cuenta del
  proveedor de la boleta, o por el folio de la boleta (`BMP-000041614` o una parte). Las sugerencias del detalle (`preboletas`, cada una con `motivo`) son: la que esperaba el
  motor (`esperada`), luego las no terminadas del proveedor de la boleta en su unidad, hasta 10 (`abierta`); si no
  tiene abiertas, sus 2 más recientes (`reciente`). Las demás se buscan (`busqueda`).
- **Marcar avisos leídos** (`POST /notificaciones/leidas`): `ids` (esos), `hasta_id` (todos los míos sin leer con id
  menor o igual: el panel manda el más nuevo que se vio, así se marcan también los que no cabían en la lista) o
  ninguno (todos). `ids` y `hasta_id` juntos: 400.
- **Configuración incompleta** (`GET /configuracion/incompleta`, solo Admin, 403 `sin_permiso`): por unidad, las
  frutas MP de D365 sin tolerancia o sin ninguna caja activa permitida para la fruta y en la unidad (lo que haría
  fallar la creación de una preboleta). Si Dataverse no responde, revisa solo las frutas que la base ya conoce
  (`dataverse_disponible: false`).
- **Bitácora:** cada acción deja un `movimiento`, con quién la hizo o "Sistema". Los avisos de tiempo real salen con `pg_notify` en la misma transacción, así nunca se avisa algo que se revirtió.
- **Orden de candados:** báscula → carga → preboleta → incidencias → propuestas. Así ni el motor ni las peticiones se
  bloquean entre sí. Autorizar o rechazar una propuesta la toma **antes** que la preboleta; por eso cancelar y cambiar la
  fruta toman las propuestas sin esperar (`NOWAIT`) y, si alguien las tiene, piden reintentar.
- **Correcciones al prototipo** (acordadas en el plan):
  1. Una sola sobre-entrega pendiente a la vez.
  2. Al reabrir siempre se cancelan el faltante y el cierre a mano vigentes.
  3. Las cajas se corrigen mientras la boleta no esté cerrada en D365.
  4. Una propuesta igual al precio del día vuelve a seguirlo.
  5. La unidad es obligatoria al crear.
- **Boletas atrasadas:** el camión que está en la báscula solo se liga a una boleta si entró antes de la 1ra pesada de esa boleta (con 10 min de tolerancia de reloj).
