import os
import re
import sqlite3
from contextlib import contextmanager
import pandas as pd

try:
    import psycopg2
    from psycopg2 import pool as pg_pool
    from psycopg2.extras import execute_values
except Exception:
    psycopg2 = None
    pg_pool = None
    execute_values = None

try:
    import streamlit as st
except Exception:
    st = None


def _sanear_esquema(esquema: str) -> str:
    s = (esquema or "mer").strip().strip('"').strip("'")
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", s):
        return "mer"
    return s


ESQUEMA_PG = _sanear_esquema(os.getenv("MER_PG_SCHEMA", "mer"))
RUTA_SQLITE_DEFAULT = os.getenv("MER_SQLITE_PATH", "mer_historico.db")
_ESQUEMAS_INICIALIZADOS = set()


def _obtener_dsn_pg() -> str:
    url = os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL") or ""
    if not url and st is not None:
        try:
            url = st.secrets.get("DATABASE_URL") or st.secrets.get("SUPABASE_DB_URL") or ""
            if not url and "postgres" in st.secrets:
                cfg = st.secrets["postgres"]
                host = cfg.get("host", "")
                port = cfg.get("port", 6543)
                dbname = cfg.get("dbname", "postgres")
                user = cfg.get("user", "postgres")
                password = cfg.get("password", "")
                if host and user:
                    url = f"postgresql://{user}:{password}@{host}:{port}/{dbname}"
        except Exception:
            pass
    return (url or "").strip()


def es_postgres(conn) -> bool:
    if conn is None:
        return bool(_obtener_dsn_pg())
    raw = getattr(conn, "_conn", conn)
    mod = (type(raw).__module__ or "").lower()
    if "psycopg2" in mod or "postgres" in mod or "pg" in mod:
        return True
    if hasattr(raw, "get_dsn_parameters") or hasattr(raw, "info"):
        return True
    return bool(_obtener_dsn_pg())


def _convertir_placeholders(sql: str, a_pg: bool) -> str:
    if not a_pg or "?" not in sql:
        return sql
    partes = re.split(r"('(?:''|[^'])*')", sql)
    for i in range(0, len(partes), 2):
        partes[i] = partes[i].replace("?", "%s")
    return "".join(partes)


def _crear_pool_pg(dsn: str):
    if psycopg2 is None or pg_pool is None:
        raise RuntimeError("psycopg2 no está instalado para conectar a PostgreSQL/Supabase.")
    minconn = int(os.getenv("MER_PG_POOL_MIN", "1"))
    maxconn = int(os.getenv("MER_PG_POOL_MAX", "8"))
    return pg_pool.ThreadedConnectionPool(minconn, maxconn, dsn=dsn, sslmode="require")


def _obtener_pool_cacheado(dsn: str):
    if st is not None and hasattr(st, "cache_resource"):
        @st.cache_resource(show_spinner=False)
        def _cached_pool(conn_str: str):
            return _crear_pool_pg(conn_str)
        return _cached_pool(dsn)
    return _crear_pool_pg(dsn)


def _es_error_conexion_cerrada(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        isinstance(exc, psycopg2.InterfaceError if psycopg2 is not None else Exception)
        or "connection already closed" in msg
        or "closed the connection" in msg
        or "server closed the connection unexpectedly" in msg
        or "terminating connection" in msg
    )


