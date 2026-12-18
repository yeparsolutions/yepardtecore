# app/api/v1/endpoints/certificacion_autogestionada.py
# ══════════════════════════════════════════════════════════════
# Certificación SII self-service — para el desarrollador que NO
# quiere que Yepar certifique su RUT por él.
#
# Al contratar (ver /emisores/registro-desarrollador), cada emisor
# recibe un link único "/certificar/{token}". Ese token (no la
# api_key) identifica al emisor en todos los endpoints de acá, y
# deja de funcionar automáticamente apenas certificacion_estado
# pasa a "certificado" (ver validar_token_certificacion).
#
# Analogía: es la "sala de certificación" propia de cada emisor —
# entra con su link, deja su certificado y su CAF de certificación,
# y desde ahí reutiliza el MISMO motor dinámico que ya certificó a
# Yepar Solutions (certificacion_dinamica, certificacion_boletas,
# certificacion_libros_dinamico) — nada de eso se reescribe acá.
# ══════════════════════════════════════════════════════════════

import logging
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from datetime import datetime, timezone

from app.db.base import get_db
from app.models.emisor import Emisor
from app.models.certificado import Certificado
from app.models.caf import CAF
from app.core.security import validar_token_certificacion
from app.api.v1.endpoints.certificados import subir_certificado
from app.api.v1.endpoints.caf import cargar_caf_archivo

logger = logging.getLogger("yepardtecore.cert_autogestionada")
router = APIRouter(prefix="/mi-certificacion", tags=["Certificación SII — self-service"])


@router.get("/{token}/estado")
async def estado_certificacion(
    token: str,
    db: AsyncSession = Depends(get_db),
    emisor: Emisor = Depends(validar_token_certificacion),
):
    """
    Estado de avance para pintar el wizard — qué le falta a este emisor
    antes de poder arrancar con los sets de certificación del SII.
    """
    cert = (await db.execute(
        select(Certificado).where(Certificado.emisor_id == emisor.id, Certificado.activo == True)
    )).scalar_one_or_none()
    caf_cert = (await db.execute(
        select(CAF).where(CAF.emisor_id == emisor.id, CAF.ambiente == "certificacion")
    )).scalars().all()

    return {
        "razon_social": emisor.razon_social,
        "rut":          emisor.rut,
        "estado":       emisor.certificacion_estado,
        "certificado_cargado": cert is not None,
        "certificado_vence":   cert.fecha_vencimiento.strftime("%Y-%m-%d") if (cert and cert.fecha_vencimiento) else None,
        "cafs_cargados": [
            {"tipo_dte": c.tipo_dte, "disponibles": c.folios_disponibles} for c in caf_cert
        ],
    }


@router.post("/{token}/certificado")
async def subir_certificado_autogestionado(
    token: str,
    password: str = Form(...),
    archivo: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    emisor: Emisor = Depends(validar_token_certificacion),
):
    """Sube el certificado digital (.p12/.pfx) del emisor dueño del link."""
    resultado = await subir_certificado(
        emisor_id=emisor.id, password=password, archivo=archivo,
        db=db, emisor_auth=emisor,
    )
    if emisor.certificacion_estado == "pendiente":
        emisor.certificacion_estado = "en_proceso"
        await db.commit()
    return resultado


@router.post("/{token}/caf")
async def subir_caf_autogestionado(
    token: str,
    ambiente: str = Form("certificacion"),
    archivo: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    emisor: Emisor = Depends(validar_token_certificacion),
):
    """Sube un CAF de certificación del emisor dueño del link."""
    # El CAF que importa en este wizard es siempre el de certificación —
    # un link de certificación no debe poder cargar folios de producción.
    resultado = await cargar_caf_archivo(
        emisor_id=emisor.id, ambiente="certificacion", archivo=archivo,
        db=db, emisor_auth=emisor,
    )
    if emisor.certificacion_estado == "pendiente":
        emisor.certificacion_estado = "en_proceso"
        await db.commit()
    return resultado
