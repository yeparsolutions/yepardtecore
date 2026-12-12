# app/api/public/router.py
# ══════════════════════════════════════════════════════════════
# API Pública para Desarrolladores — Opción A
# Autenticación: API Key en header X-API-Key
# Prefix: /api
# ══════════════════════════════════════════════════════════════

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header, UploadFile, File, Form, Request
from fastapi.responses import Response
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.db.base import get_db
from app.models.emisor import Emisor
from app.models.caf import CAF
from app.models.dte import DTE
from app.services.dte_service import DTEService
from app.services.sii_sender import SIISender
from app.models.certificado import Certificado
from app.core.security import _check_rate_limit, RATE_LIMITS
from lxml import etree as _etree_safe
import logging
logger = logging.getLogger("yepardtecore.api")

router = APIRouter(prefix="/api", tags=["API Desarrolladores"])


def _fix_mojibake(texto):
    """
    Repara texto doble-codificado (mojibake). Cuando bytes UTF-8 se leen como
    Latin-1 en algún punto del transporte, "ó" (UTF-8: C3 B3) aparece como
    "Ã³" (dos caracteres). Esto re-codifica a Latin-1 y decodifica como UTF-8,
    recuperando el carácter original. Se aplica en la ENTRADA, antes de
    construir cualquier XML o TED, para que el texto correcto fluya a todo.
    Analogía: deshace una mala traducción de ida y vuelta y recupera la
    palabra original.
    """
    if not isinstance(texto, str):
        return texto
    if 'Ã' not in texto and 'Â' not in texto:
        return texto  # sin señales de doble-codificación
    try:
        return texto.encode('latin-1').decode('utf-8')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return texto  # si no se puede reparar limpiamente, dejar como está


def _safe_fromstring(xml_bytes):
    """
    Parsea XML con entidades externas y DTD deshabilitadas → previene XXE
    (lectura de archivos del servidor vía <!ENTITY ... SYSTEM "file://...">).
    Se crea un parser por llamada porque los parsers de lxml no son seguros
    para uso concurrente compartido.
    """
    parser = _etree_safe.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
    )
    return _etree_safe.fromstring(xml_bytes, parser)


async def get_emisor_by_api_key(
    request: Request,
    x_api_key: str = Header(..., description="API Key del desarrollador"),
    db: AsyncSession = Depends(get_db),
) -> Emisor:
    emisor = (await db.execute(
        select(Emisor).where(
            Emisor.api_key == x_api_key,
            Emisor.activo  == True,
        )
    )).scalar_one_or_none()
    if not emisor:
        logger.warning(
            f"[AUTH] API Key inválida: {x_api_key[:12]}... desde "
            f"{request.client.host if request.client else 'unknown'}"
        )
        raise HTTPException(401, "API Key inválida o inactiva")

    # Expiración de la API key (si el modelo la define)
    if getattr(emisor, "api_key_expires_at", None):
        if datetime.now(timezone.utc) > emisor.api_key_expires_at:
            raise HTTPException(403, "API Key expirada. Genera una nueva desde el portal.")

    # Rate limiting por API key (ventana deslizante en memoria, definido en security.py)
    _check_rate_limit(x_api_key, RATE_LIMITS["default"])

    return emisor


def _requiere_plan_para_produccion(emisor, ambiente_resuelto):
    """
    Candado de trial: PRODUCCIÓN solo para cuentas con plan pagado y vigente.
    Durante el trial (o si la suscripción venció) solo se permite certificación;
    para emitir en producción hay que elegir y pagar un plan.
    """
    if (ambiente_resuelto or "").lower() != "produccion":
        return
    fin = getattr(emisor, "suscripcion_fin", None)
    if fin is not None and getattr(fin, "tzinfo", None) is None:
        fin = fin.replace(tzinfo=timezone.utc)
    pagado_vigente = (getattr(emisor, "estado_pago", None) == "pagado"
                      and fin is not None and fin > datetime.now(timezone.utc))
    if not pagado_vigente:
        raise HTTPException(status_code=403, detail={
            "mensaje": "Tu cuenta está en período de prueba (solo certificación). "
                       "Elige un plan para habilitar la emisión en producción.",
            "tipo": "requiere_plan",
        })


@router.get("/health")
async def health():
    # Verificar en vivo qué fixes están realmente cargados en este deploy.
    # Esto permite confirmar desde el navegador si el código nuevo está activo
    # sin tener que generar un set completo. Si un check da False, ese archivo
    # no se desplegó.
    checks = {}
    try:
        # Fix de codificación: ¿xml_builder tiene la reparación de mojibake?
        from app.services import xml_builder as _xb
        checks["fix_mojibake_builder"] = hasattr(_xb, "_reparar_mojibake")
        # Prueba real: reparar "CajÃ³n" debe dar "Cajón"
        if checks["fix_mojibake_builder"]:
            prueba = _xb._reparar_mojibake("Caj\u00c3\u00b3n")
            checks["mojibake_funciona"] = (prueba == "Caj\u00f3n")
    except Exception as ex:
        checks["fix_mojibake_builder"] = f"error: {ex}"
    try:
        # Fix de folios por tipo: ¿el modelo acepta cafs_por_tipo?
        checks["fix_cafs_por_tipo"] = "cafs_por_tipo" in GenerarSetInput.model_fields
    except Exception as ex:
        checks["fix_cafs_por_tipo"] = f"error: {ex}"
    try:
        # Verificación DEFINITIVA: leer el código fuente REAL de generar_set
        # que está corriendo y confirmar si tiene los logs de diagnóstico.
        # Si esto da False, el generar_set desplegado es código VIEJO aunque
        # el resto del archivo (este /health) sea nuevo — significa que el
        # archivo subido a GitHub quedó a medias o Railway mezcló versiones.
        import inspect
        fuente = inspect.getsource(generar_set)
        checks["generar_set_tiene_log_encoding"] = "[SET][ENCODING]" in fuente
        checks["generar_set_tiene_log_bytes"] = "[SET][BYTES]" in fuente
        # Confirmar que el fix de CodRef está desplegado (corrige texto → monto 0,
        # anula → replica ítems). Si esto es False, el deploy quedó a medias.
        checks["fix_codref_texto_monto0"] = 'CodRef=2 (texto) → monto 0' in fuente
        checks["fix_codref_anula_replica"] = 'CodRef=1 (anula) →' in fuente
        checks["fix_anula_monto_directo"] = 'anula doc ' in fuente
        # Hash corto del código para identificar la versión exacta
        import hashlib
        checks["generar_set_hash"] = hashlib.md5(fuente.encode()).hexdigest()[:8]
    except Exception as ex:
        checks["generar_set_check"] = f"error: {ex}"
    # Verificar el fix del LIBRO DE COMPRAS (archivo separado): las NC deben ser
    # tipo 60 y la entrega gratuita código 4. Si esto da False, ese archivo no
    # se subió con el fix.
    try:
        from app.api.v1.endpoints import certificacion_libro_compras as _clc
        import inspect as _insp
        src_compras = _insp.getsource(_clc)
        checks["fix_compras_nc_tipo60"] = '"tipo": 60, "folio": 451' in src_compras
        checks["fix_compras_iva_norec_cod4"] = '"cod_iva_no_rec": 4' in src_compras
        # El doc 60 inventado tenía neto 5000; si ya no está, el fix se aplicó.
        # (Las NC reales del set son 2807 y 6396, nunca 5000.)
        checks["fix_compras_sin_doc60_inventado"] = '"neto": 5000' not in src_compras
        checks["fix_compras_periodo_del_set"] = 'periodo = fecha_doc[:7]' in src_compras
        checks["fix_compras_t46_mntiva"] = 'MntIVA = MntNeto*TasaImp SIEMPRE' in src_compras
        checks["fix_compras_t46_total_bruto"] = 'total BRUTO del documento' in src_compras
        # Verificar que la función _construir_libro_xml sea REALMENTE importable
        # (no solo que el texto esté en el archivo). Si el archivo se subió con un
        # error de indentación, el texto está pero la función no se puede importar.
        checks["fix_compras_funcion_importable"] = hasattr(_clc, "_construir_libro_xml")
    except Exception as ex:
        checks["fix_compras_check"] = f"error: {ex}"
    # ⚠ Verificar el fix del LIBRO DE COMPRAS en ESTE MISMO archivo (router.py):
    # generar_libro_compras_publico() arma su PROPIA copia de "docs_override"
    # cuando el frontend manda documentos_json (flujo real de producción, vía
    # Certificacion.jsx). El chequeo de arriba (fix_compras_*) solo mira
    # certificacion_libro_compras.py — un archivo distinto que NO es el que
    # se ejecuta en este flujo.
    #
    # NOTA (2026-07-06, revisión de set SRH #3): este chequeo verificaba
    # antes que MntIVA NUNCA fuera 0 para iva_ret_total. Esa regla quedó en
    # duda: dos intentos con MntIVA=Neto×19% (probando <OtrosImp> y luego
    # <IVARetTotal>) recibieron el MISMO reparo del set de certificación
    # ("No Informa Adecuadamente IVA Retenido Total"), así que ahora
    # probamos MntIVA=0 de nuevo. Cambiamos el chequeo para verificar lo
    # que SÍ sigue confirmado: que <IVARetTotal> existe y que MntTotal=Neto
    # (sin sumar el IVA) — eso es lo que no debe volver a romperse.
    try:
        import sys as _sys
        import inspect as _insp3
        src_router = _insp3.getsource(_sys.modules[__name__])
        # Aislar solo el bloque de la rama iva_ret_total (entre su "elif" y
        # el siguiente "else:") para no depender de espacios/indentación
        # exactos, y para no confundirlo con las otras ramas (iva_uso_comun,
        # iva_no_rec) que sí llevan "iva": 0 correctamente.
        # rfind (no find): la ÚLTIMA ocurrencia es la rama real del código;
        # la primera es el propio texto de este chequeo, que si usáramos
        # find() se encontraría a sí mismo y daría un falso negativo.
        _ini = src_router.rfind('elif te == "iva_ret_total":')
        _fin = src_router.find("else:", _ini) if _ini != -1 else -1
        _bloque_ret_total = src_router[_ini:_fin] if _ini != -1 and _fin != -1 else ""
        checks["fix_router_t46_tiene_ivarettotal"] = '"iva_ret_total": _iva(neto)' in _bloque_ret_total
        checks["fix_router_t46_total_es_neto"]     = '"total": neto + exe,' in _bloque_ret_total
    except Exception as ex:
        checks["fix_router_t46_check"] = f"error: {ex}"
    # Verificar el fix del token de BOLETAS: enviar_sobre debe elegir el token
    # de boletas (api.sii.cl) cuando el sobre es EnvioBOLETA, no el token DTE.
    try:
        import inspect as _insp2
        from app.services import sii_sender as _ss
        src_sender = _insp2.getsource(_ss)
        checks["fix_boleta_token_correcto"] = 'obtener_token_boleta_cached' in src_sender
    except Exception as ex:
        checks["fix_boleta_check"] = f"error: {ex}"
    return {"ok": True, "servicio": "YeparDTEcore", "version": "2.1",
            "fixes": checks,
            "docs": "https://app.yepardtecore.cl/api/docs"}


class ReceptorInput(BaseModel):
    rut:       Optional[str] = "66666666-6"
    nombre:    Optional[str] = "Consumidor Final"
    giro:      Optional[str] = ""
    direccion: Optional[str] = ""
    comuna:    Optional[str] = ""
    ciudad:    Optional[str] = ""
    email:     Optional[str] = None

class ItemInput(BaseModel):
    nombre:   str
    cantidad: float = 1
    precio:   float
    exento:   bool = False

class EmitirInput(BaseModel):
    tipo:        int
    receptor:    ReceptorInput
    items:       list[ItemInput]
    exento:      bool = False
    fecha:       Optional[str] = None
    auto_enviar: bool = True
    referencia:  Optional[dict] = None


@router.post("/emitir")
async def emitir_dte(
    datos:  EmitirInput,
    emisor: Emisor = Depends(get_emisor_by_api_key),
    db:     AsyncSession = Depends(get_db),
):
    tipos_validos = {33, 34, 39, 41, 52, 56, 61}
    if datos.tipo not in tipos_validos:
        raise HTTPException(422, f"Tipo DTE no válido: {datos.tipo}")

    _requiere_plan_para_produccion(emisor, emisor.ambiente or "certificacion")

    fecha = datos.fecha or _hoy_chile()
    datos_dte = {
        "tipo_dte":      datos.tipo,
        "fecha_emision": fecha,
        "receptor": {
            "rut":          datos.receptor.rut or "66666666-6",
            "razon_social": datos.receptor.nombre or "Consumidor Final",
            "giro":         datos.receptor.giro or "",
            "direccion":    datos.receptor.direccion or "",
            "comuna":       datos.receptor.comuna or "",
            "ciudad":       datos.receptor.ciudad or "",
            "correo":       datos.receptor.email or "",
        },
        "items": [
            {"nombre": it.nombre, "cantidad": it.cantidad,
             "precio_unitario": it.precio, "exento": it.exento or datos.exento}
            for it in datos.items
        ],
        "referencias": [datos.referencia] if datos.referencia else [],
    }

    try:
        svc = DTEService(db=db)
        resultado = await svc.emitir(emisor_id=emisor.id, datos=datos_dte,
                                     auto_enviar=datos.auto_enviar)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"Error emitiendo DTE: {e}")

    doc = resultado.get("dte", {})
    tipo_label = {33:"Factura Electrónica", 34:"Factura Exenta", 39:"Boleta Electrónica",
                  41:"Boleta Exenta", 52:"Guía de Despacho", 56:"Nota de Débito", 61:"Nota de Crédito"}
    return {
        "ok": True, "tipo": tipo_label.get(datos.tipo, str(datos.tipo)),
        "folio": doc.get("folio"), "folio_fmt": doc.get("folio_fmt"),
        "monto_total": doc.get("monto_total"), "estado": doc.get("estado"),
        "track_id": doc.get("track_id"), "fecha": fecha,
        "receptor": datos.receptor.nombre, "xml_firmado": doc.get("xml_firmado"),
        "ambiente": emisor.ambiente or "certificacion",
    }


@router.get("/estado/{track_id}")
async def estado_envio(
    track_id:   str,
    rut_emisor: Optional[str] = None,   # RUT de la EMPRESA emisora del DTE (cliente de YeparDTE)
    tipo:       Optional[int] = None,   # tipo de DTE: 39/41 → ventanilla boletas; resto → QueryEstUp
    ambiente:   Optional[str] = None,   # "certificacion" | "produccion" — si no viene, usa el del emisor API
    emisor:     Emisor = Depends(get_emisor_by_api_key),
    db:         AsyncSession = Depends(get_db),
):
    """
    Consulta al SII el estado de un envío por su track_id.

    Analogía: el track_id es el número de seguimiento de una carta
    certificada — el SII nunca avisa solo, hay que ir a la ventanilla
    a preguntar. Este endpoint ES esa visita.

    Autenticación al SII: usa el certificado del emisor dueño de la
    API Key (Yepar Solutions, que tiene el e-Sign registrado en el SII),
    NO el certificado de la empresa cliente — exactamente el mismo
    principio que /v1/enviar-sobre/directo.
    """
    from app.services.sii_status import SIIStatusChecker, TIPOS_BOLETA
    from app.services.sii_auth import (
        obtener_token_cached, obtener_token_boleta_cached,
    )

    # Sanitizar entradas: espacios colados al copiar/pegar y RUT con puntos
    track_id = str(track_id).strip()
    if rut_emisor:
        rut_emisor = _norm_rut(rut_emisor)

    # ── Certificado de autenticación (el de Yepar, registrado en SII) ────────
    cert = (await db.execute(
        select(Certificado).where(Certificado.emisor_id == emisor.id,
                                   Certificado.activo == True).limit(1)
    )).scalar_one_or_none()
    if not cert:
        raise HTTPException(400, "No hay certificado configurado")

    # Preferir el certificado e-Sign de autenticación; si no existe, el de firma
    auth_p12 = bytes(cert.certificado_auth_p12) if cert.certificado_auth_p12 \
               else bytes(cert.certificado_p12)
    auth_pwd = cert.certificado_auth_password if cert.certificado_auth_p12 \
               else cert.certificado_password

    ambiente_q = ambiente or emisor.ambiente or "certificacion"
    rut_query  = rut_emisor or emisor.rut

    # ── ¿Ventanilla boletas o ventanilla DTE? ─────────────────────────────────
    # Detector principal: el tipo. De respaldo: los track_id de boleta
    # tienen 15 dígitos; los de DTE clásico, 10.
    es_boleta = (tipo in TIPOS_BOLETA) if tipo is not None \
                else len(str(track_id).strip()) >= 15

    checker = SIIStatusChecker(ambiente=ambiente_q)

    try:
        if es_boleta:
            # Token de boletas — reutiliza el persistido en BD si maullin2
            # no es alcanzable directamente desde el servidor
            token = await obtener_token_boleta_cached(
                auth_p12, auth_pwd, ambiente_q,
                db=db, emisor_id=emisor.id,
            )
            resultado = await checker.consultar_envio_boleta(
                rut_emisor=rut_query, track_id=track_id, token_boleta=token,
            )
        else:
            # Token DTE estándar (maullin/palena)
            token = await obtener_token_cached(auth_p12, auth_pwd, ambiente_q)
            resultado = await checker.consultar_envio_dte(
                rut_emisor=rut_query, track_id=track_id, token=token,
            )
    except Exception as e:
        logger.error(f"[ESTADO] Error consultando SII track={track_id}: {e}",
                     exc_info=True)
        raise HTTPException(500, f"Error consultando SII: {e}")

    return {
        "track_id":   track_id,
        "rut_emisor": rut_query,
        "ambiente":   ambiente_q,
        "es_boleta":  es_boleta,
        "estado":     resultado.get("estado"),
        "codigo_sii": resultado.get("codigo_sii"),
        "glosa":      resultado.get("glosa"),
        "informados": resultado.get("informados"),
        "aceptados":  resultado.get("aceptados"),
        "rechazados": resultado.get("rechazados"),
        "reparos":    resultado.get("reparos"),
        "detalle":    resultado.get("detalle"),
        # Cuerpo crudo del SII solo cuando algo falla — diagnóstico a la vista
        "raw":        resultado.get("raw") if resultado.get("estado") in ("ERROR", "DESCONOCIDO") else None,
    }