class _ConexionPooledProxy:
    """Devuelve la conexión al pool en close() y repara conexiones cerradas de forma transparente."""

    def __init__(self, pool_obj, raw_conn, esquema: str, dsn: str = ""):
        self._pool = pool_obj
        self._conn = raw_conn
        self._esquema = esquema
        self._dsn = dsn or _obtener_dsn_pg()
        self._closed = False
        self._search_path_set = False

    def _reemplazar_conexion_rota(self):
        old = self._conn
        try:
            if old is not None and self._pool is not None:
                try:
                    self._pool.putconn(old, close=True)
                except Exception:
                    try:
                        old.close()
                    except Exception:
                        pass
        except Exception:
            pass

        nueva = None
        if self._pool is not None:
            try:
                cand = self._pool.getconn()
                if cand is not None and not getattr(cand, "closed", False):
                    nueva = cand
                elif cand is not None:
                    try:
                        self._pool.putconn(cand, close=True)
                    except Exception:
                        pass
            except Exception:
                nueva = None

        if nueva is None and self._dsn and psycopg2 is not None:
            nueva = psycopg2.connect(self._dsn, sslmode="require")

        if nueva is None:
            raise RuntimeError("No fue posible restablecer la conexión con PostgreSQL/Supabase.")

        self._conn = nueva
        self._closed = False
        self._search_path_set = False

    def _asegurar_conexion_viva(self):
        if self._conn is None or getattr(self._conn, "closed", False):
            self._reemplazar_conexion_rota()
            return
        try:
            status = getattr(self._conn, "status", None)
            if psycopg2 is not None and status is not None:
                if status not in (
                    psycopg2.extensions.STATUS_READY,
                    psycopg2.extensions.STATUS_BEGIN,
                ):
                    self._reemplazar_conexion_rota()
        except Exception:
            self._reemplazar_conexion_rota()

    def asegurar_search_path(self, forzar: bool = False):
        self._asegurar_conexion_viva()
        if self._search_path_set and not forzar:
            return
        try:
            cur = self._conn.cursor()
            try:
                cur.execute(f'SET search_path TO "{self._esquema}", public;')
                self._conn.commit()
                self._search_path_set = True
            finally:
                cur.close()
        except Exception as exc:
            if _es_error_conexion_cerrada(exc):
                self._reemplazar_conexion_rota()
                cur = self._conn.cursor()
                try:
                    cur.execute(f'SET search_path TO "{self._esquema}", public;')
                    self._conn.commit()
                    self._search_path_set = True
                finally:
                    cur.close()
            else:
                try:
                    self._conn.rollback()
                except Exception:
                    pass

    def cursor(self, *args, **kwargs):
        self._asegurar_conexion_viva()
        try:
            return self._conn.cursor(*args, **kwargs)
        except Exception as exc:
            if _es_error_conexion_cerrada(exc):
                self._reemplazar_conexion_rota()
                self.asegurar_search_path(forzar=True)
                return self._conn.cursor(*args, **kwargs)
            raise

    def commit(self):
        if self._conn is None or getattr(self._conn, "closed", False):
            return
        try:
            return self._conn.commit()
        except Exception as exc:
            if _es_error_conexion_cerrada(exc):
                self._reemplazar_conexion_rota()
                return
            raise

    def rollback(self):
        if self._conn is None or getattr(self._conn, "closed", False):
            return
        try:
            return self._conn.rollback()
        except Exception as exc:
            if _es_error_conexion_cerrada(exc):
                self._reemplazar_conexion_rota()
                return
            raise

    def close(self):
        if self._closed:
            return
        self._closed = True
        raw = self._conn
        if raw is None:
            return
        try:
            if getattr(raw, "closed", False):
                if self._pool is not None:
                    self._pool.putconn(raw, close=True)
            else:
                try:
                    raw.rollback()
                except Exception:
                    pass
                if self._pool is not None:
                    self._pool.putconn(raw)
                else:
                    raw.close()
        except Exception:
            try:
                raw.close()
            except Exception:
                pass

    def __getattr__(self, name):
        self._asegurar_conexion_viva()
        return getattr(self._conn, name)


