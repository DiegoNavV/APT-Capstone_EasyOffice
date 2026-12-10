"""
Pruebas de aceptación por historia de usuario (documento "Historias de usuario — CRM Easy Office").

Cada clase corresponde a una historia y cada prueba a uno de sus criterios de aceptación, para que la
hoja "Criterios" del backlog pueda apuntar a una prueba concreta:

  HU-02  La sesión se mantiene al recargar la página.
  HU-03  Cerrar sesión desde el menú de usuario.
  HU-04  El administrador tiene todo lo del agente más lo exclusivo de su rol.
  HU-05  Las acciones del panel exigen una sesión válida.
  HU-17  El cliente consulta el estado de su trámite con un código de seguimiento.
  HU-43  Límite de intentos por IP en las páginas públicas.

Algunas reglas ya tienen pruebas más detalladas en otros archivos (test_auth.py, test_reportes.py,
test_limite_consulta_codigo.py, test_vista_previa.py); aquí se prueba cada criterio tal como lo
redacta la historia.
"""
import re
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.routing import APIRoute

from app import crud, models
from app.main import app
from app.seguridad import (
    JWT_ALGORITHM,
    JWT_SECRET_KEY,
    ahora_utc,
    crear_access_token,
    hash_refresh_token,
    limiter,
)
from tests.conftest import _PASSWORD_HASH_PRUEBA

EMAIL_AGENTE = "agente@easyoffice.cl"


# ---------------------------------------------------------------------------
# Ayudas comunes
# ---------------------------------------------------------------------------

@pytest.fixture()
def login(client, seed):
    def _login(email=EMAIL_AGENTE, password=None):
        return client.post(
            "/api/auth/login",
            json={"email": email, "password": seed["password"] if password is None else password},
        )

    return _login


def _con_cookie(client, metodo, ruta, refresh_token):
    """Llama a /api/auth/* mandando exactamente este refresh token (no el que el TestClient guardó)."""
    client.cookies.clear()
    return client.request(metodo, ruta, headers={"Cookie": f"refresh_token={refresh_token}"})


def _me(client, access_token):
    return client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def admin(db_session):
    usuario = models.Usuario(
        nombre="Admin Prueba",
        email="admin@easyoffice.cl",
        password_hash=_PASSWORD_HASH_PRUEBA,
        rol=models.Rol(nombre="administrador"),
    )
    db_session.add(usuario)
    db_session.commit()
    db_session.refresh(usuario)
    return usuario


@pytest.fixture()
def headers_admin(admin):
    return _bearer(crear_access_token(admin.id_usuario, "administrador"))


@pytest.fixture()
def tramite_nuevo(crear_solicitud, convertir, db_session):
    """Un trámite creado por el flujo real: solicitud de contacto -> convertir."""
    def _crear():
        resp = convertir(crear_solicitud()["id_solicitud"])
        assert resp.status_code == 200, resp.text
        return db_session.get(models.Tramite, resp.json()["id_tramite"])

    return _crear


@pytest.fixture()
def limite_activo():
    # La suite desactiva el límite de peticiones (ver conftest); aquí se activa y se restaura.
    limiter.reset()
    limiter.enabled = True
    yield
    limiter.enabled = False
    limiter.reset()


# ===========================================================================
# HU-02 · La sesión se mantiene al recargar la página
# Criterio: la sesión se renueva con un refresh token en cookie httpOnly; al expirar, el panel vuelve al login.
# ===========================================================================