@router.get("/folios")
async def folios_disponibles(
    emisor: Emisor = Depends(get_emisor_by_api_key),
    db:     AsyncSession = Depends(get_db),
):
    cafs = (await db.execute(
        select(CAF).where(CAF.emisor_id == emisor.id, CAF.activo == True)
        .order_by(CAF.tipo_dte.asc())
    )).scalars().all()
    tipo_label = {33:"Factura", 34:"F.Exenta", 39:"Boleta",
                  41:"B.Exenta", 52:"Guía", 56:"N.Débito", 61:"N.Crédito"}
    return {
        "folios": [
            {"tipo": c.tipo_dte, "descripcion": tipo_label.get(c.tipo_dte, str(c.tipo_dte)),
             "desde": c.folio_desde, "hasta": c.folio_hasta,
             "actual": c.folio_actual, "disponibles": max(0, c.folio_hasta - c.folio_actual + 1)}
            for c in cafs
        ]
    }


# ══════════════════════════════════════════════════════════════
# STATELESS — FIRMAR Y ENVIAR
# El cliente trae su propio certificado (.p12) y CAF (XML).
# YeparDTEcore firma y envía al SII sin guardar nada en BD.
# ══════════════════════════════════════════════════════════════

import base64 as _b64
from datetime import date as _date

class EmisorStateless(BaseModel):
    rut:            str
    razon_social:   str
    giro:           str
    direccion:      str = ""
    comuna:         str = ""
    ciudad:         str = ""
    acteco:         str = ""
    telefono:       str = ""
    correo:         str = ""
    nro_resolucion: str = "0"
    fch_resolucion: str = "2000-01-01"
    # Código de sucursal asignado por el SII (Formulario 3239). Vacío por
    # defecto: si no viene, el DTE sale igual que hoy (casa matriz).
    cdg_sii_sucur:  str = ""

class ReceptorStateless(BaseModel):
    rut:       str = "66666666-6"
    nombre:    str = "Consumidor Final"
    giro:      Optional[str] = ""
    direccion: Optional[str] = ""
    comuna:    Optional[str] = ""
    ciudad:    Optional[str] = ""
    email:     Optional[str] = None

class ItemStateless(BaseModel):
    nombre:    str
    cantidad:  float = 1
    precio:    float
    exento:    bool = False
    descuento: float = 0
    unidad:    Optional[str] = None
    codigo:    Optional[str] = ""

class ReferenciaStateless(BaseModel):
    tipo_doc_ref: int = 801   # 801=SET, 33=Factura, 61=NC, etc
    folio_ref:    str = ""
    fecha_ref:    str = ""
    razon:        Optional[str] = None
    razon_ref:    Optional[str] = None
    cod_ref:      Optional[int] = None

class TransporteStateless(BaseModel):
    """
    <Transporte> — Resolución Exenta SII N°144 (23-oct-2026, vigente desde
    01-11-2026; reemplaza a la N°154, derogada por esta misma resolución).
    Obligatorio para Guía de Despacho (tipo 52) — ver _validar_transporte_144.
    """
    patente:        str = ""
    patente_carro:  Optional[str] = ""   # opcional — solo si hay carro/acoplado
    rut_trans:      str = ""             # opcional — si viene vacío, el emisor se completa a sí mismo (ver emision_core.py en yepardte-backend)
    rut_chofer:     str = ""
    nombre_chofer:  str = ""
    dir_dest:       str = ""
    cmna_dest:      str = ""
    ciudad_dest:    Optional[str] = ""   # opcional
    fch_salida:     str = ""             # YYYY-MM-DD
    hra_salida:     str = ""             # HH:MM o HH:MM:SS — OPCIONAL (Res. N°144, resolutivo 7°: "la información de hora de salida es opcional")
    fch_llegada:    str = ""             # YYYY-MM-DD


def _validar_transporte_144(transporte: "TransporteStateless | None") -> None:
    """
    Guía de Despacho (tipo 52) sin estos datos es, desde el 01-11-2026,
    un documento que el SII puede rechazar por esquema (Resolución Exenta
    N°144, que reemplaza a la N°154) — se valida ACÁ, antes de firmar
    nada, en vez de dejar que el SII la rechace después de gastar un folio.

    rut_trans y hra_salida NO se exigen acá: rut_trans llega siempre
    completado por yepardte-backend (con el RUT del propio emisor si el
    cliente no declaró transportista — ver emision_core.py) y hra_salida
    es explícitamente opcional según el texto de la Resolución N°144.
    """
    faltan = []
    t = transporte
    if not t or not (t.patente or "").strip():        faltan.append("patente del vehículo")
    if not t or not (t.rut_chofer or "").strip():      faltan.append("RUT del chofer")
    if not t or not (t.nombre_chofer or "").strip():   faltan.append("nombre del chofer")
    if not t or not (t.dir_dest or "").strip():        faltan.append("dirección de destino")
    if not t or not (t.cmna_dest or "").strip():       faltan.append("comuna de destino")
    if not t or not (t.fch_salida or "").strip():      faltan.append("fecha de salida")
    if not t or not (t.fch_llegada or "").strip():     faltan.append("fecha estimada de llegada")
    if faltan:
        raise HTTPException(
            422,
            "Guía de Despacho: faltan datos de transporte obligatorios desde la "
            f"Resolución Exenta SII N°144 — {', '.join(faltan)}.",
        )

def _hoy_chile() -> str:
    """
    Fecha de HOY en Chile (America/Santiago), formato YYYY-MM-DD.

    El servidor corre en UTC: después de las ~20:00 hora chilena, su
    calendario ya marca "mañana". Una boleta emitida a las 20:09 en
    Santiago nacía fechada al día siguiente — el SII no acepta
    documentos del futuro y el consumo de folios diario se desordena.
    El reloj que manda es el de Chile, donde ocurre la venta.
    """
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dtn
    return _dtn.now(ZoneInfo("America/Santiago")).strftime("%Y-%m-%d")


def _norm_rut(rut: str) -> str:
    """
    Normaliza un RUT al formato que exige el esquema del SII: sin puntos,
    con guion, dígito verificador en mayúscula. '78.377.021-0' → '78377021-0'.

    Analogía: el SII es un portero con lista estricta — si tu nombre está
    escrito con adornos, no te encuentra. Aquí le quitamos los adornos
    a TODOS los RUT antes de que entren al XML.
    """
    if not rut:
        return rut
    limpio = rut.replace(".", "").replace(" ", "").strip().upper()
    # Asegurar el guion si vino sin él (raro, pero defensivo)
    if "-" not in limpio and len(limpio) > 1:
        limpio = f"{limpio[:-1]}-{limpio[-1]}"
    return limpio


class FirmarYEnviarInput(BaseModel):
    emisor:       EmisorStateless
    pfx_base64:   str
    pfx_password: str
    caf_base64:   str
    tipo:         int
    receptor:     ReceptorStateless
    items:        list[ItemStateless]
    exento:       bool = False
    fecha:        Optional[str] = None
    referencias:  list[ReferenciaStateless] = []
    ambiente:     Optional[str] = None  # None → usa el del emisor; "certificacion" | "produccion"
    auto_enviar:  bool = True
    observacion:  str = ""   # motivo de la Guía de Despacho (tipo 52) — determina IndTraslado/TipoDespacho
    indicador_traslado: Optional[int] = None  # IndTraslado explícito (1-12, ver IND_TRASLADO_CATALOG); si None, se infiere de `observacion`
    transporte:   Optional[TransporteStateless] = None  # obligatorio si tipo=52 (Res. SII N°144)
    folio_actual: Optional[int] = None  # Folio a usar (el contador lo lleva
                                        # el cliente). Si no viene, se usa el
                                        # inicio del rango del CAF. El CAF
                                        # jamás se modifica: es la chequera
                                        # firmada por el banco, esto solo
                                        # indica por cuál cheque vamos.


