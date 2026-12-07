"""Endpoints del flujo guiado del portal web de citas.

Se montan dos veces en `app/main.py`:

- `/api/v1/web/...`: prefijo que usa el frontend (igual que el resto de la API).
- `/api/web/...`: alias corto, por si el formulario o un cliente externo lo
  consume con esa ruta.

La lógica de negocio vive en `app/core/citab.py` (nómina y médicos) y en
`crear_solicitud_cita` (validaciones + inserción), compartida con
`/api/v1/citas/solicitar`.
"""

from typing import List

from fastapi import APIRouter, Depends, Query, status

from app.api.v1.deps import exigir_paciente
from app.api.v1.endpoints.citas import crear_solicitud_cita
from app.core.citab import (
    cargas_familiares,
    elegibilidad_para_citab,
    medicos_de_especialidad,
    obtener_centro,
)
from app.schemas.schemas import (
    CargaFamiliarResponse,
    CitaDetalleResponse,
    CitaSolicitudRequest,
    ElegibilidadCitabResponse,
    MedicoCitabResponse,
)

router = APIRouter(tags=["Portal Web · Citas"])


@router.get(
    "/pacientes/elegibilidad-citab",
    response_model=ElegibilidadCitabResponse,
)
def elegibilidad_citab(
    cedula: str = Query(
        ...,
        min_length=1,
        description="Cédula del paciente (con o sin V-/puntos)",
    ),
) -> ElegibilidadCitabResponse:
    """¿La cédula puede solicitar cita en CITAB?

    Se consulta sin autenticación porque el formulario lo necesita antes de
    crear la cuenta; sólo revela si la cédula está en la nómina como
    trabajador o como carga familiar activa, y su cargo o titular.
    """
    return ElegibilidadCitabResponse(**elegibilidad_para_citab(cedula))


@router.get(
    "/pacientes/mis-cargas",
    response_model=List[CargaFamiliarResponse],
)
def mis_cargas_familiares(
    usuario: dict = Depends(exigir_paciente),
) -> List[CargaFamiliarResponse]:
    """Cargas familiares vigentes del titular autenticado.

    Alimenta el selector «¿Para quién es la cita?» de CITAB. Las cargas se
    publican en `nomina_beneficiarios` desde la nómina de la Alcaldía; el
    titular sale siempre de la sesión, no del formulario.
    """
    return [
        CargaFamiliarResponse(**carga)
        for carga in cargas_familiares(usuario.get("cedula") or "")
    ]


@router.get(
    "/clinicas/{clinica_id}/medicos",
    response_model=List[MedicoCitabResponse],
)
def listar_medicos_de_la_clinica(
    clinica_id: int,
    especialidad: str = Query(
        ...,
        min_length=2,
        description="Nombre de la especialidad elegida",
    ),
) -> List[MedicoCitabResponse]:
    """Médicos activos del centro para poblar el selector de médico tratante."""
    obtener_centro(clinica_id)  # 404 si el centro no existe
    return [
        MedicoCitabResponse(**medico)
        for medico in medicos_de_especialidad(clinica_id, especialidad)
    ]


@router.post(
    "/citas/solicitar",
    response_model=CitaDetalleResponse,
    status_code=status.HTTP_201_CREATED,
)
def solicitar_cita_web(
    payload: CitaSolicitudRequest,
    usuario: dict = Depends(exigir_paciente),
) -> CitaDetalleResponse:
    """Solicitud de cita desde el portal web (centro + especialidad).

    Si el centro es CITAB valida la nómina y la coherencia entre
    `control_previo_medico` y `medico_id`.
    """
    return crear_solicitud_cita(payload, usuario)
