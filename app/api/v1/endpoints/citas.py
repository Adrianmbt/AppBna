import logging
import secrets
from datetime import date, time, datetime, timedelta, timezone
from typing import List, Optional, Union

from fastapi import APIRouter, Depends, Query, status

from app.api.v1.deps import exigir_paciente_o_staff, exigir_staff, exigir_paciente
from app.api.v1.errors import db_fail, fail, not_found
from app.core.bitacora import registrar_accion
from app.core.citab import (
    MENSAJE_SOLO_NOMINA,
    carga_familiar,
    elegibilidad_para_citab,
    es_citab,
    validar_medico_citab,
)
from app.core.database import supabase
from app.core.mail import enviar_bienvenida
from app.schemas.schemas import (
    CitaAsignar,
    CitaCancelar,
    CitaConPacienteCreate,
    CitaCreate,
    CitaDetalleResponse,
    CitaEstadoUpdate,
    CitaPosponer,
    CitaResponse,
    CitaSolicitudRequest,
    EstadoCita,
    HistoriaClinicaBase,
)
logger = logging.getLogger(__name__)
router = APIRouter(tags=["Citas Médicas"])

# Fase piloto: reservas en línea solo para el CITAB.
CITAB_CENTER_ID = 2

# Ventana horaria por centro (horas) para generar slots de 30 minutos.
HORARIOS_CENTRO: dict[int, tuple[str, str]] = {
    1: ("07:00", "17:00"),  # Clínica del Niño
    2: ("07:00", "22:00"),  # CITAB (incluye turno nocturno de pruebas)
    3: ("07:00", "16:30"),  # Clínica de la Mujer
    4: ("08:00", "16:00"),  # Centro Oncológico
    5: ("08:00", "14:00"),  # Jornadas de Salud
}
PREFIJOS_CONFIRMACION: dict[int, str] = {
    1: "NINO",
    2: "CITAB",
    3: "MUJER",
    4: "ONCO",
    5: "JORNADAS",
}


def _get_db():
    yield None


def _es_cupo_duplicado(error: Exception) -> bool:
    """True si el error lo levantó el índice único de cupo (doble reserva).

    El índice `citas_cupo_centro_uq` (migración 0027) es la garantía real:
    la comprobación previa en Python no ve dos peticiones simultáneas.
    """
    texto = str(error).lower()
    return "23505" in texto or "duplicate key" in texto


def _generar_slots(centro_id: int, fecha: date, especialidad_id: Optional[int]) -> List[str]:
    """Slots libres de 30 min para un centro/fecha, excluyendo los ya reservados.

    Las solicitudes del portal (estado 'pendiente') todavía no tienen fecha ni
    hora confirmadas, así que no bloquean cupos. En cambio, una cita pendiente
    con fecha y hora (creada en recepción o pospuesta) sí ocupa su turno.
    """
    try:
        res = (
            supabase.table("citas")
            .select("hora_inicio, estado")
            .eq("centro_id", centro_id)
            .eq("fecha_cita", fecha.isoformat())
            .not_.eq("estado", "cancelada")
            .execute()
        )
    except Exception:
        db_fail("consultar la disponibilidad")
    ocupados = {
        str(r["hora_inicio"])[:5]
        for r in (res.data or [])
        if r.get("hora_inicio")
    }

    apertura, cierre = HORARIOS_CENTRO.get(centro_id, ("08:00", "16:00"))
    inicio = datetime.strptime(apertura, "%H:%M")
    fin = datetime.strptime(cierre, "%H:%M")
    slots: List[str] = []
    while inicio <= fin:
        etiqueta = inicio.strftime("%H:%M")
        if etiqueta not in ocupados:
            slots.append(etiqueta)
        inicio += timedelta(minutes=30)
    return slots


def _upsert_paciente(paciente: HistoriaClinicaBase) -> str:
    """Busca o crea un paciente en historias_clinicas por cédula.

    No crea credenciales: el paciente define su contraseña en el portal con
    «¿Olvidaste tu contraseña?» usando su cédula y su correo. Devuelve el id.
    """
    cedula = paciente.cedula.strip()
    if not cedula.isdigit():
        fail("La cédula debe contener solo dígitos.")
    try:
        existe = (
            supabase.table("historias_clinicas")
            .select("id, cedula, numero_historia")
            .eq("cedula", cedula)
            .execute()
            .data
        )
    except Exception:
        db_fail("verificar el paciente")

    datos = paciente.model_dump(exclude_unset=True, mode="json")
    if existe:
        fila = existe[0]
        actualizables = {
            k: v
            for k, v in datos.items()
            if v is not None and k not in {"cedula", "tipo_cedula"}
        }
        if actualizables:
            try:
                supabase.table("historias_clinicas").update(actualizables).eq(
                    "id", fila["id"]
                ).execute()
            except Exception:
                db_fail("actualizar los datos del paciente")
        return fila["id"]

    registro = dict(datos)
    registro["numero_historia"] = f"HIS-{paciente.tipo_cedula.value}{cedula}"
    try:
        creado = supabase.table("historias_clinicas").insert(registro).execute()
    except Exception:
        db_fail("registrar al paciente")

    email = (registro.get("email") or "").strip()
    if email:
        enviar_bienvenida(
            registro.get("nombre_completo") or f"Paciente {cedula}",
            cedula,
            email,
        )
    return creado.data[0]["id"]