@router.post("/firmar-y-enviar")
async def firmar_y_enviar(
    datos:      FirmarYEnviarInput,
    emisor_api: Emisor = Depends(get_emisor_by_api_key),
    db:         AsyncSession = Depends(get_db),
):
    """
    Endpoint stateless — firma y envía un DTE al SII.
    El cliente provee su certificado (.p12) y CAF (XML) en base64.
    YeparDTEcore NO guarda nada en BD.
    """
    from app.services.xml_builder import (
        XMLBuilder, InputDTE, EmisorDTE, ReceptorDTE, ItemDTE, ReferenciaDTE,
        TransporteDTE
    )
    from app.services.xml_builder_boleta import (
        XMLBuilderBoleta, InputBoleta, EmisorBoleta, ReceptorBoleta,
        ItemBoleta, ReferenciaBoleta
    )
    from app.services.firma_digital import FirmaDigital

    TIPOS_BOLETA = {39, 41}
    tipos_validos = {33, 34, 39, 41, 52, 56, 61}

    # Resolver ambiente: override por request > default del emisor > certificacion
    ambiente_efectivo = datos.ambiente or emisor_api.ambiente or "certificacion"
    datos.ambiente = ambiente_efectivo
    _requiere_plan_para_produccion(emisor_api, datos.ambiente)

    if datos.tipo not in tipos_validos:
        raise HTTPException(422, f"Tipo DTE no válido: {datos.tipo}")

    if datos.tipo == 52:
        _validar_transporte_144(datos.transporte)
    elif datos.tipo in (33, 34) and datos.transporte is not None:
        # Factura/Factura exenta que va acompañada del traslado de los
        # bienes (Resolución Exenta SII N°144) — a diferencia de la Guía,
        # acá es OPCIONAL: si el cliente mandó datos de transporte es
        # porque eligió esa modalidad, y ahí sí deben venir completos.
        _validar_transporte_144(datos.transporte)

    try:
        pfx_bytes = _b64.b64decode(datos.pfx_base64)
    except Exception:
        raise HTTPException(400, "pfx_base64 inválido")
    try:
        caf_xml_bytes = _b64.b64decode(datos.caf_base64)
    except Exception:
        raise HTTPException(400, "caf_base64 inválido")

    fecha_str = datos.fecha or _hoy_chile()
    fecha_dt  = _date.fromisoformat(fecha_str)

    # ── Construir dataclasses de emisor/receptor/items ────────────────────────
    e = datos.emisor
    r = datos.receptor
    # Normalizar RUTs en la puerta — el esquema del SII no perdona puntos
    e.rut = _norm_rut(e.rut)
    r.rut = _norm_rut(r.rut)
    fecha_hoy = _hoy_chile()

    def parse_ref(ref):
        try:
            folio_ref_int = int(ref.folio_ref) if ref.folio_ref else 0
        except (ValueError, TypeError):
            folio_ref_int = 0
        try:
            fecha_ref_dt = _date.fromisoformat(ref.fecha_ref) if ref.fecha_ref else _date.fromisoformat(_hoy_chile())
        except ValueError:
            fecha_ref_dt = _date.fromisoformat(_hoy_chile())
        razon = ref.razon or ref.razon_ref or ""
        # tipo_doc_ref es siempre int (801=SET)
        try:
            tipo = int(ref.tipo_doc_ref)
        except (ValueError, TypeError):
            tipo = 801
        # Para XMLBuilder: 801 → "SET", resto → int
        tipo_builder = "SET" if tipo == 801 else tipo
        return folio_ref_int, fecha_ref_dt, razon, tipo_builder

    try:
        if datos.tipo in TIPOS_BOLETA:
            items_input = [
                ItemBoleta(
                    nombre          = it.nombre,
                    cantidad        = it.cantidad,
                    precio_unitario = it.precio,
                    descuento_pct   = it.descuento,
                    codigo          = it.codigo or "",
                    unidad          = it.unidad or "",
                    exento          = it.exento or datos.exento,
                )
                for it in datos.items
            ]
            refs_input = []
            for ref in datos.referencias:
                folio_r, fecha_r, razon_r, tipo_r = parse_ref(ref)
                refs_input.append(ReferenciaBoleta(
                    tipo_doc_ref = tipo_r,
                    folio_ref    = folio_r,
                    fecha_ref    = fecha_r,
                    razon_ref    = razon_r,
                ))
            input_dte = InputBoleta(
                tipo_dte      = datos.tipo,
                folio         = 0,  # se asigna al parsear el CAF
                fecha_emision = fecha_dt,
                emisor        = EmisorBoleta(
                    rut=e.rut, razon_social=e.razon_social, giro=e.giro,
                    direccion=e.direccion, comuna=e.comuna, ciudad=e.ciudad,
                    acteco=e.acteco, telefono=e.telefono, correo=e.correo,
                    cdg_sii_sucur=e.cdg_sii_sucur,
                ),
                receptor      = ReceptorBoleta(
                    rut=r.rut, razon_social=r.nombre, correo=r.email or "",
                ),
                items         = items_input,
                referencias   = refs_input,
            )
            builder = XMLBuilderBoleta(input_dte)
        else:
            items_input = [
                ItemDTE(
                    nombre          = it.nombre,
                    cantidad        = it.cantidad,
                    precio_unitario = it.precio,
                    descuento_pct   = it.descuento,
                    codigo          = it.codigo or "",
                    unidad          = it.unidad or "",
                    exento          = it.exento or datos.exento,
                )
                for it in datos.items
            ]
            refs_input = []
            for ref in datos.referencias:
                folio_r, fecha_r, razon_r, tipo_r = parse_ref(ref)
                refs_input.append(ReferenciaDTE(
                    tipo_doc_ref = tipo_r,
                    folio_ref    = folio_r,
                    fecha_ref    = fecha_r,
                    razon_ref    = razon_r,
                    cod_ref      = ref.cod_ref or 0,
                ))
            input_dte = InputDTE(
                tipo_dte      = datos.tipo,
                folio         = 0,
                fecha_emision = fecha_dt,
                emisor        = EmisorDTE(
                    rut=e.rut, razon_social=e.razon_social, giro=e.giro,
                    direccion=e.direccion, comuna=e.comuna, ciudad=e.ciudad,
                    acteco=e.acteco, telefono=e.telefono, correo=e.correo,
                    cdg_sii_sucur=e.cdg_sii_sucur,
                ),
                receptor      = ReceptorDTE(
                    rut=r.rut, razon_social=r.nombre, giro=r.giro or "",
                    direccion=r.direccion or "", comuna=r.comuna or "",
                    ciudad=r.ciudad or "", correo=r.email or "",
                ),
                items         = items_input,
                referencias   = refs_input,
                ambiente      = datos.ambiente,
                # Guía de Despacho (tipo 52): IndTraslado/TipoDespacho se
                # derivan del motivo, igual que en el set de certificación.
                # Para el resto de los tipos estos campos simplemente no
                # se escriben en el XML (ver _build_encabezado: solo aplica
                # si tipo_dte == 52), así que es seguro pasarlos siempre.
                observacion           = datos.observacion,
                indicador_traslado    = _ind_traslado(datos.observacion or "", datos.indicador_traslado),
                indicador_despacho    = _ind_despacho(datos.observacion or ""),
                # Guía (52) siempre lleva transporte si llegó hasta acá (ya
                # validado arriba). Factura/Factura exenta (33/34) lo llevan
                # solo si el cliente lo mandó — ahí es opcional.
                transporte            = _build_transporte(datos.transporte) if datos.tipo in (52, 33, 34) else None,
            )
            builder = XMLBuilder(input_dte)

    except Exception as ex:
        logger.error(f"[STATELESS] Error construyendo input: {ex}", exc_info=True)
        raise HTTPException(500, f"Error construyendo DTE: {ex}")

    # ── Determinar folio: el contador del cliente, validado contra el CAF ────
    try:
        from lxml import etree as _etree
        caf_el      = _safe_fromstring(caf_xml_bytes)
        folio_desde = int(caf_el.findtext(".//D") or caf_el.findtext(".//DESDE") or 1)
        folio_hasta = int(caf_el.findtext(".//H") or caf_el.findtext(".//HASTA") or folio_desde)

        # El cliente lleva el contador (folio_actual); el CAF firmado por el
        # SII define el rango permitido. Validamos que el contador esté
        # dentro de la chequera — nunca reimprimimos la chequera.
        folio = datos.folio_actual or folio_desde
        if folio < folio_desde or folio > folio_hasta:
            raise HTTPException(400,
                f"Folio {folio} fuera del rango del CAF ({folio_desde}-{folio_hasta})")

        input_dte.folio = folio
        # ── Corregir FolioRef de las referencias al SET ───────────────────────
        # El cliente no conoce el folio antes de que se asigne aquí, así que
        # manda la referencia al SET con folio_ref=1 como marcador. El SII
        # espera que la referencia al SET use el FOLIO REAL del documento.
        # Analogía: la referencia al set es como anotar "este es mi documento
        # n° 141 del set"; no tendría sentido que dijera "n° 1" si el folio
        # asignado fue 141.
        for _ref in input_dte.referencias:
            if str(_ref.tipo_doc_ref).upper() == "SET" and (not _ref.folio_ref or _ref.folio_ref in (0, 1)):
                _ref.folio_ref = folio
        if datos.tipo in TIPOS_BOLETA:
            builder = XMLBuilderBoleta(input_dte)
        else:
            builder = XMLBuilder(input_dte)
    except HTTPException:
        raise
    except Exception as ex:
        raise HTTPException(400, f"Error parseando CAF: {ex}")

    # ── Construir y firmar XML ────────────────────────────────────────────────
    try:
        xml_sin_firma = builder.construir()
        monto_total   = builder.monto_total

        it1 = input_dte.items[0].nombre if input_dte.items else "PRODUCTO"

        firma = FirmaDigital(pfx_bytes, datos.pfx_password, ambiente=datos.ambiente)
        # firmar_dte espera xml_caf como str, no bytes
        caf_xml_str = caf_xml_bytes.decode("utf-8") if isinstance(caf_xml_bytes, bytes) else caf_xml_bytes

        xml_firmado_bytes = await firma.firmar_dte(
            xml_bytes     = xml_sin_firma,
            folio         = folio,
            tipo_dte      = datos.tipo,
            xml_caf       = caf_xml_str,
            fecha_emision = fecha_str,
            rut_emisor    = e.rut,
            monto_total   = monto_total,
            it1_nombre    = it1,
        )
        xml_firmado = xml_firmado_bytes.decode("ISO-8859-1")

    except Exception as ex:
        logger.error(f"[STATELESS] Error firmando: {ex}", exc_info=True)
        raise HTTPException(500, f"Error firmando DTE: {ex}")

    # ── Enviar al SII ─────────────────────────────────────────────────────────
    track_id    = None
    estado_sii  = "FIRMADO"
    mensaje_sii = None
    # Si el envío al SII falla (SII caído, timeout, etc.), el documento ya
    # quedó firmado y timbrado — guardamos el SOBRE ya construido para que
    # el llamador (YeparDTE) pueda reintentar el envío más tarde con
    # /enviar-sobre, SIN tener que volver a firmar (ver bloque except abajo).
    sobre_pendiente_b64 = None
    rut_enviador_usado  = None

    if datos.auto_enviar:
        try:
            sender = SIISender(
                ambiente  = datos.ambiente,
                nro_resol = e.nro_resolucion,
                fch_resol = e.fch_resolucion,
            )
            # ── FIX AUTENTICACIÓN SII ─────────────────────────────────────────
            # El .p12 del CLIENTE firma los DTEs, pero NO sirve para
            # autenticarse ante el SII (no está registrado como enviador
            # → el SII devuelve xsi:nil en la semilla).
            #
            # Analogía: el cliente firma sus propias cartas, pero quien
            # las lleva a Correos y se identifica en el mostrador es el
            # cartero acreditado (el e-Sign de Yepar, registrado en SII).
            # Mismo principio que /v1/enviar-sobre/directo.
            cert_yepar = (await db.execute(
                select(Certificado).where(
                    Certificado.emisor_id == emisor_api.id,
                    Certificado.activo == True,
                ).limit(1)
            )).scalar_one_or_none()

            if cert_yepar and cert_yepar.certificado_auth_p12:
                auth_p12 = bytes(cert_yepar.certificado_auth_p12)
                auth_pwd = cert_yepar.certificado_auth_password
                rut_enviador = cert_yepar.rut_firmante or \
                               getattr(firma, "rut_certificado", None) or e.rut
                # El SOBRE lo firma el enviador acreditado (Yepar) para que
                # la firma del EnvioDTE/EnvioBOLETA coincida con RutEnvia.
                # El DTE interno conserva la firma del cliente (su .p12).
                from app.services.firma_digital import FirmaDigital as _FD
                firma_sobre = _FD(
                    bytes(cert_yepar.certificado_p12),
                    cert_yepar.certificado_password,
                    ambiente=datos.ambiente,
                ) if cert_yepar.certificado_p12 else firma
            else:
                # Sin cert auth configurado: fallback al p12 del cliente
                # (comportamiento anterior — solo funciona si ese RUT
                # está autorizado como enviador en el SII)
                auth_p12 = pfx_bytes
                auth_pwd = datos.pfx_password
                rut_enviador = getattr(firma, "rut_certificado", None) or e.rut
                firma_sobre  = firma

            # El RutEnvia de la carátula debe coincidir con quien se
            # autentica ante el SII (el enviador acreditado)
            sobre_xml = await sender.construir_sobre(
                dtes_xml     = [xml_firmado],
                rut_emisor   = e.rut,
                rut_enviador = rut_enviador,
                firma_service= firma_sobre,
            )
            # ── Rescatar el DTE FIRMADO desde el sobre ───────────────────────
            # firmar_dte solo TIMBRA (TED); la firma XMLDSig la aplica el
            # motor Java al firmar el sobre completo. El DTE verdaderamente
            # firmado (con <Signature>) vive DENTRO del sobre firmado — lo
            # extraemos de ahí para que el cliente guarde la versión
            # notariada, no la fotocopia sin firma.
            import re as _re_dte
            m_dte = _re_dte.search(r"<DTE[\s>].*?</DTE>", sobre_xml, _re_dte.DOTALL)
            if m_dte:
                dte_extraido = m_dte.group(0)
                # Dentro del sobre, el DTE hereda el namespace del padre;
                # al extraerlo standalone hay que declarárselo explícito
                if "xmlns=" not in dte_extraido[:80]:
                    dte_extraido = dte_extraido.replace(
                        "<DTE ", '<DTE xmlns="http://www.sii.cl/SiiDte" ', 1)
                xml_firmado = ('<?xml version="1.0" encoding="ISO-8859-1"?>\n'
                               + dte_extraido)

            resultado = await sender.enviar_sobre(
                sobre_xml      = sobre_xml,
                rut_emisor     = e.rut,
                rut_enviador   = rut_enviador,
                p12_bytes      = pfx_bytes,
                password       = datos.pfx_password,
                auth_p12_bytes = auth_p12,
                auth_password  = auth_pwd,
                db             = db,
                emisor_id      = emisor_api.id,
            )
            track_id   = resultado.get("track_id")
            estado_sii = resultado.get("estado", "ENVIADO")
            mensaje_sii = resultado.get("mensaje")
            logger.info(f"[STATELESS] track_id={track_id} estado={estado_sii} mensaje={mensaje_sii}")

            # IMPORTANTE: enviar_sobre() NUNCA lanza excepción por una falla
            # de token/conexión/HTTP con el SII — siempre devuelve un dict
            # con estado="ERROR"/"ERROR_HTTP"/"TIMEOUT"/"ERROR_PARSEO" (ver
            # sii_sender.py). El bloque `except` de abajo es solo para un
            # fallo realmente inesperado ANTES de eso (ej. construir_sobre).
            # Por eso la captura del sobre para reintento tiene que pasar
            # también ACÁ, no solo en el except: si no, para estos casos
            # (los más comunes — token caído, timeout, HTTP no-200) nunca se
            # guardaba el sobre y el reintento quedaba muerto en la práctica.
            # "RECIBIDO" es éxito; "RECHAZADO"/"NO_AUTORIZADO" es un
            # veredicto real del SII sobre el contenido (reintentar sin
            # cambiar nada no sirve) — todo lo demás es "no sabemos si el
            # SII llegó a verlo", y ahí sí vale la pena reintentar.
            if estado_sii in ("ERROR", "ERROR_HTTP", "TIMEOUT", "ERROR_PARSEO"):
                try:
                    sobre_pendiente_b64 = _b64.b64encode(
                        sobre_xml.encode("ISO-8859-1")
                    ).decode()
                    rut_enviador_usado = rut_enviador
                except Exception:
                    logger.error("[STATELESS] No se pudo codificar el sobre para reintento", exc_info=True)
                estado_sii = "ERROR_ENVIO"
        except Exception as ex:
            logger.error(f"[STATELESS] Error enviando: {ex}", exc_info=True)
            estado_sii  = "ERROR_ENVIO"
            mensaje_sii = str(ex)
            # `sobre_xml` ya se construyó (y está firmado) antes del punto
            # donde falló el envío — si existe, lo devolvemos en base64 para
            # que YeparDTE pueda reintentar después con /enviar-sobre, sin
            # tener que volver a firmar ni reutilizar el folio de otra forma.
            try:
                if "sobre_xml" in locals() and sobre_xml:
                    sobre_pendiente_b64 = _b64.b64encode(
                        sobre_xml.encode("ISO-8859-1")
                    ).decode()
            except Exception:
                logger.error("[STATELESS] No se pudo codificar el sobre para reintento", exc_info=True)
            rut_enviador_usado = locals().get("rut_enviador") or None

    tipo_label = {
        33:"Factura Electrónica", 34:"Factura Exenta",
        39:"Boleta Electrónica",  41:"Boleta Exenta",
        52:"Guía de Despacho",    56:"Nota de Débito", 61:"Nota de Crédito",
    }
    return {
        "ok":          True,
        "tipo":        tipo_label.get(datos.tipo, str(datos.tipo)),
        "folio":       folio,
        "xml_firmado": xml_firmado,
        "track_id":    track_id,
        "estado":      estado_sii,
        "mensaje":     mensaje_sii,
        "ambiente":    datos.ambiente,
        "fecha":       fecha_str,
        # Solo viene seteado cuando estado=="ERROR_ENVIO": el documento ya
        # está firmado/timbrado, pero el envío al SII falló. Con esto el
        # llamador puede reintentar más tarde vía /enviar-sobre, sin volver
        # a firmar ni reutilizar el folio de otra forma.
        "sobre_pendiente_b64": sobre_pendiente_b64,
        "rut_enviador":        rut_enviador_usado,
    }



# ══════════════════════════════════════════════════════════════
# GENERAR SET COMPLETO — stateless
# Recibe todos los casos, pfx y CAF del cliente.
# Genera cada DTE timbrado y devuelve el EnvioBOLETA/EnvioDTE
# firmado listo para subir al SII.
# ══════════════════════════════════════════════════════════════

class ItemSetInput(BaseModel):
    nombre:         str
    cantidad:       float = 1.0
    precio_con_iva: float = 0.0
    precio_neto:    float = 0.0   # si viene de factura, ya viene neto
    exento:         bool  = False
    unidad:         str   = ""
    codigo:         str   = ""
    descuento:      float = 0.0

    # Reparar doble-codificación del nombre apenas llega, antes de armar
    # el XML o el TED, para que los acentos lleguen correctos al SII.
    @field_validator("nombre")
    @classmethod
    def _reparar_nombre(cls, v):
        return _fix_mojibake(v)

class CasoSetInput(BaseModel):
    numero_caso:     int
    tipo_dte:        int = 39
    items:           list[ItemSetInput]
    rut_receptor:    str = "66666666-6"
    nombre_receptor: str = "Consumidor Final"
    # Datos completos del receptor (para facturas/guías/notas — el SII repara
    # si falta el giro). Para boletas se ignoran.
    receptor:        Optional[dict] = None
    observacion:     str = ""
    # Referencia al documento que esta NC/ND corrige. Sin ella, el SII
    # rechaza por esquema las notas de crédito/débito.
    #   caso_ref: número de caso referido (ej. "4841543-1")
    #   razon:    motivo (ej. "CORRIGE GIRO DEL RECEPTOR")
    #   tipo_doc_ref: tipo del documento referido (33, 61, etc.)
    referencia:      Optional[dict] = None
    desc_global:     int   = 0      # descuento global en % (ej. 14 = 14%)
    motivo:          str   = ""     # motivo guía de despacho
    indicador_traslado: Optional[int] = None  # IndTraslado explícito (1-12); si None, se infiere de `motivo`
    forzar_monto_cero: bool = False # NC CodRef=2
    # Resolución Exenta SII N°144 — obligatorio si tipo_dte=52 (igual que en
    # /api/firmar-y-enviar). El set de certificación genera Guías de Despacho
    # como cualquier otro caso, así que el SII las exige con los mismos datos.
    transporte:      Optional[TransporteStateless] = None

class GenerarSetInput(BaseModel):
    emisor:         EmisorStateless
    pfx_base64:     str
    pfx_password:   str
    caf_base64:     str            # CAF del tipo principal del set — VERBATIM,
                                   # tal como lo firmó el SII (jamás modificarlo)
    # CAFs adicionales por tipo de DTE, para sets que mezclan tipos (ej. el set
    # básico tiene facturas=33, notas de crédito=61 y notas de débito=56, cada
    # una con SU PROPIO CAF y su propia secuencia de folios). La clave es el
    # tipo de DTE como string ("33", "56", "61"...), el valor el CAF en base64.
    # Si un tipo no está aquí, se usa caf_base64 (compatibilidad con boletas).
    cafs_por_tipo:  Optional[dict] = None
    # Folio ACTUAL (próximo a usar) por tipo de DTE, según el contador de la BD
    # del cliente. Sin esto, Core empezaría siempre desde el inicio del CAF
    # (folio D), reusando folios ya enviados → "DTE Repetido" / "Folio ya
    # recibido". La clave es el tipo como string ("33"), el valor el próximo folio.
    folios_actuales_por_tipo: Optional[dict] = None
    casos:          list[CasoSetInput]
    natencion:      str = "SET"
    fecha:          Optional[str] = None
    ambiente:       str = "certificacion"
    auto_enviar:    bool = False   # True = enviar al SII, False = solo descargar
    folio_inicio:   Optional[int] = None  # Primer folio a usar. Si no viene,
                                          # se usa el inicio del rango del CAF.
                                          # Así el cliente controla el contador
                                          # SIN tocar el CAF firmado.


# Catálogo de 12 tipos de IndTraslado — Anexo de la Resolución Exenta
# SII N°144 (23-oct-2026, vigente desde 01-11-2026).
IND_TRASLADO_CATALOG = {
    1:  "Operación constituye venta",
    2:  "Ventas por efectuar",
    3:  "Consignaciones",
    4:  "Entrega gratuita",
    5:  "Traslados internos",
    6:  "Otros traslados no venta",
    7:  "Devolución de Mercaderías",
    8:  "Traslado para exportación (No venta)",
    9:  "Venta de Exportación",
    10: "Traslado de tercerizado",
    11: "Traslado prolongado, importa venta",
    12: "Traslado prolongado, no venta",
}