class TestHU02SesionAlRecargar:

    def test_el_refresh_token_viaja_en_cookie_httponly(self, login):
        cookie = login().headers["set-cookie"].lower()
        assert cookie.startswith("refresh_token=")
        assert "httponly" in cookie                  # JavaScript no la puede leer
        assert "samesite=lax" in cookie
        assert "path=/api/auth" in cookie            # solo viaja a /refresh y /logout

    def test_el_access_token_no_se_guarda_en_cookie(self, login):
        resp = login()
        assert resp.json()["access_token"]
        assert "access_token" not in resp.headers["set-cookie"]

    def test_al_recargar_basta_la_cookie_para_seguir_con_la_sesion(self, client, login):
        # Al recargar, el panel pierde el access token (vivía en memoria) y solo le queda la cookie.
        cookie = login().cookies.get("refresh_token")
        resp = _con_cookie(client, "POST", "/api/auth/refresh", cookie)
        assert resp.status_code == 200
        assert _me(client, resp.json()["access_token"]).json()["email"] == EMAIL_AGENTE

    def test_varias_recargas_seguidas_mantienen_la_sesion(self, client, login):
        cookie = login().cookies.get("refresh_token")
        for _ in range(3):
            resp = _con_cookie(client, "POST", "/api/auth/refresh", cookie)
            assert resp.status_code == 200
            cookie = resp.cookies.get("refresh_token")          # cada renovación rota la cookie

    def test_access_token_vencido_responde_401(self, client, seed):
        vencido = jwt.encode(
            {"sub": str(seed["usuario"].id_usuario), "rol": "agente",
             "iat": datetime.now(timezone.utc) - timedelta(hours=3),
             "exp": datetime.now(timezone.utc) - timedelta(minutes=1)},
            JWT_SECRET_KEY, algorithm=JWT_ALGORITHM,
        )
        assert _me(client, vencido).status_code == 401

    def test_refresh_vencido_obliga_a_iniciar_sesion_de_nuevo(self, client, login, db_session):
        cookie = login().cookies.get("refresh_token")
        for registro in db_session.query(models.RefreshToken).all():
            registro.creado_en = ahora_utc() - timedelta(days=8)
            registro.expira_en = ahora_utc() - timedelta(seconds=1)
        db_session.commit()

        resp = _con_cookie(client, "POST", "/api/auth/refresh", cookie)
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Sesión inválida, inicia sesión nuevamente"


# ===========================================================================
# HU-03 · Cerrar sesión desde el menú de usuario
# Criterio: al cerrar sesión se invalida el refresh token y cualquier ruta del panel redirige al login.
# ===========================================================================

class TestHU03CerrarSesion:

    def test_cerrar_sesion_invalida_el_refresh_token_en_la_base(self, client, login, db_session):
        cookie = login().cookies.get("refresh_token")
        assert _con_cookie(client, "POST", "/api/auth/logout", cookie).status_code == 204

        registro = db_session.query(models.RefreshToken).filter_by(token_hash=hash_refresh_token(cookie)).one()
        db_session.refresh(registro)
        assert registro.revocado is True

    def test_cerrar_sesion_borra_la_cookie_del_navegador(self, client, login):
        cookie = login().cookies.get("refresh_token")
        borrado = _con_cookie(client, "POST", "/api/auth/logout", cookie).headers["set-cookie"].lower()
        assert borrado.startswith("refresh_token=")
        assert "max-age=0" in borrado
        assert "path=/api/auth" in borrado

    def test_despues_de_cerrar_sesion_no_se_puede_renovar(self, client, login):
        # Sin renovación, el panel no consigue un access token nuevo y vuelve al login.
        cookie = login().cookies.get("refresh_token")
        _con_cookie(client, "POST", "/api/auth/logout", cookie)
        assert _con_cookie(client, "POST", "/api/auth/refresh", cookie).status_code == 401

    def test_cerrar_sesion_sin_cookie_no_falla(self, client):
        client.cookies.clear()
        assert client.post("/api/auth/logout").status_code == 204

    def test_cerrar_sesion_en_un_equipo_no_cierra_la_de_otro(self, client, login):
        en_oficina = login().cookies.get("refresh_token")
        en_casa = login().cookies.get("refresh_token")
        _con_cookie(client, "POST", "/api/auth/logout", en_oficina)

        # Ojo con el orden: si alguien vuelve a usar la cookie ya cerrada, el backend lo toma como robo y
        # cierra TODAS las sesiones de la cuenta (test_auth.py::test_reusar_token_rotado_cierra_todas_las_sesiones).
        assert _con_cookie(client, "POST", "/api/auth/refresh", en_casa).status_code == 200


# ===========================================================================
# HU-04 · El administrador tiene todas las funciones del agente más las exclusivas de su rol
# Criterio: los permisos se validan en el backend; un agente que pide una vista de administrador recibe
# solo un aviso, sin datos.
# ===========================================================================

# Vistas del panel que usa el agente; el administrador debe poder usarlas todas.
VISTAS_DEL_AGENTE = [
    "/api/auth/me",
    "/api/tramites",
    "/api/tramites/resumen",
    "/api/solicitudes-contacto",
    "/api/solicitudes-contacto/novedades",
    "/api/clientes",
    "/api/empresas?q=comercial",
    "/api/sucursales",
    "/api/servicios-ofrecidos",
    "/api/opciones-contrato",
]