def _upsert_paciente_de_carga(carga: dict) -> str:
    """Historia clínica de una carga familiar, sin credenciales propias.

    La cédula viene de la nómina, no del formulario: se acepta tal cual (los
    menores sin cédula usan el identificador `SC-…` del sistema interno) y no
    se envía correo de bienvenida, porque quien solicita y responde es el
    titular de la carga.
    """
    cedula = (carga.get("cedula") or "").strip()
    if not cedula:
        fail("La carga familiar no tiene un identificador válido.")
    try:
        existe = (
            supabase.table("historias_clinicas")
            .select("id")
            .eq("cedula", cedula)
            .limit(1)
            .execute()
            .data
        )
    except Exception:
        db_fail("verificar la carga familiar")
    if existe:
        return existe[0]["id"]

    registro = {
        "tipo_cedula": "V",
        "cedula": cedula,
        "nombre_completo": (carga.get("nombre_completo") or "").strip(),
        "numero_historia": f"HIS-V{cedula}",
    }
    try:
        creado = supabase.table("historias_clinicas").insert(registro).execute()
    except Exception:
        db_fail("registrar la carga familiar")
    return creado.data[0]["id"]


def _es_fecha_pasada(valor) -> bool:
    """True si la fecha de la cita es anterior a hoy.

    Una cita ya pasada no se pospone ni se cancela desde el portal: se resuelve
    en recepción, donde queda registro de lo ocurrido.
    """
    if not valor:
        return False
    try:
        return date.fromisoformat(str(valor)[:10]) < date.today()
    except (TypeError, ValueError):
        return False


_HAY_POSTPUESTA: Optional[bool] = None


def _columna_postpuesta() -> bool:
    """True si la migración 0035 ya creó las columnas de postergación.

    Se consulta una sola vez por proceso para que el portal siga operando
    mientras la migración se aplica; el reinicio del backend la detecta.
    """
    global _HAY_POSTPUESTA
    if _HAY_POSTPUESTA is None:
        try:
            supabase.table("citas").select("postpuesta_portal_web").limit(1).execute()
            _HAY_POSTPUESTA = True
        except Exception:
            _HAY_POSTPUESTA = False
    return _HAY_POSTPUESTA


_HAY_CONTROL_PREVIO: Optional[bool] = None


def _columna_control_previo() -> bool:
    """True si la migración 0032 ya creó `citas.control_previo_medico`.

    Se consulta una sola vez por proceso para que el portal siga registrando
    solicitudes mientras la migración no se haya aplicado. Tras aplicarla hay
    que reiniciar el backend para que se detecte la columna.
    """
    global _HAY_CONTROL_PREVIO
    if _HAY_CONTROL_PREVIO is None:
        try:
            supabase.table("citas").select("control_previo_medico").limit(1).execute()
            _HAY_CONTROL_PREVIO = True
        except Exception:
            _HAY_CONTROL_PREVIO = False
    return _HAY_CONTROL_PREVIO


def _insertar_cita(cita: dict):
    """Inserta la solicitud tolerando que la migración 0032 no esté aplicada.

    `control_previo_medico` sólo existe desde la migración 0032. Si el
    proyecto de Supabase todavía no la tiene, el insert falla completo; se
    reintenta sin esa bandera para que el paciente no reciba un 500 mientras
    se termina de aplicar la migración.
    """
    try:
        return supabase.table("citas").insert(cita).execute()
    except Exception as error:
        if "control_previo_medico" not in str(error):
            raise
        sin_bandera = {k: v for k, v in cita.items() if k != "control_previo_medico"}
        return supabase.table("citas").insert(sin_bandera).execute()


def _generar_codigo(centro_id: int) -> str:
    prefijo = PREFIJOS_CONFIRMACION.get(centro_id, "BNA")
    anio = date.today().year
    for _ in range(5):
        codigo = f"{prefijo}-{anio}-{secrets.token_hex(4).upper()}"
        ocupado = (
            supabase.table("citas")
            .select("id")
            .eq("codigo_confirmacion", codigo)
            .execute()
            .data
        )
        if not ocupado:
            return codigo
    fail("No se pudo generar un código de confirmación único.", status.HTTP_409_CONFLICT)