def _ind_traslado(motivo: str, override: "int | None" = None) -> int:
    """
    Determina IndTraslado (1-12, Anexo Res. SII N°144).

    Si el cliente mandó un valor explícito (el usuario eligió el tipo en
    el formulario), se usa tal cual — es la fuente de verdad. Si no,
    se cae a inferirlo por palabras clave en el motivo de texto libre,
    igual que antes (compatibilidad con clientes/sets antiguos que no
    mandan el selector); solo cubre los casos más comunes, el resto
    requiere que el usuario elija el tipo explícitamente.
    """
    if override in IND_TRASLADO_CATALOG:
        return override
    m = motivo.upper()
    if "CONSIGNA" in m:
        return 3
    elif "GRATU" in m or "REGALO" in m or "DONA" in m:
        return 4
    elif "BODEGA" in m or "INTERNO" in m:
        return 5
    elif "DEVOLU" in m:
        return 7
    elif "EXPORTA" in m and ("NO VENTA" in m or "SIN VENTA" in m):
        return 8
    elif "EXPORTA" in m:
        return 9
    elif "TERCERIZAD" in m:
        return 10
    elif "PROLONGAD" in m and "NO VENTA" in m:
        return 12
    elif "PROLONGAD" in m:
        return 11
    elif "POR EFECTUAR" in m or "PARCIAL" in m:
        return 2
    return 1

def _ind_despacho(motivo: str) -> int:
    """Determina TipoDespacho según el motivo de la guía de despacho."""
    m = motivo.upper()
    if "BODEGA" in m or ("TRASLADO" in m and "INTERNO" in m):
        return 0  # Sin TipoDespacho para traslado interno
    elif "EMISOR" in m:
        return 2  # Emisor despacha al local del cliente
    elif "CLIENTE" in m:
        return 1  # Cliente retira
    return 0


def _build_transporte(t: "TransporteStateless | None"):
    """
    TransporteStateless (API) → TransporteDTE (xml_builder). Separado del
    constructor de InputDTE porque _validar_transporte_144 ya garantizó
    que, si llegamos hasta acá con tipo=52, t no viene vacío.
    """
    from app.services.xml_builder import TransporteDTE
    if not t:
        return None
    return TransporteDTE(
        patente       = t.patente or "",
        patente_carro = t.patente_carro or "",
        rut_trans     = _norm_rut(t.rut_trans or ""),
        rut_chofer    = _norm_rut(t.rut_chofer or ""),
        nombre_chofer = t.nombre_chofer or "",
        dir_dest      = t.dir_dest or "",
        cmna_dest     = t.cmna_dest or "",
        ciudad_dest   = t.ciudad_dest or "",
        fch_salida    = _date.fromisoformat(t.fch_salida) if (t.fch_salida or "").strip() else None,
        hra_salida    = t.hra_salida or "",
        fch_llegada   = _date.fromisoformat(t.fch_llegada) if (t.fch_llegada or "").strip() else None,
    )


