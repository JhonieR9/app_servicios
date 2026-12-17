from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from routers import clientes, trabajadores, chat, pagos, psicologa, mfa_api, pqrs
import mfa
import legal
from config import DB_CONFIG, conectar_bd
import os
import security   # módulo centralizado de seguridad

app = FastAPI(title="TalentHub API", version="2.0.0")

# ============================================
# MIDDLEWARE DE SEGURIDAD
# ============================================

# 1. Headers de seguridad HTTP (XSS, clickjacking, sniffing, CSP, HSTS)
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)

        # Previene que la página se cargue dentro de un iframe (clickjacking)
        response.headers["X-Frame-Options"] = "SAMEORIGIN"

        # El navegador no debe inferir el Content-Type (MIME sniffing)
        response.headers["X-Content-Type-Options"] = "nosniff"

        # Filtro XSS del navegador (legado, sigue siendo útil en IE/Edge old)
        response.headers["X-XSS-Protection"] = "1; mode=block"

        # No filtrar la URL completa en el Referer a sitios externos
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        # Permisos de APIs del navegador
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(self), payment=(self)"
        )

        # Content-Security-Policy
        # - Permite recursos propios + CDNs usadas (Bootstrap Icons, Leaflet, etc.)
        # - Bloquea inline scripts fuera de los permitidos explícitamente
        # - No afecta a las páginas ya que usan nonce/unsafe-inline por Jinja2
        is_html = "text/html" in response.headers.get("content-type", "")
        if is_html:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' 'unsafe-eval' "
                    "https://cdn.jsdelivr.net https://unpkg.com https://js.wompi.co "
                    "https://checkout.wompi.co "
                    "https://api.mapbox.com https://events.mapbox.com "
                    "https://maps.googleapis.com https://maps.gstatic.com; "
                "style-src 'self' 'unsafe-inline' "
                    "https://cdn.jsdelivr.net https://fonts.googleapis.com https://unpkg.com "
                    "https://api.mapbox.com https://fonts.googleapis.com; "
                "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
                "img-src 'self' data: blob: https: https://maps.gstatic.com https://maps.googleapis.com; "
                "worker-src blob:; "
                "connect-src 'self' https://api.wompi.co https://sandbox.wompi.co https://checkout.wompi.co wss: "
                    "https://api.mapbox.com https://events.mapbox.com "
                    "https://maps.googleapis.com https://places.googleapis.com; "
                "frame-src https://checkout.wompi.co; "
                "object-src 'none'; "
                "base-uri 'self';"
            )

        # HSTS: fuerza HTTPS por 1 año (solo en producción con HTTPS)
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains; preload"
            )

        return response

app.add_middleware(SecurityHeadersMiddleware)

# 2. Rate limiting sobre intentos fallidos en login (usa security.py)
#    El bloqueo real se aplica en cada endpoint de login; este middleware
#    solo hace un chequeo preventivo antes de que la request llegue al router.
@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    path   = request.url.path
    method = request.method

    if method == "POST" and "/login" in path:
        ip = security._get_ip(request)
        # Determinar nivel de strictness según la ruta
        tipo = "admin" if ("/admin/login" in path or "/psicologa/login" in path) else "normal"
        if security.esta_bloqueado(ip, tipo):
            security.log_rate_blocked(ip, path)
            return security.respuesta_bloqueado()

    return await call_next(request)

# 3. CORS (controla qué dominios pueden hacer requests)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Permitir todos los orígenes (la app sirve su propio frontend)
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Montar archivos estáticos
app.mount("/static", StaticFiles(directory="static"), name="static")

# Service Worker en la raíz para que el scope sea "/" y las notificaciones push
# funcionen en todos los navegadores Android (Chrome, Samsung Internet, etc.)
@app.get("/sw.js", include_in_schema=False)
def sw_raiz():
    from fastapi.responses import FileResponse
    return FileResponse("static/sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/",
                                 "Cache-Control": "no-cache, no-store, must-revalidate"})

# Templates
templates = Jinja2Templates(directory="templates")

# Incluir routers
app.include_router(clientes.router)
app.include_router(trabajadores.router)
app.include_router(chat.router)
app.include_router(pagos.router)
app.include_router(psicologa.router)
app.include_router(mfa_api.router)
app.include_router(pqrs.router)


@app.on_event("startup")
def crear_tablas_legales():
    """Tablas de aceptaciones legales y PQRS (no debe impedir el arranque si falla)."""
    try:
        legal.ensure_tablas()
    except Exception as e:
        print(f"[LEGAL] No se pudieron crear las tablas: {e}")



@app.on_event("startup")
def crear_tablas_mfa():
    """Tablas de verificación en dos pasos (no debe impedir el arranque si falla)."""
    try:
        mfa.ensure_tablas()
    except Exception as e:
        print(f"[MFA] No se pudieron crear las tablas: {e}")

# ============================================
# CREAR TABLAS AL ARRANCAR (si no existen)
# ============================================