@router.post("", response_model=CitaResponse, status_code=status.HTTP_201_CREATED)
@router.post("/", response_model=CitaResponse, status_code=status.HTTP_201_CREATED)
async def crear_cita(
    payload: Union[CitaConPacienteCreate, CitaCreate],
    db=Depends(_get_db),
    _: dict = Depends(exigir_staff),
) -> CitaResponse:
    """Crea una cita médica desde recepción (registra al paciente si no existe)."""
    if payload.centro_id != CITAB_CENTER_ID:
        fail(
            "La reserva de citas en línea actualmente solo está disponible para el CITAB durante esta fase.",
            status.HTTP_400_BAD_REQUEST,
        )

    try:
        centro = (
            supabase.table("clinicas")
            .select("id, nombre, activo")
            .eq("id", payload.centro_id)
            .execute()
            .data
        )
    except Exception:
        db_fail("validar el centro de salud")
    if not centro:
        not_found("Centro de salud")
    if not centro[0].get("activo", True):
        fail("Este centro de salud aún no está operativo.", status.HTTP_409_CONFLICT)

    try:
        esp = (
            supabase.table("especialidades")
            .select("id, nombre")
            .eq("id", payload.especialidad_id)
            .execute()
            .data
        )
    except Exception:
        db_fail("validar la especialidad")
    if not esp:
        not_found("Especialidad")

    if payload.fecha_cita < date.today():
        fail("La fecha de la cita no puede estar en el pasado.")

    hora_str = payload.hora_inicio.strftime("%H:%M:%S")
    try:
        ocupada = (
            supabase.table("citas")
            .select("id")
            .eq("centro_id", payload.centro_id)
            .eq("fecha_cita", payload.fecha_cita.isoformat())
            .eq("hora_inicio", hora_str)
            .not_.eq("estado", "cancelada")
            .execute()
            .data
        )
    except Exception:
        db_fail("verificar la disponibilidad del horario")
    if ocupada:
        fail(
            "Ese horario ya fue reservado. Seleccione otro.",
            status.HTTP_409_CONFLICT,
        )

    if isinstance(payload, CitaConPacienteCreate):
        paciente_id = _upsert_paciente(payload.paciente)
    else:
        paciente_id = payload.paciente_id
        try:
            existe_paciente = (
                supabase.table("historias_clinicas")
                .select("id")
                .eq("id", paciente_id)
                .execute()
                .data
            )
        except Exception:
            db_fail("validar al paciente")
        if not existe_paciente:
            not_found("Paciente")

    cita = {
        "paciente_id": paciente_id,
        "centro_id": payload.centro_id,
        "centro_salud": centro[0]["nombre"],
        "especialidad_id": payload.especialidad_id,
        "especialidad": esp[0]["nombre"],
        "fecha_cita": payload.fecha_cita.isoformat(),
        "hora_inicio": hora_str,
        "motivo": payload.motivo,
        "origen": "cita_web",
        "estado": "pendiente",
        "codigo_confirmacion": _generar_codigo(payload.centro_id),
    }
    if payload.medico_id:
        cita["medico_id"] = payload.medico_id
    try:
        creado = supabase.table("citas").insert(cita).execute()
    except Exception as error:
        if _es_cupo_duplicado(error):
            fail(
                "Ese horario acaba de ser reservado por otra persona. Seleccione otro.",
                status.HTTP_409_CONFLICT,
            )
        db_fail("registrar la cita")

    fila = creado.data[0]

    return CitaResponse(
        id=fila["id"],
        codigo_confirmacion=fila["codigo_confirmacion"],
        paciente_id=paciente_id,
        centro_id=fila["centro_id"],
        especialidad_id=fila["especialidad_id"],
        medico_id=fila.get("medico_id"),
        fecha_cita=fila["fecha_cita"],
        hora_inicio=fila["hora_inicio"],
        motivo=fila.get("motivo"),
        origen=fila.get("origen", "cita_web"),
        estado=fila.get("estado", "pendiente"),
        created_at=fila.get("created_at", datetime.now()),
    )


def _a_cita_detalle(fila: dict) -> CitaDetalleResponse:
    return CitaDetalleResponse(
        id=fila["id"],
        codigo_confirmacion=fila.get("codigo_confirmacion", ""),
        centro_id=fila.get("centro_id"),
        centro_salud=fila.get("centro_salud", ""),
        especialidad_id=fila.get("especialidad_id"),
        especialidad=fila.get("especialidad", ""),
        medico_id=fila.get("medico_id"),
        medico_nombre=fila.get("medico_nombre", ""),
        fecha_cita=fila.get("fecha_cita"),
        hora_inicio=fila.get("hora_inicio"),
        motivo=fila.get("motivo"),
        estado=fila.get("estado", "pendiente"),
        origen=fila.get("origen", "cita_web"),
        control_previo_medico=bool(fila.get("control_previo_medico", False)),
        postpuesta_portal_web=bool(fila.get("postpuesta_portal_web", False)),
        motivo_postergacion=fila.get("motivo_postergacion"),
        paciente_id=fila.get("paciente_id", ""),
        paciente_nombre=fila.get("paciente_nombre", ""),
        created_at=fila.get("created_at"),
    )