@router.post("/generar-set")
async def generar_set(
    datos: GenerarSetInput,
    emisor: Emisor = Depends(get_emisor_by_api_key),
    db: AsyncSession = Depends(get_db),
):
    """
    Stateless: genera el EnvioBOLETA/EnvioDTE completo con todos los casos.
    El cliente provee su pfx y CAF. YeparDTEcore firma y arma el sobre.
    """
    from app.services.xml_builder_boleta import (
        XMLBuilderBoleta, InputBoleta, EmisorBoleta,
        ReceptorBoleta, ItemBoleta, ReferenciaBoleta,
    )
    from app.services.xml_builder import (
        XMLBuilder, InputDTE, EmisorDTE, ReceptorDTE, ItemDTE, ReferenciaDTE,
    )
    from app.services.firma_digital import FirmaDigital
    from lxml import etree as _etree
    from datetime import date as _date
    import re as _re

    TIPOS_BOLETA = {39, 41}

    _requiere_plan_para_produccion(emisor, datos.ambiente or "certificacion")

    if not datos.casos:
        raise HTTPException(400, "No hay casos para generar")

    # Log diagnóstico: qué tipos de CAF recibió DTEcore. Si cafs_por_tipo
    # llega vacío en un set multi-tipo, el backend no se desplegó o no lo mandó.
    # USAMOS warning porque el logger 'yepardtecore.api' no emite INFO a stdout
    # (no hay basicConfig); warning sí llega a los logs de Railway.
    _tipos_casos = sorted({c.tipo_dte for c in datos.casos})
    _tipos_caf   = sorted((datos.cafs_por_tipo or {}).keys())
    logger.warning(f"[SET] Tipos en casos: {_tipos_casos} | CAFs recibidos por tipo: {_tipos_caf}")

    # Log diagnóstico de CODIFICACIÓN: muestra el primer nombre con acento tal
    # como llega, en bytes UTF-8 y su repr. Si en los logs ves "CajÃ³n" o bytes
    # c3 83 c2 b3 (doble-codificado), el texto llega corrupto ANTES de Core.
    # Si ves "Cajón" o bytes c3 b3, llega bien y la corrupción es posterior.
    for _c in datos.casos:
        for _it in _c.items:
            if any(ord(ch) > 127 for ch in _it.nombre):
                logger.warning(
                    f"[SET][ENCODING] nombre recibido='{_it.nombre}' "
                    f"bytes_utf8={_it.nombre.encode('utf-8').hex()} "
                    f"repr={_it.nombre!r}"
                )
                break
        else:
            continue
        break

    try:
        pfx_bytes = _b64.b64decode(datos.pfx_base64)
    except Exception:
        raise HTTPException(400, "pfx_base64 inválido")

    # ── Cargar UN CAF por cada tipo de DTE presente en el set ────────────────
    # El set básico mezcla facturas (33), notas de crédito (61) y notas de
    # débito (56). Cada tipo tiene su PROPIO CAF y su propia secuencia de
    # folios. Antes se usaba un solo CAF para todo, quemando folios del tipo
    # 33 para las notas — por eso el contador del 33 bajaba de a 8 y los de
    # 56/61 no se movían.
    # Analogía: cada tipo de documento es una chequera distinta del banco; no
    # se pueden pagar cheques de la cuenta corriente con la chequera de ahorro.
    def _parsear_caf_b64(b64_str):
        """Devuelve (caf_xml_str, folio_desde, folio_hasta) de un CAF base64."""
        caf_bytes = _b64.b64decode(b64_str)
        caf_str   = caf_bytes.decode("utf-8")
        caf_el    = _safe_fromstring(caf_bytes)
        f_desde   = int(caf_el.findtext(".//D") or caf_el.findtext(".//DESDE") or 1)
        f_hasta   = int(caf_el.findtext(".//H") or caf_el.findtext(".//HASTA") or f_desde)
        return caf_str, f_desde, f_hasta

    # Tipos de DTE presentes en el set (ej. {33, 61, 56})
    tipos_set = {c.tipo_dte for c in datos.casos}

    # Mapa tipo → LISTA de CAFs (para poder abarcar VARIOS CAF del mismo tipo).
    # cafs_por_tipo[tipo] puede venir como:
    #   - un string base64 (formato antiguo: un solo CAF)          → lista de 1
    #   - una lista de {caf_base64, folio_actual} (formato nuevo)  → varios CAF
    # Cada CAF aporta sus folios disponibles; si uno no alcanza para todos los
    # casos del tipo, se sigue con el siguiente. Cada documento se timbra con el
    # CAF que CONTIENE su folio (clave: el TED se firma con la llave de ese CAF).
    # Analogía: si una chequera se queda sin cheques a mitad del pago, se sigue
    # con la siguiente chequera de la MISMA cuenta.
    folio_stream_por_tipo = {}  # tipo → [(folio, caf_str), ...] en orden ascendente
    es_multitipo = len(tipos_set) > 1

    def _folios_disponibles_caf(desde, hasta, actual):
        """Folios usables de un CAF: desde folio_actual (si es válido) hasta hasta."""
        start = int(actual) if (actual and desde <= int(actual) <= hasta) else desde
        return range(start, hasta + 1)

    try:
        folios_act = datos.folios_actuales_por_tipo or {}
        for tipo in tipos_set:
            cafs_in = datos.cafs_por_tipo or {}
            entrada = cafs_in.get(str(tipo))
            if entrada is None:
                entrada = cafs_in.get(tipo)
            folio_act_tipo = folios_act.get(str(tipo)) or folios_act.get(tipo)

            # Normalizar la entrada a una lista de dicts {caf_base64, folio_actual}
            if isinstance(entrada, list):
                lista_cafs = list(entrada)
            elif isinstance(entrada, str) and entrada:
                lista_cafs = [{"caf_base64": entrada, "folio_actual": folio_act_tipo}]
            elif es_multitipo:
                # Falta el CAF de ESTE tipo. NO caer al caf_base64 (el del tipo
                # principal) porque quemaría folios del tipo equivocado.
                raise HTTPException(400,
                    f"Falta el CAF del tipo {tipo} para este set. El sistema no "
                    f"puede usar el CAF de otro tipo. Verifica que tengas CAF de "
                    f"certificación cargado para el tipo {tipo}.")
            else:
                # Set de un solo tipo sin cafs_por_tipo: usar el CAF principal
                lista_cafs = [{"caf_base64": datos.caf_base64, "folio_actual": folio_act_tipo}]

            # Construir el stream de (folio, caf_str) del tipo, recorriendo los CAF.
            stream = []
            for cafd in lista_cafs:
                b64 = cafd.get("caf_base64") if isinstance(cafd, dict) else cafd
                actual = cafd.get("folio_actual") if isinstance(cafd, dict) else None
                caf_str, f_desde, f_hasta = _parsear_caf_b64(b64)
                for f in _folios_disponibles_caf(f_desde, f_hasta, actual):
                    stream.append((f, caf_str))
            # Garantizar orden ascendente por folio (los CAF pueden llegar
            # desordenados; el timbre igual va con el caf_str de cada folio).
            stream.sort(key=lambda t: t[0])
            folio_stream_por_tipo[tipo] = stream
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"Error parseando CAF: {e}")

    # Validar que cada tipo tenga folios suficientes SUMANDO todos sus CAF
    casos_por_tipo = {}
    for c in datos.casos:
        casos_por_tipo[c.tipo_dte] = casos_por_tipo.get(c.tipo_dte, 0) + 1
    for tipo, n in casos_por_tipo.items():
        disponibles = len(folio_stream_por_tipo.get(tipo, []))
        if n > disponibles:
            raise HTTPException(400,
                f"CAF del tipo {tipo} insuficiente: {n} casos pero solo "
                f"{disponibles} folios disponibles (sumando todos los CAF del tipo)")

    fecha_str = datos.fecha or _hoy_chile()
    fecha_dt  = _date.fromisoformat(fecha_str)
    e         = datos.emisor
    e.rut     = _norm_rut(e.rut)  # sin puntos: el esquema del SII es estricto

    firma = FirmaDigital(pfx_bytes, datos.pfx_password, ambiente=datos.ambiente)

    emisor_b = EmisorBoleta(
        rut=e.rut, razon_social=e.razon_social, giro=e.giro,
        direccion=e.direccion, comuna=e.comuna, ciudad=e.ciudad,
        acteco=getattr(e, "acteco", "") or "",
        telefono=getattr(e, "telefono", "") or "",
        correo=getattr(e, "correo", "") or "",
    )

    xmls_timbrados = []

    # ── Asignar folio + CAF a cada caso, abarcando varios CAF si hace falta ──
    # Recorremos los casos en orden y a cada uno le damos el siguiente folio
    # disponible de su tipo, JUNTO con el CAF que lo contiene. Así un tipo puede
    # consumir folios de varios CAF (el 1º hasta agotarlo, luego el 2º…), y cada
    # documento queda ligado al CAF con que debe timbrarse.
    folio_de_caso = {}   # índice del caso → folio asignado
    caf_de_caso   = {}   # índice del caso → CAF (str) que contiene ese folio
    folio_por_caso = {}  # numero_caso / sufijo → folio (para las referencias)
    _ptr = {tipo: 0 for tipo in tipos_set}  # puntero dentro del stream de cada tipo
    for j, c in enumerate(datos.casos):
        stream = folio_stream_por_tipo[c.tipo_dte]
        folio_asignado, caf_de_este = stream[_ptr[c.tipo_dte]]
        _ptr[c.tipo_dte] += 1
        folio_de_caso[j] = folio_asignado
        caf_de_caso[j]   = caf_de_este
        folio_por_caso[str(c.numero_caso)] = folio_asignado
        folio_por_caso[str(j + 1)] = folio_asignado

    # Resumen de folios usados por tipo (para la respuesta al cliente). Como un
    # tipo puede abarcar varios CAF, los folios pueden no ser contiguos: se
    # informa el rango (min–max) y la lista exacta.
    folios_por_tipo = {}
    _asignados_por_tipo = {}
    for j, c in enumerate(datos.casos):
        _asignados_por_tipo.setdefault(c.tipo_dte, []).append(folio_de_caso[j])
    for tipo in tipos_set:
        fs = sorted(_asignados_por_tipo.get(tipo, []))
        folios_por_tipo[str(tipo)] = (
            {"desde": fs[0], "hasta": fs[-1], "folios": fs} if fs
            else {"desde": None, "hasta": None, "folios": []}
        )

    def _resolver_ref(caso_obj, folio_actual, _natencion="SET"):
        """Construye las referencias del documento. Siempre la referencia al
        SET; además, si es NC/ND con referencia a otro caso, la referencia al
        documento corregido (obligatoria para que el SII no rechace)."""
        from app.services.xml_builder import ReferenciaDTE as _RefDTE
        refs_out = [_RefDTE(
            tipo_doc_ref="SET", folio_ref=folio_actual,
            fecha_ref=fecha_dt, razon_ref=f"CASO {_natencion}-{caso_obj.numero_caso}",
            cod_ref=0,
        )]
        ref = caso_obj.referencia
        if ref and ref.get("caso_ref"):
            # El caso_ref viene como "4841543-1" → tomar el sufijo tras el guión
            sufijo = str(ref["caso_ref"]).split("-")[-1]
            folio_ref = folio_por_caso.get(sufijo)
            if folio_ref:
                # Tipo del documento referido: el indicado, o inferir por el
                # tipo de la nota (NC/ND de factura → 33; de exenta → 34)
                tipo_ref = ref.get("tipo_doc_ref") or 33
                # cod_ref: 1=anula, 2=corrige texto, 3=corrige monto.
                # USAR el cod_ref que ya viene calculado del backend (reconoce
                # devolución→3, anula→1, corrige giro→2). Solo si no viniera,
                # inferir por la razón como respaldo.
                cod = ref.get("cod_ref")
                if not cod:
                    razon = (ref.get("razon") or "").upper()
                    if "ANULA" in razon:
                        cod = 1
                    elif "DEVOLUC" in razon or "MONTO" in razon or "DESCUENTO" in razon:
                        cod = 3
                    else:
                        cod = 2
                refs_out.append(_RefDTE(
                    tipo_doc_ref=str(tipo_ref), folio_ref=folio_ref,
                    fecha_ref=fecha_dt, razon_ref=ref.get("razon") or "",
                    cod_ref=cod,
                ))
        return refs_out

    # ── Mapa de montos por número de caso ────────────────────────────────────
    # Una NC/ND de ANULACIÓN debe llevar el MISMO monto del documento que anula
    # (el SII lo exige: anular = revertir el total). Y toda NC/ND necesita al
    # menos un <Detalle> o el SII rechaza por esquema ("se esperaba Detalle").
    # Aquí precalculamos el monto neto de cada caso a partir de sus ítems, para
    # que los casos sin ítems (anulaciones) puedan heredar el monto del caso
    # que referencian.
    # Analogía: una nota de anulación es como un recibo de devolución; tiene que
    # decir cuánto se devuelve, y ese "cuánto" es el total de la boleta original.
    def _monto_neto_caso(caso_obj):
        """Suma el monto neto de los ítems de un caso (0 si no tiene ítems)."""
        total = 0
        for it in caso_obj.items:
            precio = it.precio_neto or (round(it.precio_con_iva / 1.19) if it.precio_con_iva else 0)
            cant   = it.cantidad or 1
            bruto_linea = precio * cant
            if it.descuento:
                bruto_linea -= round(bruto_linea * it.descuento / 100)
            total += bruto_linea
        return total

    # numero_caso (int) → monto neto calculado de sus ítems
    monto_por_caso = {}
    for c in datos.casos:
        monto_por_caso[c.numero_caso] = _monto_neto_caso(c)

    def _sufijo_caso_ref(caso_obj):
        """Extrae el número de caso referenciado (ej. '4841543-3' → 3)."""
        ref = caso_obj.referencia or {}
        caso_ref = str(ref.get("caso_ref") or "")
        m = _re.search(r'(\d+)\s*$', caso_ref)  # último número del string
        return int(m.group(1)) if m else None

    # Mapa número_caso → objeto caso, para resolver referencias en cadena
    caso_por_numero = {c.numero_caso: c for c in datos.casos}

    def _monto_resuelto(num_caso, _visto=None):
        """
        Monto de un caso. Si el caso no tiene ítems propios (ej. una NC que
        CORRIGE GIRO), hereda el monto del caso que referencia (en cadena).
        _visto evita bucles infinitos si dos casos se referencian mutuamente.
        Analogía: si una nota no dice el monto, lo busca en el documento que
        corrige, y si ese tampoco, sigue la cadena hasta encontrar el original.
        """
        if _visto is None:
            _visto = set()
        if num_caso in _visto or num_caso not in caso_por_numero:
            return 0
        _visto.add(num_caso)
        propio = monto_por_caso.get(num_caso, 0)
        if propio > 0:
            return propio
        # Sin monto propio → heredar del caso referenciado
        ref_num = _sufijo_caso_ref(caso_por_numero[num_caso])
        if ref_num:
            return _monto_resuelto(ref_num, _visto)
        return 0

    for i, caso in enumerate(datos.casos):
        folio = folio_de_caso[i]   # folio asignado (puede venir de cualquier CAF del tipo)

        tipo_dte = caso.tipo_dte
        es_boleta = tipo_dte in TIPOS_BOLETA
        # CAF que CONTIENE este folio — cada documento se timbra con SU CAF.
        caf_xml_str = caf_de_caso[i]

        # Resolución Exenta SII N°144 — validar ANTES de timbrar, igual que en
        # /api/firmar-y-enviar, para no quemar folio+CAF en un caso que el SII
        # certificación va a rechazar por esquema de todas formas.
        if tipo_dte == 52 or (tipo_dte in (33, 34) and caso.transporte is not None):
            try:
                _validar_transporte_144(caso.transporte)
            except HTTPException as ex:
                raise HTTPException(
                    status_code=422,
                    detail=f"Caso {caso.numero_caso} (tipo {tipo_dte}): {ex.detail}",
                )

        rut_recep = _norm_rut(caso.rut_receptor or "66666666-6")
        nom_recep = caso.nombre_receptor or "Consumidor Final"

        if es_boleta:
            items_b = []
            for it in caso.items:
                # Para boletas AFECTAS el precio viene CON IVA, convertir a
                # neto (el builder internamente divide por 1.19 para MntNeto).
                # Para ítems EXENTOS no hay IVA que agregar ni quitar: el
                # monto que llega en precio_con_iva/precio_neto YA es el
                # final. Multiplicarlo por 1.19 (como se hacía antes, igual
                # que a un afecto) inflaba el exento en un 19% de más.
                if it.exento:
                    precio_bruto = it.precio_con_iva or it.precio_neto or 0
                else:
                    precio_bruto = it.precio_con_iva if it.precio_con_iva else round((it.precio_neto or 0) * 1.19)
                items_b.append(ItemBoleta(
                    nombre=it.nombre, cantidad=it.cantidad,
                    precio_unitario=precio_bruto,
                    exento=it.exento, unidad=it.unidad, codigo=it.codigo,
                    descuento_pct=it.descuento,
                ))
            refs = [ReferenciaBoleta(
                tipo_doc_ref="SET", folio_ref=folio,
                fecha_ref=fecha_dt, razon_ref=f"CASO-{caso.numero_caso}",
            )]
            input_obj = InputBoleta(
                tipo_dte=tipo_dte, folio=folio, fecha_emision=fecha_dt,
                emisor=emisor_b,
                receptor=ReceptorBoleta(rut=rut_recep, razon_social=nom_recep),
                items=items_b, referencias=refs,
                observacion=caso.observacion,
            )
            xml_bytes = XMLBuilderBoleta(input_obj).construir()
        else:
            emisor_dte = EmisorDTE(
                rut=e.rut, razon_social=e.razon_social, giro=e.giro,
                direccion=e.direccion, comuna=e.comuna, ciudad=e.ciudad,
                acteco=getattr(e, "acteco", "") or "",
                telefono=getattr(e, "telefono", "") or "",
                correo=getattr(e, "correo", "") or "",
            )
            # Para NC de devolución (caso con ítems pero sin precio), heredar
            # el precio del ítem con el mismo nombre en el documento referenciado.
            # El set del SII da solo la CANTIDAD devuelta; el precio es el del
            # documento original (ej. devolver 172 Pañuelos al precio de la
            # factura que los vendió).
            ref_num_items = _sufijo_caso_ref(caso) if tipo_dte in (61, 56) else None
            precios_ref = {}
            if ref_num_items and ref_num_items in caso_por_numero:
                for it_ref in caso_por_numero[ref_num_items].items:
                    precio_r = it_ref.precio_neto or (round(it_ref.precio_con_iva / 1.19) if it_ref.precio_con_iva else 0)
                    precios_ref[it_ref.nombre.strip().upper()] = precio_r

            items_d = []
            for it in caso.items:
                precio_unit = it.precio_neto or (round(it.precio_con_iva / 1.19) if it.precio_con_iva else 0)
                # Si el ítem no trae precio, buscarlo en el documento referenciado
                if precio_unit == 0:
                    precio_unit = precios_ref.get(it.nombre.strip().upper(), 0)
                items_d.append(ItemDTE(
                    nombre=it.nombre, cantidad=it.cantidad,
                    precio_unitario=precio_unit,
                    exento=it.exento, unidad=it.unidad, codigo=it.codigo,
                    descuento_pct=it.descuento,
                ))

            # ── Si es NC/ND y no tiene ítems, generar un detalle obligatorio ──
            # El esquema del SII exige al menos un <Detalle> en todo DTE. PERO
            # las reglas de MONTO dependen del CodRef de la referencia:
            #   CodRef=1 (Anula)        → monto EXACTO del documento referenciado
            #   CodRef=2 (Corrige texto)→ SIN montos (giro, dirección) → monto 0
            #   CodRef=3 (Corrige monto)→ con el monto del ajuste
            # Si esto no se respeta, el SII repara: "Modifica Texto no debe tener
            # montos" (cuando un CodRef=2 lleva monto) o "Anulación presenta
            # diff. de monto" (cuando un CodRef=1 no calza con el referido).
            if not items_d and tipo_dte in (61, 56):
                ref = caso.referencia or {}
                ref_num = _sufijo_caso_ref(caso)
                cod_ref = ref.get("cod_ref") or 0
                razon = (ref.get("razon") or "").upper()
                monto_ref = _monto_resuelto(ref_num) if ref_num else 0

                if cod_ref == 2:
                    # Corrige SOLO texto → el detalle NO lleva monto (precio 0).
                    # cantidad debe ser vacía (no 1) — el SII rechaza qty=1 con monto=0.
                    # Usamos forzar_monto_cero=True en el InputDTE para que el builder
                    # genere solo NmbItem + MontoItem=0 sin QtyItem.
                    glosa_texto = (ref.get("razon") or "Corrige texto").strip()
                    items_d.append(ItemDTE(
                        nombre=glosa_texto, cantidad=0,
                        precio_unitario=0, exento=False, unidad="", codigo="",
                        descuento_pct=0,
                    ))
                    logger.warning(f"[SET] NC caso {caso.numero_caso} CodRef=2 (texto) → monto 0")
                elif cod_ref == 1 and ref_num in caso_por_numero \
                     and caso_por_numero[ref_num].items:
                    # Anula → replicar los ÍTEMS EXACTOS del documento referido,
                    # para que neto, IVA, exento y total calcen al peso con él.
                    # Copiar los montos uno por uno es más seguro que recalcular:
                    # si la factura tenía una parte exenta, la NC también la tiene.
                    doc_ref = caso_por_numero[ref_num]
                    for it_ref in doc_ref.items:
                        precio_r = it_ref.precio_neto or (round(it_ref.precio_con_iva / 1.19) if it_ref.precio_con_iva else 0)
                        items_d.append(ItemDTE(
                            nombre=it_ref.nombre, cantidad=it_ref.cantidad,
                            precio_unitario=precio_r,
                            exento=it_ref.exento, unidad=it_ref.unidad,
                            codigo=it_ref.codigo, descuento_pct=it_ref.descuento,
                        ))
                    logger.warning(
                        f"[SET] NC caso {caso.numero_caso} CodRef=1 (anula) → "
                        f"replica {len(doc_ref.items)} ítems del caso {ref_num}"
                    )
                else:
                    # Llegamos acá en dos situaciones:
                    #   (a) CodRef=3 (corrige monto) → monto del ajuste.
                    #   (b) CodRef=1 (anula) un documento SIN ítems propios, p.ej.
                    #       anular una NC que sólo corrige texto.
                    # Para ANULAR, el monto debe ser el del documento DIRECTAMENTE
                    # referido, NO el resuelto en cadena. Si esa NC corrige texto
                    # (monto 0), el ND que la anula también es 0 — si no, el SII
                    # repara "Anulación presenta diff de monto".
                    if cod_ref == 1:
                        # Monto PROPIO del documento referido (sin seguir cadena).
                        monto_directo = monto_por_caso.get(ref_num, 0) if ref_num else 0
                        glosa_anula = (ref.get("razon") or "Anula documento").strip()
                        # Si el doc referenciado tiene monto 0 (ej. NC de texto),
                        # el ND también va con monto 0 y sin qty (forzar_monto_cero).
                        items_d.append(ItemDTE(
                            nombre=glosa_anula,
                            cantidad=0 if monto_directo == 0 else 1,
                            precio_unitario=monto_directo, exento=False,
                            unidad="", codigo="", descuento_pct=0,
                        ))
                        logger.warning(
                            f"[SET] ND/NC caso {caso.numero_caso} CodRef=1 (anula doc "
                            f"sin ítems) → monto directo={monto_directo} (ref caso {ref_num})"
                        )
                    else:
                        items_d.append(ItemDTE(
                            nombre="Ajuste documento de referencia", cantidad=1,
                            precio_unitario=monto_ref, exento=False, unidad="", codigo="",
                            descuento_pct=0,
                        ))
                        logger.warning(
                            f"[SET] NC/ND caso {caso.numero_caso} CodRef={cod_ref} → "
                            f"detalle ajuste monto={monto_ref} (ref caso {ref_num})"
                        )
            # Referencias: al SET + (si es NC/ND) al documento corregido
            refs = _resolver_ref(caso, folio, datos.natencion)
            # Receptor completo (con giro/dirección) para evitar reparos del SII
            rcpt = caso.receptor or {}
            input_obj = InputDTE(
                tipo_dte=tipo_dte, folio=folio, fecha_emision=fecha_dt,
                emisor=emisor_dte,
                receptor=ReceptorDTE(
                    rut=rut_recep, razon_social=nom_recep,
                    giro=rcpt.get("giro", "") or "",
                    direccion=rcpt.get("direccion", "") or "",
                    comuna=rcpt.get("comuna", "") or "",
                    ciudad=rcpt.get("ciudad", "") or "",
                    correo=rcpt.get("correo", "") or "",
                ),
                items=items_d, referencias=refs, ambiente=datos.ambiente,
                descuento_global_pct=float(caso.desc_global or 0),
                indicador_traslado=_ind_traslado(caso.motivo or "", caso.indicador_traslado),
                indicador_despacho=_ind_despacho(caso.motivo or ""),
                transporte=_build_transporte(caso.transporte) if tipo_dte in (52, 33, 34) else None,
                forzar_monto_cero=(
                    getattr(caso, "forzar_monto_cero", False) or
                    # NC/ND CodRef=2 (corrige texto) → sin montos en el detalle
                    (not caso.items and tipo_dte in (61,56) and
                     int((caso.referencia or {}).get("cod_ref", 0) or 0) == 2) or
                    # ND CodRef=1 anulando doc con monto 0 → también sin qty
                    (not caso.items and tipo_dte in (61,56) and
                     int((caso.referencia or {}).get("cod_ref", 0) or 0) == 1 and
                     monto_por_caso.get(_sufijo_caso_ref(caso), 0) == 0)
                ),
            )
            xml_bytes = XMLBuilder(input_obj).construir()

        # Extraer monto total del XML generado
        xml_str = xml_bytes.decode("ISO-8859-1")
        m = _re.search(r"<MntTotal>(\d+)</MntTotal>", xml_str)
        monto_total = int(m.group(1)) if m else 0
        it1 = caso.items[0].nombre if caso.items else "PRODUCTO"

        try:
            xml_timbrado_bytes = await firma.firmar_dte(
                xml_bytes=xml_bytes, folio=folio, tipo_dte=tipo_dte,
                xml_caf=caf_xml_str, fecha_emision=fecha_str,
                rut_emisor=e.rut, monto_total=monto_total, it1_nombre=it1,
            )
        except Exception as ex:
            logger.error(f"[SET] Error timbrando caso {caso.numero_caso} folio {folio}: {ex}", exc_info=True)
            raise HTTPException(500, f"Error timbrando caso {caso.numero_caso}: {ex}")

        # Log diagnóstico CASO C: ¿en qué encoding vienen los bytes timbrados?
        # Si los bytes son c3 b3 (UTF-8) y los decodificamos como ISO-8859-1,
        # "Cajón" se vuelve "CajÃ³n". Si son f3 (ISO), decodifica bien.
        _raw = xml_timbrado_bytes
        _idx = _raw.find(b'NmbItem>')
        if _idx >= 0:
            _muestra = _raw[_idx:_idx+40]
            logger.warning(f"[SET][BYTES] DTE timbrado: {_muestra.hex()} | repr={_muestra[:30]!r}")

        xmls_timbrados.append(xml_timbrado_bytes.decode("ISO-8859-1"))
        logger.info(f"[SET] Caso {caso.numero_caso} folio {folio} timbrado OK")

    # Armar EnvioBOLETA/EnvioDTE con construir_sobre
    sender       = SIISender(
        ambiente  = datos.ambiente,
        nro_resol = e.nro_resolucion,
        fch_resol = e.fch_resolucion,
    )
    rut_firmante = getattr(firma, "rut_certificado", None) or e.rut

    try:
        sobre_firmado = await sender.construir_sobre(
            dtes_xml     = xmls_timbrados,
            rut_emisor   = e.rut,
            rut_enviador = rut_firmante,
            firma_service= firma,
        )
    except Exception as ex:
        logger.error(f"[SET] Error construyendo sobre: {ex}", exc_info=True)
        raise HTTPException(500, f"Error armando sobre: {ex}")

    if not datos.auto_enviar:
        # ── Guardarropa: colgar el sobre ORIGINAL y entregar el ticket ────────
        # Los bytes ISO-8859-1 que se guardan aquí son EXACTAMENTE los que
        # subirán al SII cuando llegue el ticket de vuelta. El sobre_xml del
        # response es solo una copia de cortesía para visualizar/descargar.
        from app.services import sobre_store
        sobre_id = sobre_store.guardar(
            sobre_firmado.encode("ISO-8859-1"),
            emisor_rut=e.rut,
        )
        return {
            "ok":          True,
            "sobre_id":    sobre_id,
            "sobre_xml":   sobre_firmado,
            "n_casos":     len(datos.casos),
            "folios_por_tipo": folios_por_tipo,
        }

    # Enviar al SII — usar auth_p12 de BD para autenticarse (certificado registrado)
    # El pfx del cliente firma el XML pero el auth_p12 de BD obtiene el token SII
    auth_p12 = pfx_bytes
    auth_pwd  = datos.pfx_password
    try:
        cert_auth = (await db.execute(
            select(Certificado).where(
                Certificado.activo == True,
                Certificado.certificado_auth_p12 != None,
            ).limit(1)
        )).scalar_one_or_none()
        if cert_auth and cert_auth.certificado_auth_p12:
            auth_p12 = bytes(cert_auth.certificado_auth_p12)
            auth_pwd  = cert_auth.certificado_auth_password or datos.pfx_password
    except Exception as _ex:
        logger.warning(f"[SET] No se pudo cargar auth_p12 de BD: {_ex}")

    try:
        resultado = await sender.enviar_sobre(
            sobre_xml      = sobre_firmado,
            rut_emisor     = e.rut,
            rut_enviador   = rut_firmante,
            p12_bytes      = pfx_bytes,
            password       = datos.pfx_password,
            auth_p12_bytes = auth_p12,
            auth_password  = auth_pwd,
        )
        estado   = resultado.get("estado", "ENVIADO")
        track_id = resultado.get("track_id")
        mensaje  = resultado.get("mensaje", "")
        logger.info(f"[SET] Resultado SII: estado={estado} track_id={track_id} mensaje={mensaje}")
        return {
            "ok":          track_id is not None,
            "track_id":    track_id,
            "estado":      estado,
            "mensaje":     mensaje,
            "sobre_xml":   sobre_firmado,
            "n_casos":     len(datos.casos),
            "folios_por_tipo": folios_por_tipo,
        }
    except Exception as ex:
        logger.error(f"[SET] Error enviando: {ex}", exc_info=True)
        raise HTTPException(500, f"Error enviando al SII: {ex}")