def obtener_conexion():
    dsn = _obtener_dsn_pg()
    if dsn:
        pool_obj = _obtener_pool_cacheado(dsn)
        raw_conn = pool_obj.getconn()
        if raw_conn is None or getattr(raw_conn, "closed", False):
            if raw_conn is not None:
                try:
                    pool_obj.putconn(raw_conn, close=True)
                except Exception:
                    pass
            raw_conn = pool_obj.getconn()
        proxy = _ConexionPooledProxy(pool_obj, raw_conn, ESQUEMA_PG, dsn=dsn)
        proxy.asegurar_search_path()
        return proxy

    conn = sqlite3.connect(RUTA_SQLITE_DEFAULT, timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


@contextmanager
def conexion_mer():
    conn = obtener_conexion()
    try:
        yield conn
    finally:
        conn.close()


def ejecutar_sql(cur_o_conn, sql: str, params=None):
    es_conn = hasattr(cur_o_conn, "cursor")
    conn = cur_o_conn if es_conn else None
    cur = cur_o_conn.cursor() if es_conn else cur_o_conn
    a_pg = es_postgres(conn) if conn is not None else ("psycopg2" in type(cur).__module__ or bool(_obtener_dsn_pg()))
    query = _convertir_placeholders(sql, a_pg)
    if params:
        cur.execute(query, params)
    else:
        cur.execute(query)
    if es_conn:
        conn.commit()
        cur.close()
    return cur


def ejecutar_consulta_df(sql: str, conn, params=None) -> pd.DataFrame:
    a_pg = es_postgres(conn)
    query = _convertir_placeholders(sql, a_pg)
    cur = conn.cursor()
    try:
        if params:
            cur.execute(query, params)
        else:
            cur.execute(query)
        cols = [desc[0] for desc in cur.description] if cur.description else []
        rows = cur.fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception:
        if a_pg:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        cur.close()


def insertar_lote(conn, tabla: str, columnas: list, filas: list, page_size: int = 2000, on_conflict_do_nothing: bool = False):
    if not filas:
        return 0
    a_pg = es_postgres(conn)
    tabla_cal = f'"{ESQUEMA_PG}".{tabla}' if (a_pg and "." not in tabla) else tabla
    cols_sql = ", ".join(columnas)

    cur = conn.cursor()
    try:
        if a_pg and execute_values is not None:
            if hasattr(conn, "asegurar_search_path"):
                conn.asegurar_search_path()
            else:
                cur.execute(f'SET search_path TO "{ESQUEMA_PG}", public;')
            conflict_sql = " ON CONFLICT DO NOTHING" if on_conflict_do_nothing else ""
            template = "(" + ", ".join(["%s"] * len(columnas)) + ")"
            query = f"INSERT INTO {tabla_cal} ({cols_sql}) VALUES %s{conflict_sql}"
            execute_values(cur, query, filas, template=template, page_size=page_size)
        else:
            verb = "INSERT OR IGNORE INTO" if (not a_pg and on_conflict_do_nothing) else "INSERT INTO"
            placeholders = ", ".join(["?" if not a_pg else "%s"] * len(columnas))
            query = f"{verb} {tabla_cal} ({cols_sql}) VALUES ({placeholders})"
            for i in range(0, len(filas), page_size):
                cur.executemany(query, filas[i : i + page_size])
        conn.commit()
        return len(filas)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cur.close()


def inicializar_esquema_completo(conn, forzar: bool = False):
    a_pg = es_postgres(conn)
    clave = ("pg", ESQUEMA_PG) if a_pg else ("sqlite", RUTA_SQLITE_DEFAULT)
    if not forzar and clave in _ESQUEMAS_INICIALIZADOS:
        return

    cur = conn.cursor()
    try:
        if a_pg:
            try:
                cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{ESQUEMA_PG}";')
                cur.execute(f'SET search_path TO "{ESQUEMA_PG}", public;')
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                cur.execute(f'SET search_path TO "{ESQUEMA_PG}", public;')

            ddl_pg = [
                f"""
                CREATE TABLE IF NOT EXISTS "{ESQUEMA_PG}".dim_archivos_cargados (
                    fecha_operacion TEXT,
                    codigo_osom TEXT,
                    pais TEXT,
                    nombre_osom TEXT,
                    archivo_origen TEXT,
                    timestamp_version TEXT,
                    fecha_carga TEXT,
                    fecha_publicacion_eor TEXT,
                    hash_archivo TEXT PRIMARY KEY
                );
                """,
                f"""
                CREATE TABLE IF NOT EXISTS "{ESQUEMA_PG}".dim_catalogo_agentes (
                    codigo_agente TEXT PRIMARY KEY,
                    nombre_agente TEXT,
                    pais TEXT
                );
                """,
                f"""
                CREATE TABLE IF NOT EXISTS "{ESQUEMA_PG}".dim_precios_ofertas_horarios (
                    id SERIAL PRIMARY KEY,
                    fecha_operacion TEXT,
                    fecha_hora TEXT,
                    codigo_nodo TEXT,
                    codigo_agente TEXT,
                    punto_medida TEXT,
                    tipo_transaccion TEXT,
                    precio_ofertado DOUBLE PRECISION
                );
                """,
                f"""
                CREATE TABLE IF NOT EXISTS "{ESQUEMA_PG}".fact_precios_exante (
                    id SERIAL PRIMARY KEY,
                    fecha_operacion TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    codigo_nodo TEXT NOT NULL,
                    precio_exante_usd DOUBLE PRECISION
                );
                """,
                f"""
                CREATE TABLE IF NOT EXISTS "{ESQUEMA_PG}".fact_oportunidad_top (
                    id SERIAL PRIMARY KEY,
                    fecha_operacion TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    pais TEXT,
                    codigo_nodo TEXT,
                    codigo_agente TEXT,
                    punto_medida TEXT,
                    tipo_transaccion TEXT,
                    mw_requerida DOUBLE PRECISION,
                    mw_declarada DOUBLE PRECISION,
                    precio_exante DOUBLE PRECISION,
                    mw_predespachados DOUBLE PRECISION
                );
                """,
                f"""
                CREATE TABLE IF NOT EXISTS "{ESQUEMA_PG}".fact_contratos_tcp (
                    id SERIAL PRIMARY KEY,
                    fecha_operacion TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    pais TEXT,
                    codigo_nodo TEXT,
                    codigo_agente TEXT,
                    punto_medida TEXT,
                    codigo_contrato TEXT,
                    tipo_contrato TEXT,
                    agente_contraparte TEXT,
                    tipo_transaccion TEXT,
                    mw_requerida DOUBLE PRECISION,
                    mw_declarada DOUBLE PRECISION,
                    precio_exante DOUBLE PRECISION,
                    mw_predespachados DOUBLE PRECISION,
                    tipo_oferta TEXT DEFAULT '',
                    punto_medida_contraparte TEXT DEFAULT ''
                );
                """,
                f'ALTER TABLE IF EXISTS "{ESQUEMA_PG}".dim_precios_ofertas_horarios ADD COLUMN IF NOT EXISTS codigo_nodo TEXT;',
                f'ALTER TABLE IF EXISTS "{ESQUEMA_PG}".fact_precios_exante ADD COLUMN IF NOT EXISTS codigo_nodo TEXT;',
                f'CREATE INDEX IF NOT EXISTS idx_dim_archivos_fecha ON "{ESQUEMA_PG}".dim_archivos_cargados (fecha_operacion);',
                f'CREATE INDEX IF NOT EXISTS idx_ofertas_fecha_nodo ON "{ESQUEMA_PG}".dim_precios_ofertas_horarios (fecha_operacion, codigo_nodo);',
                f'CREATE INDEX IF NOT EXISTS idx_exante_fecha_nodo ON "{ESQUEMA_PG}".fact_precios_exante (fecha_operacion, codigo_nodo);',
                f'CREATE INDEX IF NOT EXISTS idx_top_fecha_agente ON "{ESQUEMA_PG}".fact_oportunidad_top (fecha_operacion, codigo_agente);',
                f'CREATE INDEX IF NOT EXISTS idx_tcp_fecha_agente ON "{ESQUEMA_PG}".fact_contratos_tcp (fecha_operacion, codigo_agente);',
            ]
            for stmt in ddl_pg:
                try:
                    cur.execute(stmt)
                except Exception as exc:
                    print(f"[AVISO DDL PG] {exc}")
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    cur.execute(f'SET search_path TO "{ESQUEMA_PG}", public;')
        else:
            ddl_sqlite = [
                """
                CREATE TABLE IF NOT EXISTS dim_archivos_cargados (
                    fecha_operacion TEXT,
                    codigo_osom TEXT,
                    pais TEXT,
                    nombre_osom TEXT,
                    archivo_origen TEXT,
                    timestamp_version TEXT,
                    fecha_carga TEXT,
                    fecha_publicacion_eor TEXT,
                    hash_archivo TEXT PRIMARY KEY
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS dim_catalogo_agentes (
                    codigo_agente TEXT PRIMARY KEY,
                    nombre_agente TEXT,
                    pais TEXT
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS dim_precios_ofertas_horarios (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fecha_operacion TEXT,
                    fecha_hora TEXT,
                    codigo_nodo TEXT,
                    codigo_agente TEXT,
                    punto_medida TEXT,
                    tipo_transaccion TEXT,
                    precio_ofertado REAL
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS fact_precios_exante (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fecha_operacion TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    codigo_nodo TEXT NOT NULL,
                    precio_exante_usd REAL
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS fact_oportunidad_top (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fecha_operacion TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    pais TEXT,
                    codigo_nodo TEXT,
                    codigo_agente TEXT,
                    punto_medida TEXT,
                    tipo_transaccion TEXT,
                    mw_requerida REAL,
                    mw_declarada REAL,
                    precio_exante REAL,
                    mw_predespachados REAL
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS fact_contratos_tcp (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fecha_operacion TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    pais TEXT,
                    codigo_nodo TEXT,
                    codigo_agente TEXT,
                    punto_medida TEXT,
                    codigo_contrato TEXT,
                    tipo_contrato TEXT,
                    agente_contraparte TEXT,
                    tipo_transaccion TEXT,
                    mw_requerida REAL,
                    mw_declarada REAL,
                    precio_exante REAL,
                    mw_predespachados REAL,
                    tipo_oferta TEXT DEFAULT '',
                    punto_medida_contraparte TEXT DEFAULT ''
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_dim_archivos_fecha ON dim_archivos_cargados (fecha_operacion);",
                "CREATE INDEX IF NOT EXISTS idx_ofertas_fecha_nodo ON dim_precios_ofertas_horarios (fecha_operacion, codigo_nodo);",
                "CREATE INDEX IF NOT EXISTS idx_exante_fecha_nodo ON fact_precios_exante (fecha_operacion, codigo_nodo);",
                "CREATE INDEX IF NOT EXISTS idx_top_fecha_agente ON fact_oportunidad_top (fecha_operacion, codigo_agente);",
                "CREATE INDEX IF NOT EXISTS idx_tcp_fecha_agente ON fact_contratos_tcp (fecha_operacion, codigo_agente);",
            ]
            for stmt in ddl_sqlite:
                cur.execute(stmt)
        conn.commit()
        _ESQUEMAS_INICIALIZADOS.add(clave)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cur.close()