class TestHU04PermisosDelAdministrador:

    @pytest.mark.parametrize("ruta", VISTAS_DEL_AGENTE)
    def test_el_administrador_puede_usar_las_vistas_del_agente(self, client, headers_admin, ruta):
        assert client.get(ruta, headers=headers_admin).status_code == 200

    def test_el_administrador_puede_convertir_una_solicitud(self, client, headers_admin, crear_solicitud, admin,
                                                           db_session):
        resp = client.post(
            f"/api/solicitudes-contacto/{crear_solicitud()['id_solicitud']}/convertir", headers=headers_admin
        )
        assert resp.status_code == 200
        tramite = db_session.get(models.Tramite, resp.json()["id_tramite"])
        assert tramite.id_usuario_responsable == admin.id_usuario       # queda como responsable

    def test_el_administrador_ve_los_reportes(self, client, headers_admin, tramite_nuevo):
        tramite_nuevo()
        cuerpo = client.get("/api/tramites/reporte", headers=headers_admin).json()
        assert cuerpo["puede_ver"] is True
        assert cuerpo["total"] == 1

    def test_el_agente_que_pide_reportes_recibe_solo_el_aviso(self, client, headers_agente, tramite_nuevo):
        tramite_nuevo()                              # hay datos, pero el agente no debe verlos
        resp = client.get("/api/tramites/reporte", headers=headers_agente)
        assert resp.status_code == 200
        assert resp.json() == {
            "puede_ver": False, "total": 0, "por_estado": [], "por_servicio": [], "por_agente": [],
        }

    def test_el_agente_no_puede_generar_el_informe_pdf(self, client, headers_agente):
        resp = client.get("/api/tramites/reporte/informe", headers=headers_agente)
        assert resp.status_code == 403
        assert resp.headers["content-type"].startswith("application/json")   # un aviso, no un PDF

    def test_el_agente_no_puede_gestionar_plantillas(self, client, headers_agente):
        assert client.get("/api/plantillas", headers=headers_agente).status_code == 403
        assert client.post("/api/plantillas", headers=headers_agente).status_code == 403

    def test_el_administrador_puede_gestionar_plantillas(self, client, headers_admin):
        assert client.get("/api/plantillas", headers=headers_admin).status_code == 200

    def test_el_rol_sale_de_la_base_y_no_del_token(self, client, seed):
        # Aunque el token diga "administrador", la cuenta es de agente: el backend no se lo cree.
        token = crear_access_token(seed["usuario"].id_usuario, "administrador")
        assert client.get("/api/tramites/reporte", headers=_bearer(token)).json()["puede_ver"] is False

    def test_quitarle_el_rol_al_administrador_le_quita_el_acceso(self, client, headers_admin, admin, db_session):
        assert client.get("/api/tramites/reporte", headers=headers_admin).json()["puede_ver"] is True

        usuario = db_session.get(models.Usuario, admin.id_usuario)
        usuario.id_rol = db_session.query(models.Rol).filter_by(nombre="agente").one().id_rol
        db_session.commit()

        # Mismo token de antes: el cambio rige de inmediato, sin esperar a que el token expire.
        assert client.get("/api/tramites/reporte", headers=headers_admin).json()["puede_ver"] is False


# ===========================================================================
# HU-05 · Las acciones del panel exigen una sesión válida
# Criterio: sin token, los endpoints del panel responden 401; el endpoint de convertir solicitud está protegido.
# ===========================================================================

# Lo único que se puede usar sin sesión: el login, el formulario de contacto del sitio, las páginas del
# cliente con su código de seguimiento, el aviso de la API de firma (va firmado con HMAC) y la salud del servicio.
PUBLICOS = {
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/refresh"),
    ("POST", "/api/auth/logout"),
    ("POST", "/api/solicitudes-contacto"),
    ("POST", "/api/webhooks/firma"),
    ("GET", "/api/health"),
}
PREFIJO_PUBLICO_CLIENTE = "/api/tramites/codigo/"