# ══════════════════════════════════════════════════════════════
# ENVIAR SOBRE — recibe XML ya generado y lo envía al SII
# El cliente generó el sobre previamente con /generar-set.
# Este endpoint solo autentica con el certificado del cliente
# y envía — no genera ni consume CAFs.
# ══════════════════════════════════════════════════════════════

class EnviarSobreInput(BaseModel):
    xml_sobre_b64: str      # EnvioBOLETA o EnvioDTE en base64
    rut_emisor:   str
    pfx_base64:   str
    pfx_password: str
    ambiente:     str = "certificacion"


@router.post("/enviar-sobre")
async def enviar_sobre_directo(
    datos: EnviarSobreInput,
    emisor: Emisor = Depends(get_emisor_by_api_key),
    db:     AsyncSession = Depends(get_db),
):
    """
    Recibe un sobre XML ya firmado y lo envía al SII — pensado tanto para
    el flujo histórico (sobre generado por el cliente con /generar-set)
    como para REINTENTAR un envío que falló en /firmar-y-enviar
    (estado "ERROR_ENVIO" → `sobre_pendiente_b64`): no vuelve a firmar
    ni consume CAF, solo autentica y envía de nuevo.

    La autenticación ante el SII usa el certificado acreditado de Yepar
    (`cert_yepar`) cuando el emisor tiene uno configurado — igual que
    /firmar-y-enviar — y cae al certificado del propio cliente solo si
    no hay uno configurado. Antes este endpoint SIEMPRE usaba el
    certificado del cliente para autenticar, lo que fallaba con
    "RutEnvia inválido" para cualquier cliente cuyo RUT no esté
    registrado como enviador ante el SII (la mayoría).
    """
    from app.services.firma_digital import FirmaDigital

    _requiere_plan_para_produccion(emisor, datos.ambiente or "certificacion")

    try:
        pfx_bytes  = _b64.b64decode(datos.pfx_base64)
        sobre_xml  = _b64.b64decode(datos.xml_sobre_b64).decode("ISO-8859-1")
    except Exception as ex:
        raise HTTPException(400, f"Error decodificando datos: {ex}")

    # Extraer rut del firmante desde el certificado
    try:
        firma        = FirmaDigital(pfx_bytes, datos.pfx_password, ambiente=datos.ambiente)
        rut_firmante = getattr(firma, "rut_certificado", None) or datos.rut_emisor
    except Exception as ex:
        raise HTTPException(400, f"Error leyendo certificado: {ex}")

    # Mismo criterio que /firmar-y-enviar: si el emisor tiene un
    # certificado acreditado de Yepar para autenticar ante el SII, se usa
    # ese (no el del cliente) — así un reintento se autentica igual que
    # el intento original.
    cert_yepar = (await db.execute(
        select(Certificado).where(
            Certificado.emisor_id == emisor.id,
            Certificado.activo == True,
        ).limit(1)
    )).scalar_one_or_none()

    if cert_yepar and cert_yepar.certificado_auth_p12:
        auth_p12     = bytes(cert_yepar.certificado_auth_p12)
        auth_pwd     = cert_yepar.certificado_auth_password
        rut_enviador = cert_yepar.rut_firmante or rut_firmante
    else:
        auth_p12     = pfx_bytes
        auth_pwd     = datos.pfx_password
        rut_enviador = rut_firmante

    sender = SIISender(ambiente=datos.ambiente)

    try:
        resultado = await sender.enviar_sobre(
            sobre_xml      = sobre_xml,
            rut_emisor     = datos.rut_emisor,
            rut_enviador   = rut_enviador,
            p12_bytes      = pfx_bytes,
            password       = datos.pfx_password,
            auth_p12_bytes = auth_p12,
            auth_password  = auth_pwd,
        )
    except Exception as ex:
        logger.error(f"[ENVIAR-SOBRE] Error: {ex}", exc_info=True)
        raise HTTPException(500, f"Error enviando al SII: {ex}")

    logger.info(f"[ENVIAR-SOBRE] track_id={resultado.get('track_id')} estado={resultado.get('estado')}")

    return {
        "ok":       resultado.get("track_id") is not None,
        "track_id": resultado.get("track_id"),
        "estado":   resultado.get("estado", "ENVIADO"),
        "mensaje":  resultado.get("mensaje", ""),
    }


# ── Libro de Ventas / Guías desde XML aprobado (flujo público con API Key) ────
# Replica el endpoint interno /v1/certificacion-libros/desde-xml pero por el
# router público, para que YeparDTE lo llame igual que /generar-set: con API Key.
#
# El método: el usuario sube el/los XML de EnvioDTE que el SII YA ACEPTÓ, y
# armamos el libro con esos documentos exactos. Es el método más confiable:
# el libro reporta lo mismo que el SII recibió, sin riesgo de discrepancias.
# Analogía: en vez de reconstruir la lista de ventas de memoria, fotocopiamos
# las boletas/facturas que ya timbró el SII y las pegamos en el libro.
@router.post("/generar-libro-desde-xml")
async def generar_libro_desde_xml_publico(
    tipo_libro:      str             = Form(...),   # ventas | guias
    natencion:       str             = Form(""),    # N° atención (solo certificación; vacío en producción)
    periodo:         str             = Form(...),   # AAAA-MM
    archivos:        list[UploadFile] = File(None),  # XML(s) de EnvioDTE aprobados (certificación)
    documentos:      str             = Form(""),    # JSON de documentos (producción, sin XML)
    fch_resol:       str             = Form("2026-04-19"),
    nro_resol:       str             = Form("0"),
    folios_anulados: str             = Form(""),    # LibroGuías: folios anulados "76,77"
    cod_aut_rec:     str             = Form(""),    # Código de reemplazo (rectificar período cerrado)
    auto_enviar:     bool            = Form(False), # True = enviar al SII; False = solo generar
    ambiente:        str             = Form("certificacion"),
    pfx_base64:      str             = Form(""),    # Certificado en base64 (stateless)
    pfx_password:    str             = Form(""),    # Password del certificado
    rut_firmante:    str             = Form(""),    # RUT del firmante
    emisor:          Emisor          = Depends(get_emisor_by_api_key),
    db:              AsyncSession    = Depends(get_db),
):
    # Reutilizamos las funciones ya probadas del libro dinámico interno
    from app.api.v1.endpoints.certificacion_libros_dinamico import (
        _parsear_dtes_desde_xml, _construir_libro_xml, _DTEFake,
    )
    from app.services.firma_digital import FirmaDigital

    _requiere_plan_para_produccion(emisor, ambiente or "certificacion")

    tipo_libro = tipo_libro.lower().strip()
    if tipo_libro not in ("ventas", "guias", "compras"):
        raise HTTPException(400, "tipo_libro debe ser: ventas | guias | compras")

    # Certificado: modo stateless (pfx_base64) o desde BD
    import base64 as _b64cert
    if pfx_base64:
        _p12_bytes = _b64cert.b64decode(pfx_base64)
        _p12_pwd   = pfx_password
        _rut_env   = rut_firmante or emisor.rut
    else:
        cert = (await db.execute(
            select(Certificado).where(Certificado.emisor_id == emisor.id,
                                       Certificado.activo == True).limit(1)
        )).scalar_one_or_none()
        if not cert or not cert.certificado_p12:
            raise HTTPException(400, "Sin certificado .p12 para firmar el libro")
        _p12_bytes = bytes(cert.certificado_p12)
        _p12_pwd   = cert.certificado_password or ""
        _rut_env   = cert.rut_firmante or emisor.rut

    # Folios anulados (solo LibroGuías): "76,77" → {76, 77}
    folios_anulados_set = set()
    for f in (folios_anulados or "").split(","):
        f = f.strip()
        if f.isdigit():
            folios_anulados_set.add(int(f))

    todos_dtes = []
    if archivos:
        # ── Modo certificación: parsear los XML de EnvioDTE subidos ──────────
        folios_vistos = set()
        for archivo in archivos:
            contenido = await archivo.read()
            try:
                dtes_xml = _parsear_dtes_desde_xml(contenido)
            except ValueError as e:
                raise HTTPException(400, f"Error en {archivo.filename}: {e}")
            for d in dtes_xml:
                key = (d["tipo_dte"], d["folio"])
                if key not in folios_vistos:
                    folios_vistos.add(key)
                    d["anulado"] = d["folio"] in folios_anulados_set
                    todos_dtes.append(_DTEFake(d))
    elif documentos:
        # ── Modo producción: documentos ya conocidos (de la BD del cliente),
        # sin necesidad de re-parsear XML. Mismo _DTEFake, mismos campos.
        import json as _json
        try:
            docs_list = _json.loads(documentos)
        except Exception as e:
            raise HTTPException(400, f"documentos no es JSON válido: {e}")
        folios_vistos = set()
        for d in docs_list:
            key = (int(d["tipo_dte"]), int(d["folio"]))
            if key not in folios_vistos:
                folios_vistos.add(key)
                d["anulado"] = bool(d.get("anulado")) or (d["folio"] in folios_anulados_set)
                todos_dtes.append(_DTEFake(d))
    else:
        raise HTTPException(400, "Debes enviar 'archivos' (XML) o 'documentos' (JSON)")

    if not todos_dtes:
        raise HTTPException(404, "No se encontraron DTEs válidos para el libro")

    todos_dtes.sort(key=lambda x: (x.tipo_dte, x.folio))

    # Metadatos según el tipo de libro
    libro_meta = {
        "ventas":  ("VENTA",  "LibroVentas"),
        "compras": ("COMPRA", "LibroCompras"),
        "guias":   ("VENTA",  "LibroGuias"),
    }
    tipo_op, libro_id = libro_meta[tipo_libro]

    logger.warning(
        f"[LIBRO-PUB] {tipo_libro} emisor={emisor.rut} natencion={natencion} "
        f"archivos={len(archivos) if archivos else 0} dtes={len(todos_dtes)}"
    )

    # Extraer RUT empresa y RUT firmante del certificado
    from app.services.firma_digital import FirmaDigital as _FD2
    if pfx_base64:
        _firma_tmp = _FD2(_p12_bytes, _p12_pwd)
        _rut_firmante_cert = getattr(_firma_tmp, "rut_certificado", None) or _rut_env
        _rut_empresa_real  = rut_firmante or emisor.rut
        emisor.rut = _rut_empresa_real
    else:
        _rut_firmante_cert = _rut_env

    xml_str = _construir_libro_xml(
        emisor        = emisor,
        dtes          = todos_dtes,
        tipo_libro    = tipo_op,
        tipo_envio_id = libro_id,
        natencion     = natencion,
        periodo       = periodo,
        fch_resol     = fch_resol,
        nro_resol     = nro_resol,
        rut_envia     = _rut_firmante_cert,
        cod_aut_rec   = (cod_aut_rec or None),
    )

    firma = FirmaDigital(_p12_bytes, _p12_pwd)
    try:
        xml_firmado = await firma.firmar_libro(xml_str)
    except Exception as e:
        logger.error(f"[LIBRO-PUB] Error firmando: {e}", exc_info=True)
        raise HTTPException(500, f"Error al firmar el libro: {e}")

    rut_limpio = emisor.rut.replace(".", "").replace("-", "")
    nombre = f"Libro{tipo_libro.capitalize()}_{natencion}_{rut_limpio}_{periodo}.xml"

    # Devolver el XML firmado en base64 para que YeparDTE lo reenvíe/descargue
    # igual que el sobre del set (mismo patrón, sin recodificar).
    libro_b64 = _b64.b64encode(xml_firmado.encode("ISO-8859-1")).decode()

    resultado_envio = None
    if auto_enviar:
        # ── Enviar el libro al SII ────────────────────────────────────────────
        # Los libros se suben al MISMO endpoint que los DTEs (DTEUpload) con el
        # mismo token. Reutilizamos SIISender.enviar_sobre, que ya sabe pedir
        # token y subir el XML. El certificado de autenticación es el de Yepar
        # (e-Sign registrado), igual que en el envío del set.
        # Analogía: el libro viaja por la misma ventanilla y con la misma
        # credencial que las facturas; solo cambia el contenido del paquete.
        sender = SIISender(ambiente=ambiente)
        try:
            # rut_emisor = empresa (rutCompany), rut_enviador = firmante (rutSender)
            _rut_empresa_libro = (rut_firmante or emisor.rut).replace(".", "").strip()
            resultado_envio = await sender.enviar_sobre(
                sobre_xml      = xml_firmado,
                rut_emisor     = _rut_empresa_libro,
                rut_enviador   = _rut_env,
                p12_bytes      = _p12_bytes,
                password       = _p12_pwd,
                auth_p12_bytes = None,
                auth_password  = None,
            )
            logger.warning(
                f"[LIBRO-PUB] Enviado {tipo_libro} track_id="
                f"{resultado_envio.get('track_id')} estado={resultado_envio.get('estado')}"
            )
        except Exception as e:
            logger.error(f"[LIBRO-PUB] Error enviando libro: {e}", exc_info=True)
            raise HTTPException(500, f"Libro generado pero falló el envío: {e}")

    return {
        "ok":           True,
        "tipo_libro":   tipo_libro,
        "natencion":    natencion,
        "periodo":      periodo,
        "dtes_incluidos": len(todos_dtes),
        "nombre":       nombre,
        "libro_xml":    xml_firmado,
        "libro_xml_b64": libro_b64,
        # Si se envió al SII, datos del envío (track_id para consultar estado)
        "enviado":      auto_enviar,
        "track_id":     (resultado_envio or {}).get("track_id"),
        "estado":       (resultado_envio or {}).get("estado"),
        "mensaje":      (resultado_envio or {}).get("mensaje"),
    }


# ── Libro de COMPRAS desde el set 4841545 (flujo público con API Key) ─────────
# A diferencia de ventas/guías, el libro de compras NO se arma con XML subidos
# (las compras son documentos que el cliente RECIBE de proveedores, no DTEs
# que él emite). Se construye con los datos del set 4841545 que el SII define
# (facturas recibidas, IVA uso común, IVA no recuperable, retención, NC tipo 60).
# Analogía: ventas es tu libreta de lo que vendiste; compras es la libreta de
# las boletas que te dieron a TI — datos distintos, de otra fuente.
@router.post("/generar-libro-compras")
async def generar_libro_compras_publico(
    natencion:    str          = Form("SET"),
    periodo:      str          = Form("2026-05"),
    auto_enviar:  bool         = Form(False),
    ambiente:     str          = Form("certificacion"),
    pfx_base64:   str          = Form(""),
    pfx_password: str          = Form(""),
    rut_firmante: str          = Form(""),
    fch_resol:    str          = Form("2026-04-19"),
    nro_resol:    str          = Form("0"),
    documentos:   str          = Form("[]"),
    # FIX RECTIFICA (2026-07-07): cuando el SII ya cerró el período
    # (Estado del Libro Tributario = "LTC - Libro Cerrado"), un envío
    # normal se rechaza con LNC. Este campo, si el usuario lo completa
    # con el código que el SII entrega para autorizar la corrección,
    # hace que el libro se genere como RECTIFICA en vez de ESPECIAL.
    cod_aut_rec:  str          = Form(""),
    emisor:       Emisor       = Depends(get_emisor_by_api_key),
    db:           AsyncSession = Depends(get_db),
):
    # Todo el cuerpo va dentro de un try que loguea el traceback COMPLETO y lo
    # devuelve en el mensaje de error. Así, si algo falla, el log y la respuesta
    # muestran la causa exacta en vez de un "Internal Server Error" sin pistas.
    _requiere_plan_para_produccion(emisor, ambiente or "certificacion")

    import traceback as _tb
    try:
        return await _generar_libro_compras_impl(
            natencion, periodo, auto_enviar, ambiente, emisor, db,
            pfx_base64=pfx_base64, pfx_password=pfx_password, rut_firmante_ext=rut_firmante,
            fch_resol=fch_resol, documentos_json=documentos, cod_aut_rec=(cod_aut_rec or None))
    except HTTPException:
        raise
    except Exception as _e:
        detalle = _tb.format_exc()
        logger.error(f"[LIBRO-COMPRAS] Error no capturado:\n{detalle}")
        # Devolver las últimas líneas del traceback en el mensaje para verlo en la UI
        ultimas = " | ".join(detalle.strip().splitlines()[-3:])
        raise HTTPException(500, f"Error libro compras: {ultimas}")