@app.on_event("startup")
def crear_tablas():
    try:
        conn = conectar_bd()
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `categorias_servicio` (
              `id_categoria` int NOT NULL AUTO_INCREMENT,
              `nombre_categoria` varchar(100) NOT NULL,
              `descripcion` text,
              `icono` varchar(50) DEFAULT NULL,
              `estado` varchar(20) DEFAULT 'activo',
              PRIMARY KEY (`id_categoria`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Solo insertar si la tabla está vacía para evitar duplicados
        cursor.execute("SELECT COUNT(*) FROM categorias_servicio")
        count = cursor.fetchone()[0]
        
        if count == 0:
            categorias = [
                (1,  'Plomería',           'Reparación de tuberías, grifos y sistemas de agua'),
                (2,  'Electricidad',       'Instalaciones eléctricas y reparaciones'),
                (3,  'Limpieza',           'Limpieza de hogares, oficinas y espacios'),
                (4,  'Carpintería',        'Muebles, puertas, ventanas y trabajos en madera'),
                (5,  'Pintura',            'Pintura de interiores y exteriores'),
                (6,  'Jardinería',         'Corte de césped, poda y mantenimiento de jardines'),
                (7,  'Cerrajería',         'Apertura de puertas y cambio de chapas'),
                (8,  'Mudanza',            'Transporte de muebles y trasteos'),
                (9,  'Construcción',       'Remodelaciones, pisos, techos y obras civiles'),
                (10, 'Vidriería',          'Instalación y reparación de vidrios'),
                (11, 'Impermeabilización', 'Sellado de filtraciones y techos'),
                (12, 'Lavandería',         'Lavado y planchado de ropa a domicilio'),
                (13, 'Control de plagas',  'Fumigación y eliminación de insectos'),
                (14, 'Tecnología',         'Reparación de computadores y redes WiFi'),
                (15, 'Electrodomésticos',  'Reparación de neveras, lavadoras y hornos'),
                (16, 'CCTV y Alarmas',     'Instalación de cámaras y sistemas de alarma'),
                (17, 'Transporte',         'Domicilios, diligencias y carga'),
                (18, 'Mecánica',           'Reparación de vehículos a domicilio'),
                (19, 'Salud',              'Enfermería, fisioterapia y cuidado en casa'),
                (20, 'Belleza',            'Corte de cabello, manicure y maquillaje'),
                (21, 'Masajes',            'Masajes terapéuticos y relajantes a domicilio'),
                (22, 'Veterinaria',        'Cuidado veterinario a domicilio'),
                (23, 'Educación',          'Clases particulares y refuerzo escolar'),
                (24, 'Idiomas',            'Clases de inglés, francés y otros idiomas'),
                (25, 'Gastronomía',        'Cocineros a domicilio, catering y alimentos'),
                (26, 'Eventos',            'Organización de fiestas y decoración'),
                (27, 'Fotografía',         'Fotografía y video para eventos'),
                (28, 'Contabilidad',       'Declaraciones de renta y asesoría fiscal'),
                (29, 'Diseño',             'Diseño gráfico, logos y publicidad'),
                (30, 'Mensajería',         'Envío de paquetes y documentos'),
                (31, 'Mascotas',           'Paseo, cuidado, guardería y grooming de mascotas'),
                (32, 'Reparaciones Locativas', 'Mantenimiento general de inmuebles, arreglos menores, adecuaciones'),
            ]
            for id_cat, nombre, descripcion in categorias:
                cursor.execute(
                    "INSERT INTO categorias_servicio (id_categoria, nombre_categoria, descripcion, estado) VALUES (%s, %s, %s, 'activo')",
                    (id_cat, nombre, descripcion)
                )
            print(f"✅ {len(categorias)} categorías insertadas")

        # Insertar Mascotas si no existe (para BDs que ya tenían datos)
        try:
            cursor.execute("""
                INSERT IGNORE INTO categorias_servicio (id_categoria, nombre_categoria, descripcion, estado)
                VALUES (31, 'Mascotas', 'Paseo, cuidado, guardería y grooming de mascotas', 'activo')
            """)
            cursor.execute("""
                INSERT IGNORE INTO categorias_servicio (id_categoria, nombre_categoria, descripcion, estado)
                VALUES (32, 'Reparaciones Locativas', 'Mantenimiento general de inmuebles, arreglos menores, adecuaciones', 'activo')
            """)
            cursor.execute("""
                INSERT IGNORE INTO categorias_servicio (id_categoria, nombre_categoria, descripcion, estado)
                VALUES (33, 'Psicología', 'Terapia, orientación y acompañamiento psicológico a domicilio', 'activo')
            """)
            cursor.execute("""
                INSERT IGNORE INTO categorias_servicio (id_categoria, nombre_categoria, descripcion, estado)
                VALUES (34, 'Derecho', 'Asesoría legal, trámites jurídicos y consultoría', 'activo')
            """)
            conn.commit()
        except Exception:
            pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `solicitudes_servicio` (
              `id_solicitud`        int NOT NULL AUTO_INCREMENT,
              `id_cliente`          int DEFAULT NULL,
              `id_categoria`        int DEFAULT NULL,
              `id_trabajador`       int DEFAULT NULL,
              `titulo`              varchar(255) DEFAULT NULL,
              `descripcion`         text,
              `direccion_servicio`  text,
              `ciudad`              varchar(100) DEFAULT NULL,
              `departamento`        varchar(100) DEFAULT NULL,
              `fecha_programada`    datetime DEFAULT NULL,
              `estado`              varchar(50) DEFAULT 'pendiente',
              `fecha_solicitud`     datetime DEFAULT CURRENT_TIMESTAMP,
              `fecha_aceptacion`    datetime DEFAULT NULL,
              `fecha_inicio`        datetime DEFAULT NULL,
              `fecha_finalizacion`  datetime DEFAULT NULL,
              `precio_final`        decimal(10,2) DEFAULT NULL,
              `motivo_cancelacion`  text,
              PRIMARY KEY (`id_solicitud`),
              KEY `idx_sol_estado`    (`estado`),
              KEY `idx_sol_cliente`   (`id_cliente`),
              KEY `idx_sol_categoria` (`id_categoria`),
              KEY `idx_sol_trabajador`(`id_trabajador`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Agregar columnas faltantes si la tabla ya existía sin ellas
        for col, definition in [
            ('id_trabajador',      'int DEFAULT NULL AFTER id_categoria'),
            ('fecha_aceptacion',   'datetime DEFAULT NULL'),
            ('fecha_inicio',       'datetime DEFAULT NULL'),
            ('fecha_finalizacion', 'datetime DEFAULT NULL'),
            ('precio_final',       'decimal(10,2) DEFAULT NULL'),
            ('metodo_pago',        "varchar(50) DEFAULT 'nequi'"),
            ('codigo_confirmacion',"varchar(10) DEFAULT NULL"),
            ('codigo_inicio',      "varchar(10) DEFAULT NULL"),
            ('cotizacion_horas',   "decimal(4,1) DEFAULT NULL"),
            ('cotizacion_precio',  "decimal(10,2) DEFAULT NULL"),
            ('cotizacion_nota',    "text DEFAULT NULL"),
            ('cotizacion_fecha',   "datetime DEFAULT NULL"),
            # Datos propios de la categoría (JSON): destino, vehículo, carga... en Transporte/Mudanza/Mensajería
            ('detalles_servicio',  "text DEFAULT NULL"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE solicitudes_servicio ADD COLUMN {col} {definition}")
            except Exception:
                pass  # Ya existe

        # Columnas GPS en disponibilidad
        for col, definition in [
            ('disponible',          'tinyint(1) DEFAULT 0'),
            ('latitud',             'decimal(10,8) DEFAULT NULL'),
            ('longitud',            'decimal(11,8) DEFAULT NULL'),
            ('ultima_actualizacion','datetime DEFAULT NULL'),
        ]:
            try:
                cursor.execute(f"ALTER TABLE disponibilidad ADD COLUMN {col} {definition}")
            except Exception:
                pass  # Ya existe

        # Columna password_hash en personas (para login trabajador)
        try:
            cursor.execute("ALTER TABLE personas ADD COLUMN password_hash varchar(255) DEFAULT NULL")
        except Exception:
            pass

        # Columna verificado en correo_persona (si no existe)
        try:
            cursor.execute("ALTER TABLE correo_persona ADD COLUMN verificado tinyint(1) DEFAULT 0")
        except Exception:
            pass

        # Columnas medio_pago y banco en detalles_persona
        for col, definition in [
            ('medio_pago',          "varchar(200) DEFAULT NULL"),
            ('medio_pago_principal',"varchar(50) DEFAULT NULL"),
            ('banco',               "varchar(100) DEFAULT NULL"),
            ('tipo_cuenta',         "varchar(20) DEFAULT NULL"),
            ('numero_cuenta',       "varchar(30) DEFAULT NULL"),
            ('titular_cuenta',      "varchar(120) DEFAULT NULL"),
            ('arl',                 "varchar(100) DEFAULT NULL"),
            ('eps',                 "varchar(100) DEFAULT NULL"),
            ('nivel_estudio',       "varchar(50) DEFAULT NULL"),
            ('certificado_estudio', "varchar(255) DEFAULT NULL"),
            ('certificado_estudio_data', "longblob DEFAULT NULL"),
            ('certificado_estudio_tipo', "varchar(50) DEFAULT NULL"),
            ('foto_perfil_data',    "longblob DEFAULT NULL"),
            ('foto_perfil_tipo',    "varchar(50) DEFAULT NULL"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE detalles_persona ADD COLUMN {col} {definition}")
            except Exception:
                pass

        # Tabla calificaciones
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `calificaciones` (
              `id_calificacion`   int NOT NULL AUTO_INCREMENT,
              `id_solicitud`      int DEFAULT NULL,
              `id_cliente`        int DEFAULT NULL,
              `id_trabajador`     int DEFAULT NULL,
              `tipo_calificacion` varchar(50) DEFAULT 'cliente_a_trabajador',
              `puntuacion`        int DEFAULT NULL,
              `comentario`        text,
              `fecha_calificacion` datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id_calificacion`),
              KEY `idx_cal_trabajador` (`id_trabajador`),
              KEY `idx_cal_solicitud`  (`id_solicitud`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Tabla tokens de recuperación de contraseña
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `tokens_recuperacion` (
              `id_token`      int NOT NULL AUTO_INCREMENT,
              `tipo_usuario`  enum('trabajador','cliente') NOT NULL,
              `id_usuario`    int NOT NULL,
              `correo`        varchar(255) NOT NULL,
              `token`         varchar(100) NOT NULL,
              `usado`         tinyint(1) DEFAULT 0,
              `fecha_expiracion` datetime NOT NULL,
              `fecha_creacion`   datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id_token`),
              UNIQUE KEY `uk_token` (`token`),
              KEY `idx_token_usuario` (`tipo_usuario`, `id_usuario`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Columna tags en calificaciones (para chips descriptivos)
        try:
            cursor.execute("ALTER TABLE calificaciones ADD COLUMN tags varchar(500) DEFAULT NULL")
        except Exception:
            pass  # Ya existe

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `mensajes_chat` (
              `id_mensaje`      int NOT NULL AUTO_INCREMENT,
              `id_solicitud`    int NOT NULL,
              `tipo_remitente`  enum('cliente','trabajador','sistema') NOT NULL,
              `id_remitente`    int DEFAULT NULL,
              `mensaje`         text NOT NULL,
              `leido`           tinyint(1) DEFAULT 0,
              `fecha_envio`     datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id_mensaje`),
              KEY `idx_chat_solicitud` (`id_solicitud`),
              KEY `idx_chat_fecha`     (`fecha_envio`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Tabla suscripciones push (Web Push / VAPID)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `push_subscriptions` (
              `id`           int NOT NULL AUTO_INCREMENT,
              `tipo_usuario` enum('trabajador','cliente') NOT NULL DEFAULT 'trabajador',
              `id_usuario`   int NOT NULL,
              `endpoint`     text NOT NULL,
              `p256dh`       text NOT NULL,
              `auth`         text NOT NULL,
              `fecha_reg`    datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id`),
              KEY `idx_push_usuario` (`tipo_usuario`, `id_usuario`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Tabla fotos de servicio (antes/después)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `fotos_servicio` (
              `id_foto`       int NOT NULL AUTO_INCREMENT,
              `id_solicitud`  int NOT NULL,
              `id_trabajador` int NOT NULL,
              `tipo_foto`     enum('antes','despues','progreso') DEFAULT 'progreso',
              `foto_data`     longblob NOT NULL,
              `foto_tipo`     varchar(50) DEFAULT 'image/jpeg',
              `descripcion`   varchar(200) DEFAULT NULL,
              `fecha_subida`  datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id_foto`),
              KEY `idx_foto_solicitud` (`id_solicitud`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Tabla favoritos del cliente
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `favoritos_cliente` (
              `id`            int NOT NULL AUTO_INCREMENT,
              `id_cliente`    int NOT NULL,
              `id_trabajador` int NOT NULL,
              `fecha_guardado` datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id`),
              UNIQUE KEY `uk_fav` (`id_cliente`, `id_trabajador`),
              KEY `idx_fav_cliente` (`id_cliente`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Tabla pagos (Wompi)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `pagos_solicitud` (
              `id`                      int NOT NULL AUTO_INCREMENT,
              `id_solicitud`            int NOT NULL,
              `id_cliente`              int NOT NULL,
              `referencia_wompi`        varchar(100) NOT NULL,
              `id_transaccion_wompi`    varchar(100) DEFAULT NULL,
              `monto`                   decimal(10,2) NOT NULL,
              `estado_wompi`            varchar(30) DEFAULT 'PENDING',
              `fecha_creacion`          datetime DEFAULT CURRENT_TIMESTAMP,
              `fecha_actualizacion`     datetime DEFAULT NULL,
              PRIMARY KEY (`id`),
              UNIQUE KEY `uk_referencia` (`referencia_wompi`),
              KEY `idx_pago_solicitud` (`id_solicitud`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Columna pago_estado en solicitudes
        try:
            cursor.execute("ALTER TABLE solicitudes_servicio ADD COLUMN pago_estado varchar(20) DEFAULT 'pendiente'")
        except Exception:
            pass

        # Columnas dispersión en pagos
        for col, definition in [
            ('dispersado',       "tinyint(1) DEFAULT 0"),
            ('fecha_dispersion', "datetime DEFAULT NULL"),
            # Valor del servicio que se le debe al trabajador, fijado al crear el pago
            ('monto_trabajador', "decimal(10,2) DEFAULT NULL"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE pagos_solicitud ADD COLUMN {col} {definition}")
            except Exception:
                pass

        # Tabla especialidades del trabajador
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `especialidades_trabajador` (
              `id`              int NOT NULL AUTO_INCREMENT,
              `id_persona`      int NOT NULL,
              `categoria`       varchar(100) NOT NULL,
              `especialidad`    varchar(200) NOT NULL,
              `fecha_agregada`  datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id`),
              KEY `idx_esp_persona` (`id_persona`),
              KEY `idx_esp_categoria` (`categoria`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Tabla ciudades de servicio del trabajador
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `ciudades_servicio_trabajador` (
              `id`              int NOT NULL AUTO_INCREMENT,
              `id_persona`      int NOT NULL,
              `ciudad`          varchar(100) NOT NULL,
              `departamento`    varchar(100) DEFAULT NULL,
              `fecha_agregada`  datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id`),
              KEY `idx_ciudad_persona` (`id_persona`),
              KEY `idx_ciudad_nombre` (`ciudad`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Columna ciudad_nacimiento en personas
        try:
            cursor.execute("ALTER TABLE personas ADD COLUMN ciudad_nacimiento varchar(100) DEFAULT NULL")
        except Exception:
            pass

        # Columna motivo_rechazo en personas
        try:
            cursor.execute("ALTER TABLE personas ADD COLUMN motivo_rechazo text DEFAULT NULL")
        except Exception:
            pass

        # Tabla referencias personales del trabajador
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `referencias_personales` (
              `id`              int NOT NULL AUTO_INCREMENT,
              `id_persona`      int NOT NULL,
              `nombre`          varchar(120) NOT NULL,
              `celular`         varchar(15) NOT NULL,
              `correo`          varchar(150) DEFAULT NULL,
              `descripcion`     varchar(200) DEFAULT NULL,
              `fecha_agregada`  datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id`),
              KEY `idx_ref_persona` (`id_persona`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Tabla para registrar solicitudes rechazadas por un trabajador
        # Evita que la misma solicitud le aparezca de nuevo tras rechazarla
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS `solicitudes_rechazadas_trabajador` (
              `id`            int NOT NULL AUTO_INCREMENT,
              `id_solicitud`  int NOT NULL,
              `id_persona`    int NOT NULL,
              `fecha_rechazo` datetime DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (`id`),
              UNIQUE KEY `uq_rechazo` (`id_solicitud`, `id_persona`),
              KEY `idx_rechazos_persona` (`id_persona`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        conn.commit()
        cursor.close()
        conn.close()
        print("✅ Tablas verificadas/creadas correctamente")
    except Exception as e:
        print(f"⚠️ Error al crear tablas: {e}")

# ============================================
# SCHEDULER — RECORDATORIOS AUTOMÁTICOS
# ============================================

def iniciar_scheduler():
    """Scheduler en background que envía recordatorios a trabajadores según su horario"""
    import threading
    import time
    from datetime import datetime, timedelta

    HORARIOS_NOTIF = {
        # id_horario: (hora_envio_hour, hora_envio_minute, mensaje)
        7:  (7, 50, "¡Buenos días! Tu horario 8am-12pm está por empezar. Activa tu disponibilidad 🟢"),
        8:  (13, 50, "¡Buenas tardes! Tu horario 2pm-6pm está por empezar. Activa tu disponibilidad 🟢"),
        9:  (17, 50, "¡Buenas noches! Tu horario 6pm-10pm está por empezar. Activa tu disponibilidad 🟢"),
        11: (7, 50, "¡Buenos días! Tu jornada 8am-6pm está por empezar. Activa tu disponibilidad 🟢"),
        12: (7, 50, "¡Buenos días! Estás en horario 8am-10pm. Activa tu disponibilidad 🟢"),
        10: (7, 50, "¡Buenos días! Estás disponible 24h. Activa tu disponibilidad si no lo has hecho 🟢"),
    }

    notificados_hoy = set()  # evitar duplicados en el mismo día

    def _loop():
        nonlocal notificados_hoy
        while True:
            try:
                # Hora Colombia (UTC-5)
                ahora = datetime.utcnow() - timedelta(hours=5)
                hora_actual = ahora.hour
                minuto_actual = ahora.minute
                dia_actual = ahora.strftime('%Y-%m-%d')

                # Resetear set de notificados cada día
                if not any(dia_actual in s for s in notificados_hoy):
                    notificados_hoy = set()

                for id_horario, (h, m, mensaje) in HORARIOS_NOTIF.items():
                    if hora_actual == h and minuto_actual == m:
                        clave = f"{dia_actual}_{id_horario}"
                        if clave in notificados_hoy:
                            continue
                        notificados_hoy.add(clave)

                        # Enviar push a trabajadores con este horario que NO están activos
                        _enviar_recordatorio(id_horario, mensaje)

            except Exception as ex:
                print(f"[SCHEDULER] Error: {ex}")

            time.sleep(60)  # revisar cada minuto

    def _enviar_recordatorio(id_horario, mensaje):
        try:
            import json

            conn = conectar_bd()
            cursor = conn.cursor(dictionary=True)

            # Buscar trabajadores con ese horario que NO tienen disponible=1
            cursor.execute("""
                SELECT DISTINCT ps.id_usuario, ps.endpoint, ps.p256dh, ps.auth
                FROM push_subscriptions ps
                INNER JOIN disponibilidad d ON ps.id_usuario = d.id_persona
                WHERE ps.tipo_usuario = 'trabajador'
                  AND d.id_horario = %s
                  AND (d.disponible = 0 OR d.disponible IS NULL)
            """, (id_horario,))
            subs = cursor.fetchall()
            cursor.close()
            conn.close()

            if not subs:
                return

            try:
                from pywebpush import webpush, WebPushException
            except ImportError:
                print("[SCHEDULER] pywebpush no instalado")
                return

            payload = json.dumps({
                "title": "🔔 TalentHub — Hora de conectarse",
                "body": mensaje,
                "url": "/trabajador/panel",
                "icon": "/static/icons/icon-192.png"
            })

            for sub in subs:
                try:
                    webpush(
                        subscription_info={
                            "endpoint": sub["endpoint"],
                            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}
                        },
                        data=payload,
                        vapid_private_key=VAPID_PRIVATE,
                        vapid_claims=VAPID_CLAIMS
                    )
                except Exception:
                    pass

            print(f"[SCHEDULER] ✅ Recordatorio enviado a {len(subs)} trabajadores (horario {id_horario})")
        except Exception as ex:
            print(f"[SCHEDULER] Error enviando: {ex}")

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()
    print("✅ Scheduler de recordatorios iniciado")

    # ── RECORDATORIO DE SERVICIOS PROGRAMADOS (24h antes) ──
    recordados_programados = set()

    def _loop_programados():
        nonlocal recordados_programados
        while True:
            try:
                import json
                ahora = datetime.utcnow() - timedelta(hours=5)  # hora Colombia
                manana = ahora + timedelta(hours=24)

                conn = conectar_bd()
                if not conn:
                    time.sleep(300)
                    continue
                cursor = conn.cursor(dictionary=True)

                # Buscar solicitudes programadas para las próximas 24-25 horas que no hemos recordado
                cursor.execute("""
                    SELECT s.id_solicitud, s.titulo, s.fecha_programada, s.id_cliente, s.id_trabajador,
                           c.nombre_completo AS nombre_cliente,
                           p.nombre_completo AS nombre_trabajador
                    FROM solicitudes_servicio s
                    LEFT JOIN clientes c ON s.id_cliente = c.id_cliente
                    LEFT JOIN personas p ON s.id_trabajador = p.id_persona
                    WHERE s.fecha_programada IS NOT NULL
                      AND s.estado IN ('pendiente', 'aceptada')
                      AND s.fecha_programada BETWEEN %s AND %s
                """, (manana - timedelta(minutes=30), manana + timedelta(minutes=30)))
                programadas = cursor.fetchall()

                for sol in programadas:
                    clave = f"prog_{sol['id_solicitud']}"
                    if clave in recordados_programados:
                        continue
                    recordados_programados.add(clave)

                    fecha_str = sol['fecha_programada'].strftime('%d/%m/%Y %I:%M %p') if hasattr(sol['fecha_programada'], 'strftime') else str(sol['fecha_programada'])

                    # Push al trabajador
                    if sol['id_trabajador']:
                        cursor.execute("""
                            SELECT endpoint, p256dh, auth FROM push_subscriptions
                            WHERE tipo_usuario = 'trabajador' AND id_usuario = %s
                        """, (sol['id_trabajador'],))
                        subs_t = cursor.fetchall()
                        if subs_t:
                            try:
                                from pywebpush import webpush, WebPushException
                                payload = json.dumps({
                                    "title": "📅 Recordatorio — Servicio mañana",
                                    "body": f"Tienes un servicio programado mañana: {sol['titulo'] or 'Servicio'} a las {fecha_str.split(' ')[1]} {fecha_str.split(' ')[2] if len(fecha_str.split(' '))>2 else ''}",
                                    "url": "/trabajador/panel",
                                    "icon": "/static/icons/icon-192.png"
                                })
                                for sub in subs_t:
                                    try:
                                        webpush(
                                            subscription_info={"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                                            data=payload,
                                            vapid_private_key=VAPID_PRIVATE,
                                            vapid_claims=VAPID_CLAIMS
                                        )
                                    except: pass
                            except ImportError: pass

                    # Push al cliente
                    if sol['id_cliente']:
                        cursor.execute("""
                            SELECT endpoint, p256dh, auth FROM push_subscriptions
                            WHERE tipo_usuario = 'cliente' AND id_usuario = %s
                        """, (sol['id_cliente'],))
                        subs_c = cursor.fetchall()
                        if subs_c:
                            try:
                                from pywebpush import webpush, WebPushException
                                payload = json.dumps({
                                    "title": "📅 Recordatorio — Servicio mañana",
                                    "body": f"Tu servicio '{sol['titulo'] or 'Servicio'}' es mañana {fecha_str}. ¡Prepárate!",
                                    "url": "/cliente/mis_solicitudes",
                                    "icon": "/static/icons/icon-192.png"
                                })
                                for sub in subs_c:
                                    try:
                                        webpush(
                                            subscription_info={"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                                            data=payload,
                                            vapid_private_key=VAPID_PRIVATE,
                                            vapid_claims=VAPID_CLAIMS
                                        )
                                    except: pass
                            except ImportError: pass

                    # Email recordatorio al trabajador
                    if sol['id_trabajador']:
                        try:
                            cursor.execute("SELECT correo FROM correo_persona WHERE id_persona = %s LIMIT 1", (sol['id_trabajador'],))
                            row_email = cursor.fetchone()
                            if row_email and row_email['correo']:
                                import smtplib
                                from email.mime.text import MIMEText
                                from email.mime.multipart import MIMEMultipart
                                import os
                                correo_dest = row_email['correo']
                                msg = MIMEMultipart('alternative')
                                msg['Subject'] = f"📅 Recordatorio: Servicio mañana — {sol['titulo'] or 'TalentHub'}"
                                msg['From'] = os.getenv('MAIL_USER', 'talenthubcol@gmail.com')
                                msg['To'] = correo_dest
                                html_body = f"""
                                <div style="font-family:Arial,sans-serif;max-width:500px;margin:0 auto;padding:20px">
                                    <h2 style="color:#4f46e5">📅 Recordatorio de servicio</h2>
                                    <p>Hola <strong>{sol['nombre_trabajador'] or 'Profesional'}</strong>,</p>
                                    <p>Te recordamos que tienes un servicio programado para <strong>mañana</strong>:</p>
                                    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:16px;margin:16px 0">
                                        <p style="margin:0"><strong>📋 {sol['titulo'] or 'Servicio'}</strong></p>
                                        <p style="margin:8px 0 0;color:#64748b">🕐 {fecha_str}</p>
                                        <p style="margin:4px 0 0;color:#64748b">👤 Cliente: {sol['nombre_cliente'] or 'Cliente'}</p>
                                    </div>
                                    <p style="color:#64748b;font-size:0.9rem">¡No olvides confirmar tu asistencia!</p>
                                </div>
                                """
                                msg.attach(MIMEText(html_body, 'html'))
                                try:
                                    smtp = smtplib.SMTP('smtp.gmail.com', 587)
                                    smtp.starttls()
                                    smtp.login(os.getenv('MAIL_USER','talenthubcol@gmail.com'), os.getenv('MAIL_PASS',''))
                                    smtp.send_message(msg)
                                    smtp.quit()
                                except: pass
                        except: pass

                    print(f"[SCHEDULER] 📅 Recordatorio programado enviado: solicitud #{sol['id_solicitud']}")

                    # WhatsApp recordatorio
                    try:
                        from whatsapp import notificar_recordatorio as _wa_rec
                        # Al trabajador
                        if sol['id_trabajador']:
                            cursor.execute("SELECT telefono FROM telefono_persona WHERE id_persona = %s LIMIT 1", (sol['id_trabajador'],))
                            tel_t = cursor.fetchone()
                            if tel_t and tel_t['telefono']:
                                _wa_rec(tel_t['telefono'], sol['nombre_trabajador'] or 'Profesional', sol['titulo'] or 'Servicio', fecha_str, True)
                        # Al cliente
                        if sol['id_cliente']:
                            cursor.execute("SELECT telefono FROM clientes WHERE id_cliente = %s LIMIT 1", (sol['id_cliente'],))
                            tel_c = cursor.fetchone()
                            if tel_c and tel_c.get('telefono'):
                                _wa_rec(tel_c['telefono'], sol['nombre_cliente'] or 'Cliente', sol['titulo'] or 'Servicio', fecha_str, False)
                    except Exception as _we:
                        print(f"[WA] Error recordatorio: {_we}")

                cursor.close()
                conn.close()

            except Exception as ex:
                print(f"[SCHEDULER-PROG] Error: {ex}")

            time.sleep(600)  # revisar cada 10 minutos

    thread2 = threading.Thread(target=_loop_programados, daemon=True)
    thread2.start()
    print("✅ Scheduler de recordatorios programados (24h antes) iniciado")

# Iniciar scheduler al arrancar
@app.on_event("startup")
def iniciar_recordatorios():
    iniciar_scheduler()

# ============================================
# PÁGINA PRINCIPAL - SOLO FORMULARIO
# ============================================

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})

@app.get("/instalar", response_class=HTMLResponse)
def instalar(request: Request):
    return templates.TemplateResponse("instalar.html", {"request": request})

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    from fastapi.responses import FileResponse
    return FileResponse("static/icons/icon-192.png", media_type="image/png")

@app.get("/como-funciona", response_class=HTMLResponse)
def como_funciona(request: Request):
    return templates.TemplateResponse("como_funciona.html", {"request": request})

@app.get("/privacidad", response_class=HTMLResponse)
def privacidad(request: Request):
    inicio_url, inicio_txt = legal.destino_inicio(request)
    return templates.TemplateResponse("privacidad.html", {"request": request, "legal": legal.datos_legales(),
                                                          "inicio_url": inicio_url, "inicio_txt": inicio_txt})

@app.get("/terminos", response_class=HTMLResponse)
def terminos(request: Request):
    inicio_url, inicio_txt = legal.destino_inicio(request)
    return templates.TemplateResponse("terminos.html", {"request": request, "legal": legal.datos_legales(),
                                                        "inicio_url": inicio_url, "inicio_txt": inicio_txt})

@app.get("/inicio", response_class=HTMLResponse)
def mostrar_solo_formulario(request: Request):
    return templates.TemplateResponse("solo_formulario.html", {"request": request})

# ============================================
# HEALTH CHECK
# ============================================

@app.get("/health")
def health_check():
    return {"status": "ok", "message": "TalentHub API is running"}

@app.get("/health/email-test")
def test_email(request: Request):
    """Diagnóstico de email — solo admin"""
    import os
    import requests as _req

    # Verificar admin
    if not trabajadores.verificar_admin(request):
        return {"error": "No autorizado"}

    resend_key = os.getenv("RESEND_API_KEY", "")
    gmail_user = os.getenv("GMAIL_USER", "")

    if not resend_key:
        return {
            "status": "error",
            "detail": "Variable RESEND_API_KEY no configurada en Railway",
            "RESEND_API_KEY_len": 0,
            "GMAIL_USER": gmail_user or "(vacío)"
        }

    from_email = "noreply@talenthubcol.com"
    to_email = gmail_user if gmail_user else "delivered@resend.dev"

    try:
        resp = _req.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {resend_key}",
                "Content-Type": "application/json"
            },
            json={
                "from": f"TalentHub <{from_email}>",
                "to": [to_email],
                "subject": "Test Email TalentHub",
                "html": "<p>Este es un email de prueba desde TalentHub en Railway.</p>"
            },
            timeout=15
        )

        if resp.status_code in (200, 201):
            return {
                "status": "ok",
                "detail": f"Email de prueba enviado a {to_email} via Resend",
                "resend_response": resp.json()
            }
        else:
            return {
                "status": "error",
                "detail": f"Resend respondió {resp.status_code}",
                "resend_error": resp.text,
                "from": from_email,
                "to": to_email
            }
    except Exception as e:
        return {
            "status": "error",
            "detail": str(e)
        }

# ── TWA / Play Store — Digital Asset Links ──────────────────────────
@app.get("/.well-known/assetlinks.json")
def asset_links():
    """Requerido por Google para verificar el dominio en TWA (Play Store)"""
    import os, json
    from fastapi.responses import Response as _Resp
    ruta = os.path.join("static", ".well-known", "assetlinks.json")
    try:
        with open(ruta, "r") as f:
            contenido = f.read()
        return _Resp(content=contenido, media_type="application/json")
    except Exception:
        return _Resp(content="[]", media_type="application/json")

@app.get("/uploads/{filename}")
async def servir_upload(filename: str):
    """Sirve archivos desde BD cuando no existen en disco"""
    import os
    from fastapi.responses import Response, FileResponse

    # Intentar servir desde disco primero
    ruta_disco = os.path.join("static", "uploads", filename)
    if os.path.exists(ruta_disco):
        return FileResponse(ruta_disco)

    # Si no existe en disco, buscar en BD por nombre de archivo
    try:
        conn = conectar_bd()
        cursor = conn.cursor(dictionary=True)

        # Buscar en detalles_persona por nombre de archivo
        cursor.execute("""
            SELECT 
                foto_identificacion, foto_identificacion_data, foto_identificacion_tipo,
                antecedentes_pdf, antecedentes_data, antecedentes_tipo,
                recomendaciones_archivo, recomendaciones_data, recomendaciones_tipo
            FROM detalles_persona
            WHERE foto_identificacion = %s 
               OR antecedentes_pdf = %s 
               OR recomendaciones_archivo = %s
            LIMIT 1
        """, (filename, filename, filename))

        row = cursor.fetchone()
        cursor.close()
        conn.close()

        if row:
            if row['foto_identificacion'] == filename and row['foto_identificacion_data']:
                return Response(content=bytes(row['foto_identificacion_data']),
                               media_type=row['foto_identificacion_tipo'] or 'image/jpeg')
            if row['antecedentes_pdf'] == filename and row['antecedentes_data']:
                return Response(content=bytes(row['antecedentes_data']),
                               media_type=row['antecedentes_tipo'] or 'application/pdf')
            if row['recomendaciones_archivo'] == filename and row['recomendaciones_data']:
                return Response(content=bytes(row['recomendaciones_data']),
                               media_type=row['recomendaciones_tipo'] or 'application/pdf')
    except Exception as e:
        print(f"Error sirviendo archivo {filename}: {e}")

    from fastapi.responses import JSONResponse
    return JSONResponse({"error": "Archivo no encontrado"}, status_code=404)

# ============================================
# WEB PUSH — VAPID
# ============================================

# Claves VAPID — se leen de variables de entorno (configurar en Railway).
# El fallback mantiene las claves actuales para no romper producción mientras
# se configuran las variables. IMPORTANTE: una vez estén en Railway, regenera
# estas claves y elimina los valores por defecto de aquí.
VAPID_PUBLIC  = os.getenv("VAPID_PUBLIC",  "BM66qRWQGKRktcIccA8tJ3k10D6Bslu8jjQufR89ATky-v9aKXacOD9IHxaxLR9ZdOO6A7wVxudhXCrONhZoOfo")
VAPID_PRIVATE = os.getenv("VAPID_PRIVATE", "JyFRkexRUVZRSaX93z-_Y5H_OYSVOIGyQ3QrOJ28M9A")
VAPID_CLAIMS  = {"sub": os.getenv("VAPID_SUBJECT", "mailto:admin@talenthub.app")}

@app.get("/push/vapid-public")
def get_vapid_public():
    """Devuelve la clave pública VAPID para que el frontend la use al suscribirse."""
    return {"publicKey": VAPID_PUBLIC}

@app.post("/push/subscribe")
async def push_subscribe(request: Request):
    """Guarda o actualiza la suscripción push de un usuario."""
    from fastapi.responses import JSONResponse as _JSON
    import json
    try:
        body = await request.json()
        tipo_usuario = body.get("tipo_usuario", "trabajador")
        id_usuario   = int(body.get("id_usuario", 0))
        endpoint     = body.get("endpoint", "")
        p256dh       = body.get("keys", {}).get("p256dh", "")
        auth         = body.get("keys", {}).get("auth", "")

        if not endpoint or not p256dh or not auth or not id_usuario:
            return _JSON({"error": "Datos incompletos"}, status_code=400)

        # Solo se puede suscribir a notificaciones la persona dueña de la sesión:
        # si no, cualquiera podría registrar su dispositivo con el id de otro y leer sus avisos.
        import auth as _auth
        token = request.cookies.get("session_token_cliente") if tipo_usuario == "cliente" else None
        token = token or request.cookies.get("session_token")
        sesion = _auth.verificar_sesion(token) if token else None
        if (not sesion or sesion.get("tipo_usuario") != tipo_usuario
                or int(sesion.get("id_usuario") or 0) != id_usuario):
            return _JSON({"error": "No autorizado"}, status_code=403)

        conn   = conectar_bd()
        cursor = conn.cursor()
        # Borrar suscripciones anteriores del mismo usuario en este dispositivo
        cursor.execute("""
            DELETE FROM push_subscriptions
            WHERE tipo_usuario = %s AND id_usuario = %s AND endpoint = %s
        """, (tipo_usuario, id_usuario, endpoint))
        cursor.execute("""
            INSERT INTO push_subscriptions (tipo_usuario, id_usuario, endpoint, p256dh, auth)
            VALUES (%s, %s, %s, %s, %s)
        """, (tipo_usuario, id_usuario, endpoint, p256dh, auth))
        conn.commit()
        cursor.close(); conn.close()
        return _JSON({"ok": True})
    except Exception as e:
        return _JSON({"error": str(e)}, status_code=500)

@app.post("/push/unsubscribe")
async def push_unsubscribe(request: Request):
    """Elimina la suscripción push de un usuario."""
    from fastapi.responses import JSONResponse as _JSON
    try:
        body     = await request.json()
        endpoint = body.get("endpoint", "")
        if not endpoint:
            return _JSON({"error": "endpoint requerido"}, status_code=400)
        conn   = conectar_bd()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM push_subscriptions WHERE endpoint = %s", (endpoint,))
        conn.commit()
        cursor.close(); conn.close()
        return _JSON({"ok": True})
    except Exception as e:
        return _JSON({"error": str(e)}, status_code=500)


def enviar_push_trabajadores(id_categoria: int, nombre_categoria: str, titulo_notif: str, cuerpo: str, url_destino: str = "/trabajador/panel"):
    """
    Envía notificación push a todos los trabajadores suscritos
    que tengan esa categoría de servicio.
    Acepta tanto el id como el nombre de la categoría porque servicios_persona
    guarda el texto (ej. 'Carpintería'), no el id numérico.
    """
    import threading
    def _enviar():
        try:
            import json
            try:
                from pywebpush import webpush, WebPushException
            except ImportError:
                print("[PUSH] pywebpush no instalado — omitiendo push")
                return

            conn   = conectar_bd()
            cursor = conn.cursor(dictionary=True)

            # servicios_persona.categoria es texto, no id.
            # Se compara sin tildes ni mayúsculas para no perder trabajadores por diferencias de escritura.
            cursor.execute("""
                SELECT DISTINCT ps.endpoint, ps.p256dh, ps.auth
                FROM push_subscriptions ps
                INNER JOIN servicios_persona sp ON ps.id_usuario = sp.id_persona
                WHERE ps.tipo_usuario = 'trabajador'
                  AND LOWER(CONVERT(sp.categoria USING utf8mb4)) = LOWER(CONVERT(%s USING utf8mb4))
            """, (nombre_categoria,))
            suscripciones = cursor.fetchall()
            cursor.close(); conn.close()

            if not suscripciones:
                print(f"[PUSH] Sin suscripciones para categoría '{nombre_categoria}'")
                return

            payload = json.dumps({
                "title": titulo_notif,
                "body":  cuerpo,
                "url":   url_destino,
                "icon":  "/static/icons/icon-192.png",
                "badge": "/static/icons/icon-192.png"
            })

            for sub in suscripciones:
                try:
                    webpush(
                        subscription_info={
                            "endpoint": sub["endpoint"],
                            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}
                        },
                        data=payload,
                        vapid_private_key=VAPID_PRIVATE,
                        vapid_claims=VAPID_CLAIMS
                    )
                    print(f"[PUSH] ✅ Enviado a endpoint ...{sub['endpoint'][-20:]}")
                except WebPushException as ex:
                    # Suscripción expirada o inválida — limpiar
                    if ex.response and ex.response.status_code in (404, 410):
                        try:
                            conn2   = conectar_bd()
                            cur2    = conn2.cursor()
                            cur2.execute("DELETE FROM push_subscriptions WHERE endpoint = %s", (sub["endpoint"],))
                            conn2.commit(); cur2.close(); conn2.close()
                            print(f"[PUSH] Suscripción expirada eliminada")
                        except Exception: pass
                    else:
                        print(f"[PUSH] WebPushException: {ex}")
                except Exception as ex:
                    print(f"[PUSH] Error general: {ex}")
        except Exception as ex:
            print(f"[PUSH] Error hilo: {ex}")
    threading.Thread(target=_enviar, daemon=True).start()


@app.get("/health/push-test")
def test_push(request: Request, tipo_usuario: str = "trabajador", id_usuario: int = 0):
    """Diagnóstico de push — solo admin. Envía una notificación de prueba al usuario indicado."""
    if not trabajadores.verificar_admin(request):
        return {"error": "No autorizado"}

    import json
    # Verificar que las claves VAPID no son las de respaldo
    es_vapid_por_defecto = (VAPID_PUBLIC == "BM66qRWQGKRktcIccA8tJ3k10D6Bslu8jjQufR89ATky-v9aKXacOD9IHxaxLR9ZdOO6A7wVxudhXCrONhZoOfo")

    conn = conectar_bd()
    cur = conn.cursor(dictionary=True)
    # Suscripciones del usuario pedido (o todas si id=0)
    if id_usuario:
        cur.execute("SELECT tipo_usuario, id_usuario, endpoint, fecha_creacion FROM push_subscriptions "
                    "WHERE tipo_usuario = %s AND id_usuario = %s", (tipo_usuario, id_usuario))
    else:
        cur.execute("SELECT tipo_usuario, id_usuario, endpoint, fecha_creacion FROM push_subscriptions "
                    "ORDER BY fecha_creacion DESC LIMIT 20")
    subs = cur.fetchall()
    cur.close(); conn.close()

    if not subs:
        return {"status": "sin_suscripciones", "vapid_por_defecto": es_vapid_por_defecto,
                "detalle": "El usuario nunca aceptó notificaciones o su suscripción expiró"}

    if not id_usuario:
        return {"status": "lista", "vapid_por_defecto": es_vapid_por_defecto,
                "suscripciones": [{"tipo": s["tipo_usuario"], "id": s["id_usuario"],
                                   "endpoint_fin": s["endpoint"][-30:] if s.get("endpoint") else "",
                                   "fecha": str(s.get("fecha_creacion",""))} for s in subs]}

    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        return {"status": "error", "detalle": "pywebpush no instalado"}

    enviados = 0; errores = []
    for sub in subs:
        try:
            webpush(
                subscription_info={"endpoint": sub["endpoint"],
                                   "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}}
                if sub.get("p256dh") else {"endpoint": sub["endpoint"]},
                data=json.dumps({"title": "Prueba TalentHub", "body": "Notificación de prueba del administrador",
                                 "url": "/", "icon": "/static/icons/icon-192.png"}),
                vapid_private_key=VAPID_PRIVATE,
                vapid_claims=VAPID_CLAIMS
            )
            enviados += 1
        except Exception as ex:
            errores.append(str(ex)[:200])

    return {"status": "ok" if enviados else "error", "enviados": enviados, "errores": errores,
            "suscripciones_encontradas": len(subs), "vapid_por_defecto": es_vapid_por_defecto}



    """
    Envía una notificación push a TODOS los dispositivos suscritos de UN usuario
    concreto (cliente o trabajador). Reutilizable en cualquier evento de negocio.

    Se ejecuta en un hilo daemon para no bloquear la respuesta HTTP. Limpia
    automáticamente las suscripciones expiradas (404/410).
    """
    if not id_usuario or tipo_usuario not in ("cliente", "trabajador"):
        return

    import threading

    def _enviar():
        try:
            import json
            try:
                from pywebpush import webpush, WebPushException
            except ImportError:
                print("[PUSH] pywebpush no instalado — omitiendo push")
                return

            conn = conectar_bd()
            if not conn:
                return
            cursor = conn.cursor(dictionary=True)
            cursor.execute("""
                SELECT endpoint, p256dh, auth
                FROM push_subscriptions
                WHERE tipo_usuario = %s AND id_usuario = %s
            """, (tipo_usuario, id_usuario))
            suscripciones = cursor.fetchall()
            cursor.close(); conn.close()

            if not suscripciones:
                return

            payload = json.dumps({
                "title": titulo,
                "body":  cuerpo,
                "url":   url_destino,
                "icon":  "/static/icons/icon-192.png",
                "badge": "/static/icons/icon-192.png",
            })

            for sub in suscripciones:
                try:
                    webpush(
                        subscription_info={
                            "endpoint": sub["endpoint"],
                            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
                        },
                        data=payload,
                        vapid_private_key=VAPID_PRIVATE,
                        vapid_claims=VAPID_CLAIMS,
                    )
                except WebPushException as ex:
                    if ex.response and ex.response.status_code in (404, 410):
                        try:
                            c2 = conectar_bd(); cur2 = c2.cursor()
                            cur2.execute("DELETE FROM push_subscriptions WHERE endpoint = %s", (sub["endpoint"],))
                            c2.commit(); cur2.close(); c2.close()
                        except Exception:
                            pass
                    else:
                        print(f"[PUSH] WebPushException: {ex}")
                except Exception as ex:
                    print(f"[PUSH] Error enviando a usuario {id_usuario}: {ex}")
        except Exception as ex:
            print(f"[PUSH] Error hilo usuario: {ex}")

    threading.Thread(target=_enviar, daemon=True).start()


# ============================================
# MANEJO DE ERRORES PERSONALIZADOS
# ============================================

from fastapi.exceptions import HTTPException as FastAPIHTTPException
from starlette.requests import Request as StarletteRequest
from starlette.responses import HTMLResponse as StarletteHTML

@app.exception_handler(404)
async def not_found_handler(request: StarletteRequest, exc: FastAPIHTTPException):
    html = """<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Página no encontrada - TalentHub</title>
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.8.1/font/bootstrap-icons.css">
    <style>
        * { margin:0; padding:0; box-sizing:border-box; }
        body {
            font-family: 'Segoe UI', sans-serif;
            background: #0a0a0f;
            min-height: 100vh;
            display: flex; align-items: center; justify-content: center;
            padding: 20px;
        }
        .bg {
            position: fixed; inset: 0; pointer-events: none;
            background:
                radial-gradient(ellipse 70% 50% at 20% 20%, rgba(99,102,241,0.12) 0%, transparent 60%),
                radial-gradient(ellipse 60% 50% at 80% 80%, rgba(139,92,246,0.1) 0%, transparent 60%);
        }
        .card {
            position: relative; z-index: 1;
            background: #111118;
            border: 1px solid rgba(255,255,255,0.08);
            border-radius: 24px;
            padding: 48px 32px;
            width: 100%; max-width: 440px;
            text-align: center;
            box-shadow: 0 32px 64px rgba(0,0,0,0.5);
        }
        .error-num {
            font-size: 5rem; font-weight: 900; line-height: 1;
            background: linear-gradient(135deg, #a5b4fc, #67e8f9);
            -webkit-background-clip: text; -webkit-text-fill-color: transparent;
            margin-bottom: 8px;
        }
        .icon { font-size: 2.5rem; margin-bottom: 16px; display: block; }
        h2 { color: #f1f5f9; font-size: 1.3rem; font-weight: 700; margin-bottom: 10px; }
        p { color: #64748b; font-size: 0.9rem; line-height: 1.6; margin-bottom: 32px; }
        .btns { display: flex; flex-direction: column; gap: 10px; }
        .btn {
            padding: 14px 24px; border-radius: 12px; font-weight: 700;
            font-size: 0.9rem; text-decoration: none; display: block;
            transition: all 0.2s;
        }
        .btn-primary {
            background: linear-gradient(135deg, #4f46e5, #7c3aed);
            color: white; box-shadow: 0 4px 16px rgba(99,102,241,0.35);
        }
        .btn-primary:hover { transform: translateY(-2px); color: white; }
        .btn-secondary {
            background: rgba(255,255,255,0.04);
            border: 1px solid rgba(255,255,255,0.08);
            color: #94a3b8;
        }
        .btn-secondary:hover { background: rgba(255,255,255,0.08); color: #f1f5f9; }
    </style>
</head>
<body>
<div class="bg"></div>
<div class="card">
    <span class="icon">🔍</span>
    <div class="error-num">404</div>
    <h2>Página no encontrada</h2>
    <p>La ruta que buscas no existe o fue movida.<br>Verifica el enlace o regresa a un lugar seguro.</p>
    <div class="btns">
        <a href="/" class="btn btn-primary"><i class="bi bi-house-fill"></i> Ir al inicio</a>
        <a href="javascript:history.back()" class="btn btn-secondary">← Volver atrás</a>
    </div>
</div>
</body>
</html>"""
    return StarletteHTML(content=html, status_code=404)

@app.exception_handler(500)
async def server_error_handler(request: StarletteRequest, exc: Exception):
    html = """<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Error del servidor - TalentHub</title>
    <style>
        * { margin:0; padding:0; box-sizing:border-box; }
        body { font-family:'Segoe UI',sans-serif; background:#0a0a0f; min-height:100vh;
               display:flex; align-items:center; justify-content:center; padding:20px; }
        .card { background:#111118; border:1px solid rgba(255,255,255,0.08); border-radius:24px;
                padding:48px 32px; width:100%; max-width:440px; text-align:center;
                box-shadow:0 32px 64px rgba(0,0,0,0.5); }
        .error-num { font-size:5rem; font-weight:900; line-height:1;
                     background:linear-gradient(135deg,#fca5a5,#f87171);
                     -webkit-background-clip:text; -webkit-text-fill-color:transparent; margin-bottom:8px; }
        h2 { color:#f1f5f9; font-size:1.3rem; font-weight:700; margin-bottom:10px; }
        p { color:#64748b; font-size:0.9rem; line-height:1.6; margin-bottom:32px; }
        .btn { padding:14px 24px; border-radius:12px; font-weight:700; font-size:0.9rem;
               text-decoration:none; display:block; background:rgba(255,255,255,0.04);
               border:1px solid rgba(255,255,255,0.08); color:#94a3b8; transition:all 0.2s; }
        .btn:hover { background:rgba(255,255,255,0.08); color:#f1f5f9; }
    </style>
</head>
<body>
<div class="card">
    <div style="font-size:2.5rem;margin-bottom:16px">⚠️</div>
    <div class="error-num">500</div>
    <h2>Error interno del servidor</h2>
    <p>Algo salió mal de nuestro lado. Estamos trabajando para solucionarlo.<br>Intenta de nuevo en unos minutos.</p>
    <a href="/" class="btn">← Volver al inicio</a>
</div>
</body>
</html>"""
    return StarletteHTML(content=html, status_code=500)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