def _rutas_del_panel():
    """Todas las rutas de la API que no son públicas, con sus parámetros reemplazados por 1."""
    rutas = []
    for ruta in app.routes:
        if not isinstance(ruta, APIRoute) or not ruta.path.startswith("/api/"):
            continue
        if ruta.path.startswith(PREFIJO_PUBLICO_CLIENTE):
            continue
        for metodo in sorted(ruta.methods - {"HEAD", "OPTIONS"}):
            if (metodo, ruta.path) not in PUBLICOS:
                rutas.append((metodo, re.sub(r"\{[^}]+\}", "1", ruta.path)))
    return rutas


RUTAS_DEL_PANEL = _rutas_del_panel()


class TestHU05SesionObligatoria:

    def test_la_lista_de_rutas_del_panel_no_esta_vacia(self):
        # Si se rompe la detección de rutas, las pruebas parametrizadas de abajo pasarían sin probar nada.
        assert len(RUTAS_DEL_PANEL) >= 25
        assert ("POST", "/api/solicitudes-contacto/1/convertir") in RUTAS_DEL_PANEL

    @pytest.mark.parametrize("metodo,ruta", RUTAS_DEL_PANEL)
    def test_sin_token_responde_401(self, client, metodo, ruta):
        assert client.request(metodo, ruta).status_code == 401

    @pytest.mark.parametrize("metodo,ruta", RUTAS_DEL_PANEL)
    def test_con_token_alterado_responde_401(self, client, headers_agente, metodo, ruta):
        token = headers_agente["Authorization"][:-2] + "xx"
        assert client.request(metodo, ruta, headers={"Authorization": token}).status_code == 401

    def test_convertir_sin_sesion_no_crea_el_tramite(self, client, crear_solicitud, db_session):
        solicitud = crear_solicitud()
        resp = client.post(f"/api/solicitudes-contacto/{solicitud['id_solicitud']}/convertir")

        assert resp.status_code == 401
        assert db_session.query(models.Tramite).count() == 0
        assert db_session.get(models.SolicitudContacto, solicitud["id_solicitud"]).estado != "convertida"

    def test_una_cuenta_desactivada_pierde_el_acceso_al_panel(self, client, headers_agente, seed, db_session):
        assert client.get("/api/clientes", headers=headers_agente).status_code == 200
        usuario = db_session.get(models.Usuario, seed["usuario"].id_usuario)
        usuario.activo = False
        db_session.commit()
        assert client.get("/api/clientes", headers=headers_agente).status_code == 401


# ===========================================================================
# HU-17 · El cliente consulta el estado de su trámite con un código de seguimiento
# Criterio: el código se genera con secrets y un alfabeto sin caracteres ambiguos; las consultas por código
# tienen límite por IP.
# ===========================================================================

def _consultar(client, codigo):
    return client.get(f"/api/tramites/codigo/{codigo}")


class TestHU17ConsultaPorCodigo:

    def test_el_alfabeto_no_tiene_caracteres_ambiguos(self):
        assert not set("0O1IL") & set(crud.ALFABETO_CODIGO)

    def test_el_codigo_del_tramite_usa_solo_ese_alfabeto(self, tramite_nuevo):
        codigo = tramite_nuevo().codigo_seguimiento
        assert len(codigo) == crud.LARGO_CODIGO == 8
        assert set(codigo) <= set(crud.ALFABETO_CODIGO)

    def test_el_codigo_se_genera_con_secrets(self, monkeypatch):
        # Si alguien lo cambiara por random (predecible), esta prueba falla.
        monkeypatch.setattr("app.crud.secrets.choice", lambda alfabeto: alfabeto[-1])
        assert crud._generar_codigo() == "ZZZZZZZZ"

    def test_cada_tramite_recibe_un_codigo_distinto(self, tramite_nuevo):
        codigos = {tramite_nuevo().codigo_seguimiento for _ in range(5)}
        assert len(codigos) == 5

    def test_la_consulta_muestra_el_estado_y_el_servicio(self, client, tramite_nuevo, seed):
        tramite = tramite_nuevo()
        resp = _consultar(client, tramite.codigo_seguimiento)
        assert resp.status_code == 200
        assert resp.json() == {
            "codigo_seguimiento": tramite.codigo_seguimiento,
            "nombre_servicio": seed["servicio"].nombre,
            "estado_actual": tramite.estado_actual,
            "documento_disponible": False,
        }

    def test_la_consulta_no_entrega_datos_personales(self, client, tramite_nuevo):
        texto = _consultar(client, tramite_nuevo().codigo_seguimiento).text
        for dato in ("Juan", "12345678-9", "juan@example.com", "+56912345678"):
            assert dato not in texto

    def test_la_consulta_refleja_los_cambios_de_estado(self, client, tramite_nuevo, db_session, seed):
        tramite = tramite_nuevo()
        crud.cancelar_tramite(db_session, tramite, seed["usuario"].id_usuario, "Cliente desistió.")
        assert _consultar(client, tramite.codigo_seguimiento).json()["estado_actual"] == "cancelado"

    def test_el_codigo_se_acepta_en_minusculas(self, client, tramite_nuevo):
        tramite = tramite_nuevo()
        resp = _consultar(client, tramite.codigo_seguimiento.lower())
        assert resp.status_code == 200
        assert resp.json()["codigo_seguimiento"] == tramite.codigo_seguimiento

    def test_codigo_de_largo_incorrecto_responde_400(self, client):
        assert _consultar(client, "ABC").status_code == 400

    def test_codigo_inexistente_responde_404_sin_datos(self, client, tramite_nuevo):
        tramite_nuevo()
        resp = _consultar(client, "ZZZZZZZZ")
        assert resp.status_code == 404
        assert set(resp.json()) == {"detail"}

    def test_las_consultas_por_codigo_tienen_limite_por_ip(self, client, tramite_nuevo, limite_activo):
        codigo = tramite_nuevo().codigo_seguimiento
        respuestas = [_consultar(client, codigo).status_code for _ in range(31)]
        assert respuestas[:30] == [200] * 30
        assert respuestas[30] == 429