async def _generar_libro_compras_impl(
    natencion: str, periodo: str, auto_enviar: bool, ambiente: str,
    emisor: Emisor, db: AsyncSession,
    pfx_base64: str = "", pfx_password: str = "", rut_firmante_ext: str = "",
    fch_resol: str = "2026-04-19", documentos_json: str = "",
    cod_aut_rec: str | None = None,
):
    from app.api.v1.endpoints.certificacion_libro_compras import _construir_libro_xml, DOCUMENTOS as _DOCS_COMPRA
    from app.services.firma_digital import FirmaDigital
    from datetime import datetime as _dt

    # FIX PERIODO (2026-07-06): antes, esta línea REEMPLAZABA el período que
    # manda el frontend (que ya calcula el mes actual correctamente) por la
    # fecha de _DOCS_COMPRA[0] — un documento hardcodeado del PRIMER set
    # (mayo), que ya fue rechazado. Por eso, aunque enviaras hoy, el XML
    # seguía diciendo "2026-05": era un reloj pegado en la fecha del primer
    # intento. Analogía: es como si tu impresora imprimiera siempre la fecha
    # del primer documento que le diste, sin importar qué le pidas después.
    #
    # Regla correcta: el Período Tributario es el mes en que efectivamente
    # se EMITEN/DECLARAN los documentos de ESTA ronda de certificación, no
    # un dato fijo de un intento anterior. Si el SII te dio un set nuevo,
    # los documentos de ese set se fechan y declaran en el período vigente
    # (hoy), aunque el número de set/atención sea el mismo.
    #
    # Por eso: usamos SIEMPRE la fecha real de hoy, tanto para el detalle de
    # cada documento como para el Período Tributario — nunca un valor
    # hardcodeado de un archivo de un set anterior.
    _hoy_str = _dt.now().strftime("%Y-%m-%d")   # ej: "2026-07-06"
    periodo  = _hoy_str[:7]                      # ej: "2026-07"

    import base64 as _b64cert2
    if pfx_base64:
        _p12_bytes2 = _b64cert2.b64decode(pfx_base64)
        _p12_pwd2   = pfx_password
        _rut_env2   = rut_firmante_ext or emisor.rut
    else:
        cert = (await db.execute(
            select(Certificado).where(Certificado.emisor_id == emisor.id,
                                       Certificado.activo == True).limit(1)
        )).scalar_one_or_none()
        if not cert or not cert.certificado_p12:
            raise HTTPException(400, "Sin certificado .p12 para firmar el libro de compras")
        _p12_bytes2 = bytes(cert.certificado_p12)
        _p12_pwd2   = cert.certificado_password or ""
        _rut_env2   = rut_firmante_ext or emisor.rut

    rut_envia = _rut_env2
    tmst      = _dt.now().strftime("%Y-%m-%dT%H:%M:%S")

    if pfx_base64:
        from app.services.firma_digital import FirmaDigital as _FD3
        _firma_tmp2 = _FD3(_p12_bytes2, _p12_pwd2)
        _rut_firmante_cert2 = getattr(_firma_tmp2, "rut_certificado", None) or _rut_env2
        _rut_empresa_real2  = rut_firmante_ext or emisor.rut
        emisor.rut = _rut_empresa_real2
        rut_envia  = _rut_firmante_cert2
    else:
        rut_envia = _rut_env2

    # Documentos dinámicos si vienen del frontend (parseo del TXT del SII)
    # FIX FECHA (2026-07-06): "fecha" de cada documento ya NO va hardcodeada
    # a "2026-05-22" (fecha del primer set, rechazado). Usa _hoy_str, la
    # fecha real del día en que se genera este libro — así FchDoc de cada
    # detalle queda siempre coherente con el Período Tributario de arriba.
    _docs_override = None
    if documentos_json and documentos_json.strip() not in ("", "[]"):
        import json as _json
        try:
            _docs_raw = _json.loads(documentos_json)
            if _docs_raw:
                def _iva(n): return round(n * 0.19)
                _docs_override = []
                for d in _docs_raw:
                    neto = d.get("neto", 0)
                    exe  = d.get("exe", 0)
                    te   = d.get("tipo_especial")
                    if te == "iva_uso_comun":
                        # Revertido: MntIVA=0 funcionaba sin reparos
                        doc = {"tipo": d["tipo"], "folio": d["folio"], "fecha": _hoy_str,
                               "rut_doc": "76354771-K", "razon": "PROVEEDOR SA",
                               "neto": neto, "exe": exe, "iva": 0, "iva_uso_comun": _iva(neto),
                               "total": neto + _iva(neto) + exe, "tipo_especial": "iva_uso_comun"}
                    elif te == "iva_no_rec":
                        # Estructura oficial SII: MntIVA = neto*tasa COMPLETO (no 0)
                        doc = {"tipo": d["tipo"], "folio": d["folio"], "fecha": _hoy_str,
                               "rut_doc": "76354771-K", "razon": "PROVEEDOR SA",
                               "neto": neto, "exe": exe, "iva": _iva(neto), "iva_no_rec": _iva(neto),
                               "cod_iva_no_rec": 4, "total": neto + _iva(neto) + exe,
                               "tipo_especial": "iva_no_rec"}
                    elif te == "iva_ret_total":
                        # HISTORIAL DE PRUEBAS (2026-07-06) contra la
                        # revisión de set SRH del SII — vamos dejando el
                        # rastro para no repetir combinaciones ya probadas:
                        #
                        #   #  MntIVA  Campo retención      MntTotal  Resultado
                        #   1  1926    IVARetTotal           12063    Total no cuadra + IVA Ret. inadecuado
                        #   2  1926    OtrosImp (cód 40)     10137    IVA Ret. inadecuado (Total ya OK)
                        #   3  1926    IVARetTotal           10137    IVA Ret. inadecuado (igual que #2)
                        #   4  0       IVARetTotal           10137    Monto IVA no cuadra (NUEVO) + IVA Ret. inadecuado
                        #
                        # Conclusiones firmes:
                        #   - MntTotal=10137 (Neto) es correcto (#2 y #3 sin ese reparo).
                        #   - MntIVA=1926 es obligatorio (en #4 volvió un reparo nuevo).
                        #   - "IVA Retenido Total inadecuado" persiste sin importar
                        #     qué campo se use — probamos IVARetTotal U OtrosImp,
                        #     nunca los DOS a la vez. Analogía: quizás el trámite
                        #     pide dos firmas (titular y testigo), y probamos cada
                        #     una por separado en vez de juntas.
                        #
                        # PRUEBA #5: declarar la retención por AMBOS mecanismos
                        # a la vez.
                        doc = {"tipo": d["tipo"], "folio": d["folio"], "fecha": _hoy_str,
                               "rut_doc": "76354771-K", "razon": "PROVEEDOR SA",
                               "neto": neto, "exe": exe, "iva": _iva(neto),
                               "iva_ret_total": _iva(neto),
                               # CodImp=15 = "IVA retenido total" (código oficial SII
                               # para retención total del IVA en factura de compra 45/46).
                               # Antes estaba en 40, que NO existe en la tabla de códigos
                               # del SII → causaba "IVA Retenido Total inadecuado" y, al
                               # tratarlo como impuesto adicional, el reparo LBR-2 de MntTotal.
                               "otro_imp_cod": 15, "otro_imp_tasa": 19,
                               "otro_imp_monto": _iva(neto),
                               "total": neto + exe,
                               "tipo_especial": "iva_ret_total"}
                    else:
                        doc = {"tipo": d["tipo"], "folio": d["folio"], "fecha": _hoy_str,
                               "rut_doc": "76354771-K", "razon": "PROVEEDOR SA",
                               "neto": neto, "exe": exe, "iva": _iva(neto),
                               "total": neto + _iva(neto) + exe, "tipo_especial": None,
                               # FIX DOCREF (2026-07-08): si el frontend mandó a qué
                               # documento se refiere esta Nota de Crédito (viene del
                               # parseo de la observación del set), lo propagamos.
                               "tipo_doc_ref": d.get("tipo_doc_ref"),
                               "folio_doc_ref": d.get("folio_doc_ref")}
                    _docs_override.append(doc)
        except Exception as _je:
            logger.warning(f"[LIBRO-COMPRAS] Error parseando documentos_json: {_je}")

    try:
        xml_str = _construir_libro_xml(emisor, rut_envia, natencion, periodo, tmst,
                                        fch_resol=fch_resol,
                                        docs_override=_docs_override,
                                        cod_aut_rec=(cod_aut_rec or None))
    except Exception as e:
        logger.error(f"[LIBRO-COMPRAS] Error construyendo: {e}", exc_info=True)
        raise HTTPException(500, f"Error construyendo libro de compras: {e}")

    firma = FirmaDigital(_p12_bytes2, _p12_pwd2)
    try:
        xml_firmado = await firma.firmar_libro(xml_str)
    except Exception as e:
        logger.error(f"[LIBRO-COMPRAS] Error firmando: {e}", exc_info=True)
        raise HTTPException(500, f"Error al firmar el libro de compras: {e}")

    rut_limpio = emisor.rut.replace(".", "").replace("-", "")
    nombre = f"LibroCompras_{natencion}_{rut_limpio}_{periodo}.xml"
    libro_b64 = _b64.b64encode(xml_firmado.encode("ISO-8859-1")).decode()

    resultado_envio = None
    if auto_enviar:
        sender = SIISender(ambiente=ambiente)
        try:
            _rut_empresa2 = (rut_firmante_ext or emisor.rut).replace(".", "").strip()
            resultado_envio = await sender.enviar_sobre(
                sobre_xml      = xml_firmado,
                rut_emisor     = _rut_empresa2,
                rut_enviador   = _rut_empresa2,
                p12_bytes      = _p12_bytes2,
                password       = _p12_pwd2,
                auth_p12_bytes = None,
                auth_password  = None,
            )
            logger.warning(
                f"[LIBRO-COMPRAS] Enviado track_id={resultado_envio.get('track_id')} "
                f"estado={resultado_envio.get('estado')}"
            )
        except Exception as e:
            logger.error(f"[LIBRO-COMPRAS] Error enviando: {e}", exc_info=True)
            raise HTTPException(500, f"Libro generado pero falló el envío: {e}")

    return {
        "ok":            True,
        "tipo_libro":    "compras",
        "natencion":     natencion,
        "periodo":       periodo,
        "nombre":        nombre,
        "libro_xml":     xml_firmado,
        "libro_xml_b64": libro_b64,
        "enviado":       auto_enviar,
        "track_id":      (resultado_envio or {}).get("track_id"),
        "estado":        (resultado_envio or {}).get("estado"),
        "mensaje":       (resultado_envio or {}).get("mensaje"),
    }


# ── Reporte de Consumo de Folios (boletas electrónicas) ───────────────────────

class RangoFoliosIn(BaseModel):
    desde: int
    hasta: int

class ConsumoFoliosIn(BaseModel):
    tipo_documento:    int = 39
    fch_inicio:        str
    fch_final:         str
    sec_envio:         int = 1
    mnt_neto:          int = 0
    mnt_iva:           int = 0
    tasa_iva:          str = "19.00"
    mnt_exento:        int = 0
    mnt_total:         int
    cant_emitidos:     int
    cant_anulados:     int = 0
    cant_utilizados:   int
    rangos_utilizados: list[RangoFoliosIn]
    rangos_anulados:   list[RangoFoliosIn] = []
    pfx_base64:        str
    pfx_password:      str
    rut_emisor:        str
    fch_resol:         str = "2026-06-23"
    nro_resol:         str = "0"
    ambiente:          str = "certificacion"
    auto_enviar:       bool = False


class RangoFoliosIn(BaseModel):
    desde: int
    hasta: int

class ConsumoFoliosIn(BaseModel):
    tipo_documento:    int = 39
    fch_inicio:        str
    fch_final:         str
    sec_envio:         int = 1
    mnt_neto:          int = 0
    mnt_iva:           int = 0
    tasa_iva:          str = "19.00"
    mnt_exento:        int = 0
    mnt_total:         int
    cant_emitidos:     int
    cant_anulados:     int = 0
    cant_utilizados:   int
    rangos_utilizados: list[RangoFoliosIn]
    rangos_anulados:   list[RangoFoliosIn] = []
    pfx_base64:        str
    pfx_password:      str
    rut_emisor:        str
    fch_resol:         str = "2026-06-23"
    nro_resol:         str = "0"
    ambiente:          str = "certificacion"
    auto_enviar:       bool = False