def _nombres_medicos(medico_ids) -> dict:
    """Resuelve {medico_id: 'Dr(a). Nombre Apellido'} para los IDs dados."""
    medico_ids = [m for m in (medico_ids or []) if m]
    if not medico_ids:
        return {}
    try:
        filas = (
            supabase.table("personal")
            .select("id, nombre, apellido")
            .in_("id", medico_ids)
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("consultar los médicos asignados")
    return {
        p["id"]: f"Dr(a). {p['nombre']} {p['apellido']}".strip()
        for p in filas
    }


def _anotar_medico(fila: dict) -> None:
    """Agrega fila['medico_nombre'] en sitio a partir de fila['medico_id']."""
    mid = fila.get("medico_id")
    fila["medico_nombre"] = _nombres_medicos([mid]).get(mid, "") if mid else ""


def _nombres_pacientes(paciente_ids) -> dict:
    """Resuelve {paciente_id: nombre_completo} para los IDs dados."""
    ids = [p for p in (paciente_ids or []) if p]
    if not ids:
        return {}
    try:
        filas = (
            supabase.table("historias_clinicas")
            .select("id, nombre_completo")
            .in_("id", ids)
            .execute()
            .data
            or []
        )
    except Exception:
        return {}
    return {p["id"]: p.get("nombre_completo", "") for p in filas}


def _datos_paciente(paciente_id: str) -> dict:
    """Ficha mínima del paciente (nombre y teléfono) para notificaciones."""
    try:
        filas = (
            supabase.table("historias_clinicas")
            .select("id, cedula, nombre_completo, telefono")
            .eq("id", paciente_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        return {}
    return filas[0] if filas else {}


def crear_solicitud_cita(
    payload: CitaSolicitudRequest,
    usuario: dict,
) -> CitaDetalleResponse:
    """Solicitud de cita del paciente (centro + especialidad).

    No reserva un horario ni elige fecha: crea la cita en estado 'pendiente'
    para que la recepción del centro asigne médico, fecha y hora según la
    disponibilidad real y los turnos de ese centro.

    En CITAB aplica las reglas de la clínica: sólo la nómina activa de la
    Alcaldía puede solicitarla y, si el paciente ya tenía médico tratante en
    esa especialidad, se respeta su elección (`control_previo_medico`).
    """
    paciente_id = usuario.get("paciente_id")
    if not paciente_id:
        fail(
            "Su sesión no tiene un paciente asociado. Vuelva a iniciar sesión.",
            status.HTTP_401_UNAUTHORIZED,
        )

    try:
        centro = (
            supabase.table("clinicas")
            .select("id, nombre, activo")
            .eq("id", payload.centro_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("validar el centro de salud")
    if not centro:
        not_found("Centro de salud")
    if not centro[0].get("activo", True):
        fail("Este centro de salud aún no está operativo.", status.HTTP_409_CONFLICT)

    try:
        esp = (
            supabase.table("especialidades")
            .select("id, nombre")
            .eq("id", payload.especialidad_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("validar la especialidad")
    if not esp:
        not_found("Especialidad")

    centro_fila = centro[0]
    citab = es_citab(centro_fila)
    medico_id: Optional[int] = payload.medico_id if citab else None
    if citab:
        elegible = elegibilidad_para_citab(usuario.get("cedula") or "")
        if not (elegible["es_trabajador"] or elegible["es_carga_familiar"]):
            fail(MENSAJE_SOLO_NOMINA, status.HTTP_403_FORBIDDEN)
        if payload.control_previo_medico:
            if not medico_id:
                fail(
                    "Indique el médico con el que ya lleva control en esta especialidad."
                )
            validar_medico_citab(centro_fila["id"], esp[0]["nombre"], medico_id)
        elif medico_id:
            fail(
                "Para elegir un médico tratante debe indicar que ya tenía "
                "control previo en la especialidad."
            )
    elif payload.control_previo_medico or payload.medico_id:
        fail("La selección de médico tratante sólo aplica a las citas de CITAB.")

    # Cita a nombre de una carga familiar: el titular es siempre el de la
    # sesión, y debe seguir apareciendo como titular vigente en la nómina.
    if payload.beneficiario_cedula:
        if not citab:
            fail(
                "La solicitud para una carga familiar sólo aplica a las citas de CITAB."
            )
        carga = carga_familiar(
            usuario.get("cedula") or "", payload.beneficiario_cedula
        )
        if not carga:
            fail(
                "Esa cédula no aparece como carga familiar activa de su nómina. "
                "Verifique el dato o consulte en Recursos Humanos.",
                status.HTTP_403_FORBIDDEN,
            )
        paciente_id = _upsert_paciente_de_carga(carga)

    # Evita solicitudes duplicadas mientras la anterior siga sin atender.
    try:
        pendientes = (
            supabase.table("citas")
            .select("id")
            .eq("paciente_id", paciente_id)
            .eq("centro_id", payload.centro_id)
            .eq("especialidad_id", payload.especialidad_id)
            .eq("estado", "pendiente")
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("verificar sus solicitudes pendientes")
    if pendientes:
        fail(
            "Ya tiene una solicitud pendiente para esta especialidad en este "
            "centro. Espere la confirmación de recepción.",
            status.HTTP_409_CONFLICT,
        )

    cita = {
        "paciente_id": paciente_id,
        "centro_id": payload.centro_id,
        "centro_salud": centro[0]["nombre"],
        "especialidad_id": payload.especialidad_id,
        "especialidad": esp[0]["nombre"],
        # Sin fecha ni hora: la recepción las asigna al confirmar la solicitud.
        "fecha_cita": None,
        "hora_inicio": None,
        "motivo": payload.motivo,
        "origen": "cita_web",
        "estado": "pendiente",
        "codigo_confirmacion": _generar_codigo(payload.centro_id),
        "medico_id": medico_id,
    }
    # La bandera sólo aplica a CITAB (migración 0032); los demás centros no
    # dependen de la columna nueva.
    if citab and _columna_control_previo():
        cita["control_previo_medico"] = bool(payload.control_previo_medico)
    try:
        creado = _insertar_cita(cita)
        fila = creado.data[0]
    except Exception:
        logger.exception("No se pudo registrar la solicitud de cita")
        db_fail("registrar la solicitud de cita")

    registrar_accion(
        {"rol": "paciente", "username": usuario.get("cedula", ""), "personal_id": None},
        "solicitar_cita",
        "citas",
        fila["id"],
        detalle=(
            f"{centro[0]['nombre']} — {esp[0]['nombre']} — "
            "fecha y hora por asignar en recepción"
            + (f" — médico tratante {medico_id}" if medico_id else " — sin médico asignado")
            + (
                f" — carga familiar {payload.beneficiario_cedula} "
                f"de {usuario.get('cedula', '')}"
                if payload.beneficiario_cedula
                else ""
            )
        ),
    )

    fila["paciente_nombre"] = _datos_paciente(paciente_id).get("nombre_completo", "")
    return _a_cita_detalle(fila)


@router.post(
    "/solicitar",
    response_model=CitaDetalleResponse,
    status_code=status.HTTP_201_CREATED,
)
def solicitar_cita(
    payload: CitaSolicitudRequest,
    usuario: dict = Depends(exigir_paciente),
) -> CitaDetalleResponse:
    """Solicitud de cita desde el portal del paciente.

    Delega en `crear_solicitud_cita`, compartida con `/web/citas/solicitar`.
    """
    return crear_solicitud_cita(payload, usuario)


@router.get("/mis-citas", response_model=List[CitaDetalleResponse])
def listar_mis_citas(
    usuario: dict = Depends(exigir_paciente),
) -> List[CitaDetalleResponse]:
    """Citas del paciente autenticado (sin necesidad de enviar la cédula)."""
    cedula = (usuario.get("cedula") or "").strip()
    if not cedula:
        fail("Su sesión no tiene una cédula asociada. Vuelva a iniciar sesión.", 401)
    return listar_citas_por_cedula(cedula=cedula, _=usuario)


@router.get("/solicitudes", response_model=List[CitaDetalleResponse])
def listar_solicitudes(
    centro_id: Optional[int] = Query(None, description="Filtrar por centro de salud"),
    _: dict = Depends(exigir_staff),
) -> List[CitaDetalleResponse]:
    """Solicitudes de cita pendientes, para gestión del personal de recepción."""
    try:
        consulta = supabase.table("citas").select("*").eq("estado", "pendiente")
        if centro_id:
            consulta = consulta.eq("centro_id", centro_id)
        filas = consulta.order("created_at", desc=True).limit(100).execute().data or []
    except Exception:
        db_fail("listar las solicitudes de cita")

    nombres_pacientes = _nombres_pacientes([f.get("paciente_id") for f in filas])
    nombres_medicos = _nombres_medicos([f.get("medico_id") for f in filas])
    for f in filas:
        f["paciente_nombre"] = nombres_pacientes.get(f.get("paciente_id"), "")
        f["medico_nombre"] = nombres_medicos.get(f.get("medico_id"), "")
    return [_a_cita_detalle(f) for f in filas]


@router.patch("/{cita_id}/asignar", response_model=CitaDetalleResponse)
async def asignar_cita(
    cita_id: str,
    payload: CitaAsignar,
    usuario: dict = Depends(exigir_staff),
) -> CitaDetalleResponse:
    """Confirma una solicitud asignando médico, fecha y hora.

    La usa el personal de recepción. Actualiza la cita a 'confirmada'.
    """
    try:
        fila = (
            supabase.table("citas")
            .select("*")
            .eq("id", cita_id)
            .limit(1)
            .execute()
            .data
        )
    except Exception:
        db_fail("buscar la cita")
    if not fila:
        not_found("Cita")
    cita_actual = fila[0]

    if cita_actual.get("estado") in {"cancelada", "finalizada"}:
        fail(
            "No se puede asignar una cita cancelada o finalizada.",
            status.HTTP_409_CONFLICT,
        )

    if payload.fecha_cita < date.today():
        fail("La fecha de la cita no puede estar en el pasado.")

    try:
        medico = (
            supabase.table("personal")
            .select("id, nombre, apellido, especialidad, clinica_id, cargo, estado")
            .eq("id", payload.medico_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("validar el médico asignado")
    if not medico:
        not_found("Médico")
    medico = medico[0]
    if str(medico.get("estado", "")).upper() != "ACTIVO":
        fail("El médico seleccionado no está activo.", status.HTTP_409_CONFLICT)
    if medico.get("clinica_id") and cita_actual.get("centro_id") and (
        medico["clinica_id"] != cita_actual["centro_id"]
    ):
        fail(
            "El médico no pertenece al centro de salud de la cita.",
            status.HTTP_409_CONFLICT,
        )

    hora_str = payload.hora_inicio.strftime("%H:%M:%S")
    try:
        ocupada = (
            supabase.table("citas")
            .select("id")
            .eq("centro_id", cita_actual["centro_id"])
            .eq("fecha_cita", payload.fecha_cita.isoformat())
            .eq("hora_inicio", hora_str)
            .neq("id", cita_id)
            .not_.eq("estado", "cancelada")
            .execute()
            .data
        )
    except Exception:
        db_fail("verificar la disponibilidad del horario")
    if ocupada:
        fail(
            "Ese horario ya está reservado por otra cita. Seleccione otro.",
            status.HTTP_409_CONFLICT,
        )

    actualizacion = {
        "medico_id": payload.medico_id,
        "fecha_cita": payload.fecha_cita.isoformat(),
        "hora_inicio": hora_str,
        "estado": "confirmada",
    }
    if payload.notas:
        actualizacion["observaciones_medico"] = payload.notas

    try:
        supabase.table("citas").update(actualizacion).eq("id", cita_id).execute()
    except Exception as error:
        if _es_cupo_duplicado(error):
            fail(
                "Ese horario acaba de ser reservado por otra persona. Seleccione otro.",
                status.HTTP_409_CONFLICT,
            )
        db_fail("asignar la cita")

    registrar_accion(
        usuario,
        "asignar_cita",
        "citas",
        cita_id,
        detalle=(
            f"Médico {payload.medico_id} — "
            f"{payload.fecha_cita.isoformat()} {hora_str[:5]}"
        ),
    )

    paciente = _datos_paciente(cita_actual.get("paciente_id"))

    cita_actual.update(actualizacion)
    cita_actual["paciente_nombre"] = paciente.get("nombre_completo", "")
    _anotar_medico(cita_actual)
    return _a_cita_detalle(cita_actual)


@router.get("/{codigo}", response_model=CitaDetalleResponse)
def buscar_cita(codigo: str) -> CitaDetalleResponse:
    """Busca una cita por su código de confirmación."""
    try:
        fila = (
            supabase.table("citas")
            .select("*, historias_clinicas(nombre_completo)")
            .eq("codigo_confirmacion", codigo.strip().upper())
            .limit(1)
            .execute()
            .data
        )
    except Exception:
        db_fail("buscar la cita")
    if not fila:
        not_found("Cita")
    fila = dict(fila[0])
    relacion = fila.get("historias_clinicas") or {}
    fila["paciente_nombre"] = relacion.get("nombre_completo", "") if relacion else ""
    fila.pop("historias_clinicas", None)
    _anotar_medico(fila)
    return _a_cita_detalle(fila)


@router.get("", response_model=List[CitaDetalleResponse])
@router.get("/", response_model=List[CitaDetalleResponse])
def listar_citas_por_cedula(
    cedula: str = Query(..., description="Cédula del paciente (solo dígitos)"),
    _: dict = Depends(exigir_paciente_o_staff),
) -> List[CitaDetalleResponse]:
    """Lista las citas de un paciente por su cédula."""
    try:
        paciente = (
            supabase.table("historias_clinicas")
            .select("id, nombre_completo")
            .eq("cedula", cedula)
            .limit(1)
            .execute()
            .data
        )
    except Exception:
        db_fail("buscar al paciente")
    if not paciente:
        return []
    try:
        filas = (
            supabase.table("citas")
            .select("*")
            .eq("paciente_id", paciente[0]["id"])
            .order("fecha_cita", desc=True)
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("listar las citas")
    nombres_medicos = _nombres_medicos([f.get("medico_id") for f in filas])
    for f in filas:
        f["paciente_nombre"] = paciente[0]["nombre_completo"]
        f["medico_nombre"] = nombres_medicos.get(f.get("medico_id"), "")
    return [_a_cita_detalle(f) for f in filas]


# ---------------------------------------------------------------------------
# TRANSICIONES PERMITIDAS: solo avances lógicos evitan estados incoherentes
# ---------------------------------------------------------------------------
_TRANSICIONES_VALIDAS: dict[str, set[str]] = {
    "pendiente":    {"confirmada", "cancelada"},
    "confirmada":   {"en_espera", "cancelada"},
    "en_espera":    {"en_consulta", "cancelada"},
    "en_consulta":  {"completada", "finalizada", "cancelada"},
    "completada":   {"finalizada"},
    "finalizada":   set(),   # estado terminal
    "cancelada":    set(),   # estado terminal
}


@router.patch("/{cita_id}/estado", response_model=CitaDetalleResponse)
async def actualizar_estado_cita(
    cita_id: str,
    payload: CitaEstadoUpdate,
    usuario: dict = Depends(exigir_staff),
) -> CitaDetalleResponse:
    """Actualiza el estado de una cita médica (uso exclusivo del personal).

    Valida la transición de estado y registra la acción en la bitácora.
    Estados permitidos: pendiente → confirmada → en_espera → en_consulta
                        → completada / finalizada / cancelada.
    """
    # Recuperar la cita actual
    try:
        fila = (
            supabase.table("citas")
            .select("*, historias_clinicas(nombre_completo)")
            .eq("id", cita_id)
            .limit(1)
            .execute()
            .data
        )
    except Exception:
        db_fail("buscar la cita")
    if not fila:
        not_found("Cita")

    cita_actual = fila[0]
    estado_actual = cita_actual.get("estado", "pendiente")
    nuevo_estado = payload.estado.value

    # Validar transición
    permitidos = _TRANSICIONES_VALIDAS.get(estado_actual, set())
    if nuevo_estado not in permitidos:
        fail(
            f"No se puede cambiar el estado '{estado_actual}' a '{nuevo_estado}'. "
            f"Transiciones válidas: {', '.join(permitidos) or 'ninguna (estado terminal)'}.",
            status.HTTP_409_CONFLICT,
        )

    # Construir actualización
    actualizacion: dict = {"estado": nuevo_estado}
    if payload.observaciones:
        actualizacion["observaciones_medico"] = payload.observaciones

    try:
        supabase.table("citas").update(actualizacion).eq("id", cita_id).execute()
    except Exception:
        db_fail("actualizar el estado de la cita")

    # Registrar en bitácora
    registrar_accion(
        usuario,
        "actualizar_estado_cita",
        "citas",
        cita_id,
        detalle=f"Estado: {estado_actual} → {nuevo_estado}",
    )

    # Devolver la cita actualizada con el nombre del paciente
    relacion = cita_actual.get("historias_clinicas") or {}
    cita_actual["paciente_nombre"] = relacion.get("nombre_completo", "") if relacion else ""
    cita_actual.pop("historias_clinicas", None)
    cita_actual["estado"] = nuevo_estado
    if payload.observaciones:
        cita_actual["observaciones_medico"] = payload.observaciones
    _anotar_medico(cita_actual)
    return _a_cita_detalle(cita_actual)


@router.patch("/{cita_id}/posponer", response_model=CitaDetalleResponse)
async def posponer_cita(
    cita_id: str,
    payload: CitaPosponer,
    usuario: dict = Depends(exigir_paciente),
) -> CitaDetalleResponse:
    """Devuelve la cita a recepción para que la reprograme.

    El paciente no elige la nueva fecha: al posponer, la cita queda sin fecha
    ni hora, vuelve a 'pendiente' y lleva la marca `postpuesta_portal_web`,
    para que recepción le asigne la próxima disponibilidad de su médico.
    Una cita con fecha anterior a hoy no se puede posponer desde el portal.
    """
    # Verificar que la cita existe y pertenece al paciente autenticado
    try:
        fila = (
            supabase.table("citas")
            .select("*, historias_clinicas(nombre_completo, telefono, cedula)")
            .eq("id", cita_id)
            .limit(1)
            .execute()
            .data
        )
    except Exception:
        db_fail("buscar la cita")
    if not fila:
        not_found("Cita")

    cita_actual = fila[0]

    # Solo el propio paciente puede posponer su cita
    if cita_actual.get("paciente_id") != usuario.get("paciente_id"):
        fail("Solo puede modificar sus propias citas.", status.HTTP_403_FORBIDDEN)

    # Solo se pueden posponer citas activas
    estados_posponibles = {"pendiente", "confirmada"}
    if cita_actual.get("estado") not in estados_posponibles:
        fail(
            f"Solo se pueden posponer citas en estado pendiente o confirmada. "
            f"Estado actual: '{cita_actual.get('estado')}'.",
            status.HTTP_409_CONFLICT,
        )

    # Una cita cuya fecha ya pasó se resuelve en recepción, no en el portal.
    if _es_fecha_pasada(cita_actual.get("fecha_cita")):
        fail(
            "Las citas con fecha anterior a hoy no se pueden posponer. "
            "Comuníquese con la recepción del centro.",
            status.HTTP_409_CONFLICT,
        )

    # La cita vuelve a la bandeja de recepción sin fecha ni hora: la próxima
    # disponible del médico la asigna recepción, no el paciente.
    actualizacion: dict = {
        "fecha_cita": None,
        "hora_inicio": None,
        "estado": "pendiente",
    }
    if _columna_postpuesta():
        actualizacion["postpuesta_portal_web"] = True
        actualizacion["postpuesta_en"] = datetime.now(timezone.utc).isoformat()
        if payload.motivo:
            actualizacion["motivo_postergacion"] = payload.motivo
    try:
        supabase.table("citas").update(actualizacion).eq("id", cita_id).execute()
    except Exception:
        db_fail("posponer la cita")

    # Registrar en bitácora
    registrar_accion(
        usuario,
        "posponer_cita",
        "citas",
        cita_id,
        detalle=(
            "Postergada en el portal web; recepción debe asignar la próxima "
            f"fecha disponible del médico. Motivo: {payload.motivo or 'No indicado'}"
        ),
    )

    relacion = cita_actual.get("historias_clinicas") or {}

    # Devolver la cita actualizada: sin fecha, marcada para recepción.
    cita_actual.pop("historias_clinicas", None)
    cita_actual["paciente_nombre"] = relacion.get("nombre_completo", "")
    cita_actual["fecha_cita"] = None
    cita_actual["hora_inicio"] = None
    cita_actual["estado"] = "pendiente"
    cita_actual["postpuesta_portal_web"] = True
    cita_actual["motivo_postergacion"] = payload.motivo
    _anotar_medico(cita_actual)
    return _a_cita_detalle(cita_actual)


@router.patch("/{cita_id}/cancelar", response_model=CitaDetalleResponse)
async def cancelar_cita(
    cita_id: str,
    payload: CitaCancelar,
    usuario: dict = Depends(exigir_paciente),
) -> CitaDetalleResponse:
    """Permite al paciente cancelar su propia cita.

    Solo se pueden cancelar citas en estado 'pendiente', 'confirmada' o
    'en_espera'. La cancelación es terminal: libera el cupo para otros
    pacientes y registra la acción en la bitácora.
    """
    # Verificar que la cita existe y pertenece al paciente autenticado
    try:
        fila = (
            supabase.table("citas")
            .select("*, historias_clinicas(nombre_completo, telefono)")
            .eq("id", cita_id)
            .limit(1)
            .execute()
            .data
        )
    except Exception:
        db_fail("buscar la cita")
    if not fila:
        not_found("Cita")

    cita_actual = fila[0]

    # Solo el propio paciente puede cancelar su cita
    if cita_actual.get("paciente_id") != usuario.get("paciente_id"):
        fail("Solo puede modificar sus propias citas.", status.HTTP_403_FORBIDDEN)

    # Solo se cancelan citas activas
    estados_cancelables = {"pendiente", "confirmada", "en_espera"}
    if cita_actual.get("estado") not in estados_cancelables:
        fail(
            f"Solo se pueden cancelar citas en estado pendiente, confirmada o "
            f"en espera. Estado actual: '{cita_actual.get('estado')}'.",
            status.HTTP_409_CONFLICT,
        )

    # Una cita con fecha anterior a hoy no se elimina desde el portal.
    if _es_fecha_pasada(cita_actual.get("fecha_cita")):
        fail(
            "Las citas con fecha anterior a hoy no se pueden cancelar desde "
            "el portal. Comuníquese con la recepción del centro.",
            status.HTTP_409_CONFLICT,
        )

    # Aplicar la cancelación
    actualizacion: dict = {"estado": "cancelada"}
    if payload.motivo:
        actualizacion["observaciones_medico"] = payload.motivo

    try:
        supabase.table("citas").update(actualizacion).eq("id", cita_id).execute()
    except Exception:
        db_fail("cancelar la cita")

    # Registrar en bitácora
    registrar_accion(
        usuario,
        "cancelar_cita",
        "citas",
        cita_id,
        detalle=f"Motivo: {payload.motivo or 'No especificado'}",
    )

    relacion = cita_actual.get("historias_clinicas") or {}

    # Devolver la cita actualizada
    cita_actual.pop("historias_clinicas", None)
    cita_actual["paciente_nombre"] = relacion.get("nombre_completo", "")
    cita_actual["estado"] = "cancelada"
    _anotar_medico(cita_actual)
    return _a_cita_detalle(cita_actual)