# ===========================================================================
# HU-43 · Límite de intentos desde una misma IP en las páginas públicas
# Criterio: las consultas por código y la vista previa del borrador responden 429 al superar el límite por minuto.
# ===========================================================================

def _intentos(client, metodo, plantilla_ruta, cantidad, **kwargs):
    """Hace `cantidad` peticiones cambiando el código en cada una, como quien prueba códigos a ciegas."""
    return [
        client.request(metodo, plantilla_ruta.format(codigo=f"ABCD{n:04d}"), **kwargs).status_code
        for n in range(cantidad)
    ]


class TestHU43LimitePorIP:

    def test_consulta_de_seguimiento_30_por_minuto(self, client, limite_activo):
        respuestas = _intentos(client, "GET", "/api/tramites/codigo/{codigo}", 31)
        assert respuestas[:30] == [404] * 30 and respuestas[30] == 429

    def test_formulario_del_cliente_30_por_minuto(self, client, limite_activo):
        respuestas = _intentos(client, "GET", "/api/tramites/codigo/{codigo}/formulario", 31)
        assert respuestas[:30] == [404] * 30 and respuestas[30] == 429

    def test_descarga_del_documento_10_por_minuto(self, client, limite_activo):
        respuestas = _intentos(client, "GET", "/api/tramites/codigo/{codigo}/documento", 11)
        assert respuestas[:10] == [404] * 10 and respuestas[10] == 429

    def test_vista_previa_del_borrador_15_por_minuto(self, client, limite_activo):
        respuestas = _intentos(client, "POST", "/api/tramites/codigo/{codigo}/vista-previa", 16,
                               json={"campos": {}})
        assert respuestas[:15] == [404] * 15 and respuestas[15] == 429

    def test_al_topar_el_limite_tampoco_pasa_un_codigo_valido(self, client, tramite_nuevo, limite_activo):
        codigo = tramite_nuevo().codigo_seguimiento
        _intentos(client, "GET", "/api/tramites/codigo/{codigo}", 30)
        # El contador es por IP: quien ya probó 30 códigos queda frenado aunque acierte el 31.
        assert _consultar(client, codigo).status_code == 429

    def test_la_respuesta_429_no_revela_si_el_codigo_existe(self, client, tramite_nuevo, limite_activo):
        codigo = tramite_nuevo().codigo_seguimiento
        _intentos(client, "GET", "/api/tramites/codigo/{codigo}", 30)
        valido = _consultar(client, codigo)
        invalido = _consultar(client, "ZZZZZZZZ")
        assert valido.status_code == invalido.status_code == 429
        assert codigo not in valido.text

    def test_sin_limite_activo_las_pruebas_normales_no_se_frenan(self, client):
        # Control: el límite solo se activa en estas pruebas (la suite lo apaga en conftest).
        respuestas = _intentos(client, "GET", "/api/tramites/codigo/{codigo}", 35)
        assert set(respuestas) == {404}