@router.post("/generar-consumo-folios")
async def generar_consumo_folios(
    datos:  ConsumoFoliosIn,
    emisor: Emisor = Depends(get_emisor_by_api_key),
    db:     AsyncSession = Depends(get_db),
):
    """Genera y opcionalmente envía el Reporte de Consumo de Folios al SII.
    
    Estructura según ConsumoFolio_v10.xsd:
      ConsumoFolios
        DocumentoConsumoFolios (Caratula + Resumen, sin firma adentro)
        ds:Signature           (firma al nivel de ConsumoFolios)
    """
    from cryptography.hazmat.primitives.serialization import pkcs12 as _pkcs12
    from cryptography.hazmat.primitives import hashes as _hashes
    from cryptography.hazmat.primitives.asymmetric import padding as _pad
    from lxml import etree as _etree
    import base64 as _b64cf, hashlib as _hs
    from datetime import datetime as _dt

    _requiere_plan_para_produccion(emisor, datos.ambiente or "certificacion")

    _limpiar  = lambda r: r.replace(".", "").strip() if r else r
    rut_em    = _limpiar(datos.rut_emisor)
    p12_bytes = _b64cf.b64decode(datos.pfx_base64)

    _priv, _cert, _ = _pkcs12.load_key_and_certificates(
        p12_bytes, datos.pfx_password.encode() if datos.pfx_password else None)
    _cert_der = _cert.public_bytes(
        __import__("cryptography.hazmat.primitives.serialization",
                   fromlist=["Encoding"]).Encoding.DER)
    _cert_b64 = _b64cf.b64encode(_cert_der).decode()

    from app.services.firma_digital import FirmaDigital as _FD
    _firma_tmp = _FD(p12_bytes, datos.pfx_password)
    rut_env = _limpiar(getattr(_firma_tmp, "rut_certificado", None) or datos.rut_emisor)

    tmst = _dt.now().strftime("%Y-%m-%dT%H:%M:%S")

    NS_SII = "http://www.sii.cl/SiiDte"
    NS_DS  = "http://www.w3.org/2000/09/xmldsig#"
    NS_XSI = "http://www.w3.org/2001/XMLSchema-instance"
    doc_id = "ConsumoFolios"

    # RSAKeyValue
    _pub   = _cert.public_key()
    _nums  = _pub.public_numbers()
    _n_b64 = _b64cf.b64encode(_nums.n.to_bytes((_nums.n.bit_length()+7)//8,"big")).decode()
    _e_b64 = _b64cf.b64encode(_nums.e.to_bytes((_nums.e.bit_length()+7)//8,"big")).decode()

    # Construir árbol XML completo con lxml
    _nsmap = {None: NS_SII, "xsi": NS_XSI}
    _root  = _etree.Element(f"{{{NS_SII}}}ConsumoFolios", nsmap=_nsmap)
    _root.set("version", "1.0")
    _root.set(f"{{{NS_XSI}}}schemaLocation", NS_SII + " ConsumoFolio_v10.xsd")

    # DocumentoConsumoFolios — solo Caratula y Resumen, SIN firma adentro
    _doc = _etree.SubElement(_root, f"{{{NS_SII}}}DocumentoConsumoFolios")
    _doc.set("ID", doc_id)

    _car = _etree.SubElement(_doc, f"{{{NS_SII}}}Caratula")
    _car.set("version", "1.0")
    for _tag, _val in [
        ("RutEmisor", rut_em), ("RutEnvia", rut_env),
        ("FchResol", datos.fch_resol), ("NroResol", datos.nro_resol),
        ("FchInicio", datos.fch_inicio), ("FchFinal", datos.fch_final),
        ("SecEnvio", str(datos.sec_envio)), ("TmstFirmaEnv", tmst),
    ]:
        _etree.SubElement(_car, f"{{{NS_SII}}}{_tag}").text = _val

    _res = _etree.SubElement(_doc, f"{{{NS_SII}}}Resumen")
    for _tag, _val in [
        ("TipoDocumento", str(datos.tipo_documento)),
        ("MntNeto", str(datos.mnt_neto)), ("MntIva", str(datos.mnt_iva)),
        ("TasaIVA", "19.0"),
        ("MntExento", str(datos.mnt_exento)), ("MntTotal", str(datos.mnt_total)),
        ("FoliosEmitidos", str(datos.cant_emitidos)),
        ("FoliosAnulados", str(datos.cant_anulados)),
        ("FoliosUtilizados", str(datos.cant_utilizados)),
    ]:
        _etree.SubElement(_res, f"{{{NS_SII}}}{_tag}").text = _val

    # Agregar rangos si existen
    for _r in datos.rangos_utilizados:
        _rango = _etree.SubElement(_res, f"{{{NS_SII}}}RangoUtilizados")
        _etree.SubElement(_rango, f"{{{NS_SII}}}Inicial").text = str(_r.desde)
        _etree.SubElement(_rango, f"{{{NS_SII}}}Final").text   = str(_r.hasta)

    # Firma con el firmador Java PROBADO (el mismo de facturas y libros que el
    # SII acepta), modo firmar-cof. Se construye el XML sin firma y firmar_cof
    # cuelga la <Signature> correcta sobre el DocumentoConsumoFolios.
    _unsigned = (
        '<?xml version="1.0" encoding="ISO-8859-1"?>\n'
        + _etree.tostring(_root, encoding="unicode")
    )
    xml_firmado = await _firma_tmp.firmar_cof(_unsigned)

    xml_b64 = _b64cf.b64encode(xml_firmado.encode("ISO-8859-1")).decode()

    resultado_envio = None
    if datos.auto_enviar:
        try:
            from app.services.sii_sender import SIISender
            sender = SIISender(ambiente=datos.ambiente, fch_resol=datos.fch_resol, nro_resol=datos.nro_resol)
            resultado_envio = await sender.enviar_sobre(
                sobre_xml      = xml_firmado,
                rut_emisor     = rut_em,
                rut_enviador   = rut_env,
                p12_bytes      = p12_bytes,
                password       = datos.pfx_password,
                auth_p12_bytes = None,
                auth_password  = None,
            )
        except Exception as e:
            import traceback; traceback.print_exc()
            raise HTTPException(500, "Consumo generado pero falló el envío: " + str(e))

    return {
        "ok":      True,
        "xml":     xml_firmado,
        "xml_b64": xml_b64,
        "track_id": (resultado_envio or {}).get("track_id"),
        "estado":   (resultado_envio or {}).get("estado"),
        "mensaje":  (resultado_envio or {}).get("mensaje"),
    }


# ═══════════════════════════════════════════════════════════════════════════
#  INTERCAMBIO DE INFORMACIÓN (certificación — paso posterior a la simulación)
#  Recibe el EnvioDTE que mandó el SII y devuelve las TRES respuestas firmadas:
#  acuse de recibo, recibo de mercaderías (Ley 19.983) y resultado comercial.
# ═══════════════════════════════════════════════════════════════════════════
@router.post("/intercambio/responder")
async def intercambio_responder(
    archivo:        UploadFile = File(...),          # XML EnvioDTE recibido del SII
    pfx_base64:     str = Form(...),                 # certificado (stateless)
    pfx_password:   str = Form(...),
    rut_responde:   str = Form(...),                 # RUT de la empresa (receptor)
    nombre_contacto: str = Form(""),
    mail_contacto:  str = Form(""),
    fono_contacto:  str = Form(""),
    recinto:        str = Form("Casa Matriz"),       # recinto de recepción (Recibos)
    emisor:         Emisor = Depends(get_emisor_by_api_key),
):
    import base64 as _b64
    from app.services import intercambio as _inter

    xml_recibido = await archivo.read()
    p12_bytes = _b64.b64decode(pfx_base64)
    contacto = {"nombre": nombre_contacto, "mail": mail_contacto, "fono": fono_contacto}

    try:
        res = _inter.generar_las_tres(
            xml_recibido   = xml_recibido,
            rut_responde   = rut_responde,
            contacto       = contacto,
            nombre_envio   = archivo.filename or "ENVIO_DTE.xml",
            recinto        = recinto,
            p12_bytes      = p12_bytes,
            password       = pfx_password,
        )
    except Exception as e:
        raise HTTPException(400, f"Error generando respuestas de intercambio: {e}")

    def _b64x(s): return _b64.b64encode(s.encode("ISO-8859-1")).decode()
    return {
        "acuse_recibo_xml":  res["acuse_recibo"],
        "recibos_xml":       res["recibos"],
        "resultado_xml":     res["resultado"],
        "acuse_recibo_b64":  _b64x(res["acuse_recibo"]),
        "recibos_b64":       _b64x(res["recibos"]),
        "resultado_b64":     _b64x(res["resultado"]),
        "dtes":              res["dtes"],
    }


# ═══════════════════════════════════════════════════════════════════════════
#  COMPRAS — recepción de DTE como receptor (producción)
#
#  A diferencia de ventas (donde YeparDTEcore firma y timbra el documento que
#  la empresa emite), en compras el documento lo emitió OTRO — nosotros solo
#  necesitamos leerlo o declararlo. Por eso estos dos endpoints son las dos
#  mitades sin estado que un backend multi-tenant necesita para armar su
#  propio Libro de Compras real:
#
#    1. /api/compras/parsear-xml   — lee un EnvioDTE recibido y devuelve sus
#       documentos ya normalizados (no firma nada, no requiere certificado).
#    2. /api/libro-compras/produccion — arma y firma el XML del Libro de
#       Compras a partir de documentos que el backend YA tiene guardados
#       (no de un set de certificación cargado a mano).
#
#  Igual que el resto de la API pública: YeparDTEcore no persiste ninguno de
#  estos documentos — el dueño de esa tabla es el backend de cada cliente
#  (YeparDTE, o cualquier ERP que integre directo).
# ═══════════════════════════════════════════════════════════════════════════

@router.post("/compras/parsear-xml")
async def parsear_compra_xml(
    archivo: UploadFile = File(..., description="XML EnvioDTE recibido de un proveedor"),
    emisor:  Emisor      = Depends(get_emisor_by_api_key),
):
    """
    Recibe el XML de un EnvioDTE que llegó de un proveedor (por ejemplo,
    adjunto en un correo a la casilla de intercambio) y devuelve sus
    documentos normalizados, listos para que el backend los guarde como
    compras. No firma ni persiste nada — es una lectura, no una operación
    tributaria.

    Devuelve el mismo detalle por documento que ya usa el flujo de
    intercambio (tipo, folio, fecha, RUT emisor/receptor, monto total), más
    la razón social del emisor cuando el XML la trae en el detalle.
    """
    from app.services import intercambio as _inter

    contenido = await archivo.read()
    if not contenido:
        raise HTTPException(400, "El archivo llegó vacío")

    try:
        info = _inter.parsear_envio_recibido(contenido)
    except Exception as e:
        raise HTTPException(400, f"No se pudo leer el XML: {e}")

    if not info["dtes"]:
        raise HTTPException(404, "El XML no contiene documentos")

    def _entero(v):
        try:
            return int(float(v)) if v not in (None, "") else 0
        except (TypeError, ValueError):
            return 0

    return {
        "ok":                 True,
        "rut_emisor_envio":   info["rut_emisor_envio"],
        "rut_receptor_envio": info["rut_receptor_envio"],
        "documentos": [
            {
                "tipo_dte":       int(d["tipo"])  if d["tipo"]  else None,
                "folio":          int(d["folio"]) if d["folio"] else None,
                "fecha":          d["fch_emis"],
                "rut_emisor":     d["rut_emisor"],
                "razon_emisor":   d.get("razon_emisor") or "",
                "giro_emisor":    d.get("giro_emisor") or "",
                "rut_receptor":   d["rut_recep"],
                "monto_neto":     _entero(d.get("mnt_neto")),
                "monto_exento":   _entero(d.get("mnt_exe")),
                "monto_iva":      _entero(d.get("mnt_iva")),
                "monto_total":    _entero(d.get("mnt_total")),
                # Detalle de productos/servicios — esto es lo que NO existe en
                # el RCV del SII, solo en el XML real del documento. Lo que un
                # ERP necesita para saber qué va a recibir, no solo cuánto.
                "detalle": d.get("detalle") or [],
            }
            for d in info["dtes"]
        ],
    }


class DocumentoLibroCompras(BaseModel):
    """Un documento de compra real — datos completos, no el set fijo de
    certificación. Mismos campos que espera _xml_libro_compras."""
    tipo:           int
    folio:          int
    fecha:          str            # AAAA-MM-DD — fecha REAL de emisión del documento
    rut:            str = "66666666-6"
    razon:          str = ""
    exe:            int = 0
    neto:           int = 0
    iva:            int = 0
    tipo_especial:  str = ""       # "" | iva_uso_comun | iva_no_rec | iva_ret_total
    iva_uso_comun:  int = 0
    fct_prop:       str = "0.60"
    iva_no_rec:     int = 0
    cod_iva_no_rec: int = 9
    iva_ret_total:  int = 0
    total:          int = 0


@router.post("/libro-compras/produccion")
async def generar_libro_compras_produccion(
    periodo:      str  = Form(...),          # "AAAA-MM"
    documentos:   str  = Form(...),          # JSON: list[DocumentoLibroCompras]
    fch_resol:    str  = Form("2000-01-01"),
    nro_resol:    str  = Form("0"),
    tipo_libro:   str  = Form("ESPECIAL"),   # verificar con el SII si corresponde MENSUAL en producción
    tipo_envio:   str  = Form("TOTAL"),
    cod_aut_rec:  str  = Form(""),
    ambiente:     str  = Form("produccion"),
    auto_enviar:  bool = Form(False),
    pfx_base64:   str  = Form(...),          # certificado de la empresa (stateless)
    pfx_password: str  = Form(""),
    rut_firmante: str  = Form(""),
    rut_empresa:  str  = Form(...),          # RUT de la empresa dueña del libro (el receptor real)
    emisor:       Emisor = Depends(get_emisor_by_api_key),
):
    """
    Arma y firma el Libro de Compras de un período con documentos que el
    backend ya tiene guardados (no un set de certificación). Es el equivalente
    de /generar-libro-desde-xml pero para compras reales de producción: en vez
    de volver a parsear XML, recibe los documentos ya conocidos.

    Reutiliza tal cual el mismo constructor de XML que ya está probado en
    certificación (_xml_libro_compras) — cambia de dónde vienen los datos,
    no cómo se arma el libro.
    """
    import json as _json
    import base64 as _b64lc
    from app.api.v1.endpoints.libro_compras import LibroComprasRequest, _xml_libro_compras
    from app.services.firma_digital import FirmaDigital

    _requiere_plan_para_produccion(emisor, ambiente or "certificacion")

    try:
        docs_raw = _json.loads(documentos)
    except Exception as e:
        raise HTTPException(400, f"'documentos' no es JSON válido: {e}")
    if not docs_raw:
        raise HTTPException(400, "El libro debe tener al menos un documento")

    try:
        docs_validados = [DocumentoLibroCompras(**d) for d in docs_raw]
    except Exception as e:
        raise HTTPException(400, f"Documento inválido: {e}")

    req = LibroComprasRequest(
        emisor_id=0,   # no se usa: _xml_libro_compras solo lee los campos de abajo
        natencion="",  # el N° de atención solo existe en certificación; en producción va vacío
        periodo=periodo,
        fch_resol=fch_resol,
        nro_resol=nro_resol,
        tipo_libro=tipo_libro,
        tipo_envio=tipo_envio,
        cod_aut_rec=cod_aut_rec,
        # FIX (2026-09-01): docs_validados son instancias de
        # DocumentoLibroCompras (la clase de validación de ESTE endpoint),
        # pero LibroComprasRequest.documentos espera DocumentoCompra (la
        # clase de libro_compras.py) — dos clases pydantic distintas con
        # los mismos campos, pero pydantic v2 no acepta la instancia de una
        # como si fuera de la otra: revienta con
        # "Input should be a valid dictionary or instance of DocumentoCompra"
        # sin capturar en ningún try/except de acá arriba, así que salía
        # como 500 "Internal Server Error" genérico, sin detalle. Pasando
        # dicts (.model_dump()) en vez de las instancias, pydantic los
        # revalida igual pero sin chocar por la clase.
        documentos=[d.model_dump() for d in docs_validados],
    )

    p12_bytes = _b64lc.b64decode(pfx_base64)
    rut_envia = rut_firmante or rut_empresa

    try:
        xml_str = _xml_libro_compras(rut_empresa, rut_envia, req)
    except Exception as e:
        logger.error(f"[LIBRO-COMPRAS-PROD] Error construyendo: {e}", exc_info=True)
        raise HTTPException(500, f"Error al construir el libro: {e}")

    firma = FirmaDigital(p12_bytes, pfx_password)
    try:
        xml_firmado = await firma.firmar_libro(xml_str)
    except Exception as e:
        logger.error(f"[LIBRO-COMPRAS-PROD] Error firmando: {e}", exc_info=True)
        raise HTTPException(500, f"Error al firmar: {e}")

    rut_limpio = rut_empresa.replace(".", "").replace("-", "")
    nombre = f"LibroCompras_{rut_limpio}_{periodo}.xml"
    libro_b64 = _b64lc.b64encode(xml_firmado.encode("ISO-8859-1")).decode()

    resultado_envio = None
    if auto_enviar:
        sender = SIISender(ambiente=ambiente)
        try:
            resultado_envio = await sender.enviar_sobre(
                sobre_xml      = xml_firmado,
                rut_emisor     = rut_empresa.replace(".", "").strip(),
                rut_enviador   = rut_envia,
                p12_bytes      = p12_bytes,
                password       = pfx_password,
                auth_p12_bytes = None,
                auth_password  = None,
            )
        except Exception as e:
            logger.error(f"[LIBRO-COMPRAS-PROD] Error enviando: {e}", exc_info=True)
            raise HTTPException(500, f"Libro generado pero falló el envío: {e}")

    return {
        "ok":            True,
        "periodo":       periodo,
        "documentos":    len(docs_validados),
        "nombre":        nombre,
        "libro_xml":     xml_firmado,
        "libro_xml_b64": libro_b64,
        "enviado":       auto_enviar,
        "track_id":      (resultado_envio or {}).get("track_id"),
        "estado":        (resultado_envio or {}).get("estado"),
        "mensaje":       (resultado_envio or {}).get("mensaje"),
    }


# ══════════════════════════════════════════════════════════════
# Sincronización con el RCV del SII (compras recibidas)
# ══════════════════════════════════════════════════════════════
class SincronizarRCVRequest(BaseModel):
    periodo: str            # "AAAA-MM"
    rut_empresa: str        # "12.345.678-9"
    clave_tributaria: str


@router.post("/compras/sincronizar-sii")
async def sincronizar_compras_sii(
    body: SincronizarRCVRequest,
    emisor: Emisor = Depends(get_emisor_by_api_key),
):
    """
    Trae del Registro de Compras y Venta del SII los documentos recibidos
    (compras) del período pedido, iniciando sesión con RUT + Clave
    Tributaria. Sin estado: la clave se usa en memoria para esta consulta y
    se descarta — no queda nada guardado acá (ver services/sii_rcv.py para
    el detalle de cómo funciona y sus límites).
    """
    from app.services.sii_rcv import sync_rcv_compras, SIIRCVError

    try:
        documentos = await sync_rcv_compras(body.rut_empresa, body.clave_tributaria, body.periodo)
    except SIIRCVError as e:
        # Antes esto se perdía: el 502 quedaba en el access log de uvicorn
        # sin ningún detalle de la causa real. Este log es lo que hace falta
        # ver para saber QUÉ rechazó el SII (login, sesión, o una consulta
        # puntual del RCV) sin depender de mirar el body de la respuesta
        # en el navegador.
        logger.warning(f"[SINCRONIZAR-SII] El SII rechazó la sincronización: {e}")
        raise HTTPException(502, str(e))
    except Exception as e:
        logger.error(f"[SINCRONIZAR-SII] Error inesperado: {e}", exc_info=True)
        raise HTTPException(500, f"Error inesperado sincronizando con el SII: {e}")

    return {"ok": True, "periodo": body.periodo, "documentos": documentos}
