"""Reglas operativas de la Clínica de los Trabajadores (CITAB).

El portal público guarda sus citas en Supabase. La nómina de la Alcaldía se
publica en `nomina_trabajadores` (espejo de solo lectura de la tabla
`empleados` del sistema interno, migración 0033), y el agente
`scripts/sincronizar_interno.py` la refresca cada vez que Recursos Humanos la
actualiza: un trabajador es elegible cuando `activo` y `vigente` son TRUE.
Si esa tabla aún no está publicada, `es_trabajador_activo` cae al respaldo de
la nómina del centro (`personal`, columna `estado = 'ACTIVO'`).

Dos reglas que no viven en el esquema:

A) Sólo la nómina activa de la Alcaldía puede solicitar cita en CITAB.
B) En CITAB el paciente conserva a su médico tratante: si ya llevaba control
   con un especialista del área, la solicitud viaja con su `medico_id`; si es
   primera vez, viaja sin médico y recepción lo asigna junto a fecha y hora.
"""

import re
import unicodedata
from typing import Dict, List, Optional

from fastapi import status

from app.api.v1.errors import db_fail, fail, not_found
from app.core.database import supabase

CODIGO_CITAB = "CLN-CITAB"

MENSAJE_SOLO_NOMINA = (
    "CITAB es exclusivo para trabajadores activos de la Alcaldía (Nómina) "
    "y sus cargas familiares registradas."
)


def _normalizar(texto: str) -> str:
    """Minúsculas sin tildes, para comparar especialidades y nombres."""
    descompuesto = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in descompuesto if not unicodedata.combining(c)).strip().lower()


def solo_digitos(cedula: str) -> str:
    return re.sub(r"\D", "", cedula or "")


def _candidatos_cedula(digitos: str) -> List[str]:
    """Formas en que la cédula puede estar guardada en `personal`."""
    return [digitos, f"V-{digitos}", f"V{digitos}", f"E-{digitos}", f"VE-{digitos}"]


def obtener_centro(centro_id: int) -> dict:
    """Fila de `clinicas` o 404 si el centro no existe."""
    try:
        filas = (
            supabase.table("clinicas")
            .select("id, nombre, codigo, activo")
            .eq("id", centro_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("validar el centro de salud")
    if not filas:
        not_found("Centro de salud")
    return filas[0]


def es_citab(centro: dict) -> bool:
    """True si la fila de `clinicas` es la Clínica de los Trabajadores."""
    if (centro.get("codigo") or "").strip().upper() == CODIGO_CITAB:
        return True
    return "citab" in _normalizar(centro.get("nombre", ""))


def _trabajador_en_nomina(digitos: str) -> Optional[Dict[str, Optional[str]]]:
    """Elegibilidad según la nómina de la Alcaldía publicada en Supabase.

    Devuelve `None` cuando la tabla espejo no existe todavía (migración 0033
    sin aplicar) o existe pero aún no se ha cargado (0 filas), para que el
    llamador use el respaldo de `personal`. Una tabla vacía no significa
    "nadie trabaja aquí": significa "la nómina todavía no se publicó".
    """
    try:
        total = (
            supabase.table("nomina_trabajadores")
            .select("cedula", count="exact")
            .limit(1)
            .execute()
            .count
        )
    except Exception:
        return None
    if not total:
        return None

    try:
        filas = (
            supabase.table("nomina_trabajadores")
            .select("cedula, nombre_completo, cargo, ente, activo, vigente")
            .eq("cedula", digitos)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        return None

    if not filas:
        # La nómina se publica completa: si la cédula no está, no es
        # trabajador (ya no pertenece a la Alcaldía).
        return {"es_trabajador": False, "ente": None}

    fila = filas[0]
    elegible = bool(fila.get("activo")) and fila.get("vigente") is not False
    if not elegible:
        return {"es_trabajador": False, "ente": None}
    return {"es_trabajador": True, "ente": fila.get("ente") or fila.get("cargo")}


def es_trabajador_activo(cedula: str) -> Dict[str, Optional[str]]:
    """Elegibilidad para CITAB: {es_trabajador, ente}.

    Consulta primero la nómina de la Alcaldía (`nomina_trabajadores`); si esa
tabla aún no está publicada usa la nómina del centro (`personal`).

    `ente` es la dependencia con la que aparece en la nómina; se usa solo como
dato informativo en el portal.
    """
    digitos = solo_digitos(cedula)
    if not digitos:
        return {"es_trabajador": False, "ente": None}

    desde_nomina = _trabajador_en_nomina(digitos)
    if desde_nomina is not None:
        return desde_nomina

    try:
        filas = (
            supabase.table("personal")
            .select("id, cedula, nombre, apellido, cargo, estado")
            .in_("cedula", _candidatos_cedula(digitos))
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("verificar la nómina")

    for fila in filas:
        if solo_digitos(fila.get("cedula", "")) != digitos:
            continue
        if (fila.get("estado") or "").strip().upper() == "ACTIVO":
            return {"es_trabajador": True, "ente": fila.get("cargo") or None}
    return {"es_trabajador": False, "ente": None}


def _cedula_de_carga(cedula: str) -> str:
    """Cédula utilizable como paciente para una carga familiar.

    Los menores sin cédula usan en el sistema interno un identificador
    `SC-<titular>-<orden>`; ese valor se conserva intacto porque es único y
    es el que la nómina publica. El resto se reduce a dígitos (la nómina
    guarda algunas cédulas con puntos).
    """
    limpia = (cedula or "").strip()
    if limpia.upper().startswith("SC-"):
        return limpia.upper()
    return solo_digitos(limpia) or limpia


def cargas_familiares(cedula_titular: str) -> List[dict]:
    """Cargas familiares vigentes de un trabajador (`nomina_beneficiarios`).

    Sólo devuelve las que siguen activas y vigentes en la nómina publicada. Si
    la migración 0034 aún no está aplicada o la tabla está vacía, devuelve una
    lista vacía: el portal simplemente no ofrece el selector de beneficiarios.
    """
    digitos = solo_digitos(cedula_titular)
    if not digitos:
        return []
    try:
        filas = (
            supabase.table("nomina_beneficiarios")
            .select("cedula, nombre_completo, parentesco, activo, vigente")
            .eq("titular_cedula", digitos)
            .order("nombre_completo")
            .execute()
            .data
            or []
        )
    except Exception:
        return []

    cargas: List[dict] = []
    for fila in filas:
        if not fila.get("activo") or fila.get("vigente") is False:
            continue
        cedula = _cedula_de_carga(fila.get("cedula") or "")
        if not cedula:
            continue
        cargas.append(
            {
                "cedula": cedula,
                "nombre_completo": (fila.get("nombre_completo") or "").strip(),
                "parentesco": (fila.get("parentesco") or "").strip().title(),
            }
        )
    return cargas


def carga_familiar(cedula_titular: str, cedula_carga: str) -> Optional[dict]:
    """Carga familiar concreta del titular, o `None` si no le pertenece.

    Se compara en Python para no depender del formato en que la nómina guarda
    la cédula (con o sin puntos). El titular se toma siempre de la sesión, así
    que nadie puede solicitar citas a nombre de la carga de otro trabajador.
    """
    buscada = _cedula_de_carga(cedula_carga)
    if not buscada:
        return None
    for carga in cargas_familiares(cedula_titular):
        if carga["cedula"] == buscada:
            return carga
    return None


def es_carga_familiar_registrada(cedula: str) -> Optional[dict]:
    """Carga familiar activa que puede pedir su propia cita en CITAB.

    Los beneficiarios con cédula pueden crear su cuenta en el portal y
    solicitar la cita directamente. Los menores sin cédula (ID `SC-...`) no
    se registran: su cita la pide el titular desde «Para un familiar».
    """
    digitos = solo_digitos(cedula)
    if not digitos:
        return None
    try:
        filas = (
            supabase.table("nomina_beneficiarios")
            .select("cedula, nombre_completo, parentesco, titular_cedula, activo, vigente")
            .eq("cedula", digitos)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        return None
    if not filas:
        return None
    fila = filas[0]
    if not fila.get("activo") or fila.get("vigente") is False:
        return None
    return fila


def elegibilidad_para_citab(cedula: str) -> dict:
    """Quién puede pedir cita en CITAB.

    Dos vías, ambas de la nómina de la Alcaldía:

    - el trabajador activo pide para sí (y para sus cargas desde el portal);
    - la carga familiar con cédula que se registró como paciente pide su cita.

    Devuelve `es_trabajador`, `es_carga_familiar`, `titular_cedula` y `ente`.
    """
    trabajador = es_trabajador_activo(cedula)
    if trabajador.get("es_trabajador"):
        return {
            "es_trabajador": True,
            "ente": trabajador.get("ente"),
            "es_carga_familiar": False,
            "titular_cedula": None,
        }

    carga = es_carga_familiar_registrada(cedula)
    if carga:
        return {
            "es_trabajador": False,
            "ente": None,
            "es_carga_familiar": True,
            "titular_cedula": (carga.get("titular_cedula") or "").strip() or None,
        }

    return {
        "es_trabajador": False,
        "ente": None,
        "es_carga_familiar": False,
        "titular_cedula": None,
    }


def medicos_de_especialidad(centro_id: int, especialidad: str) -> List[dict]:
    """Médicos activos del centro para una especialidad, por apellido."""
    nombre = (especialidad or "").strip()
    if not nombre:
        fail("Indique la especialidad para listar sus médicos.")

    try:
        filas = (
            supabase.table("personal")
            .select("id, nombre, apellido, especialidad, cargo, estado, clinica_id")
            .eq("clinica_id", centro_id)
            .ilike("especialidad", nombre)
            # Sólo especialistas: la nómina del centro también incluye
            # enfermería, farmacia y administración con "especialidad" propia.
            .ilike("cargo", "%médic%")
            .order("apellido")
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("consultar los médicos del centro")

    return [
        {
            "id": fila["id"],
            "nombre_completo": f"Dr(a). {fila.get('nombre', '')} {fila.get('apellido', '')}".strip(),
            "especialidad": fila.get("especialidad") or "",
            "cargo": fila.get("cargo") or "",
        }
        for fila in filas
        if (fila.get("estado") or "").strip().upper() == "ACTIVO"
    ]


def validar_medico_citab(centro_id: int, especialidad: str, medico_id: int) -> dict:
    """Comprueba que el médico tratante elegido atiende esa especialidad en CITAB."""
    try:
        filas = (
            supabase.table("personal")
            .select("id, nombre, apellido, especialidad, cargo, estado, clinica_id")
            .eq("id", medico_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        db_fail("validar el médico tratante")
    if not filas:
        fail("El médico seleccionado no existe.", status.HTTP_404_NOT_FOUND)

    medico = filas[0]
    if (medico.get("estado") or "").strip().upper() != "ACTIVO":
        fail("El médico seleccionado no está activo.", status.HTTP_409_CONFLICT)
    if "medic" not in _normalizar(medico.get("cargo", "")):
        fail(
            "El especialista seleccionado no es un médico de la clínica.",
            status.HTTP_409_CONFLICT,
        )
    if medico.get("clinica_id") != centro_id:
        fail(
            "El médico seleccionado no atiende en este centro de salud.",
            status.HTTP_409_CONFLICT,
        )
    if _normalizar(medico.get("especialidad", "")) != _normalizar(especialidad):
        fail(
            "El médico seleccionado no pertenece a la especialidad elegida.",
            status.HTTP_409_CONFLICT,
        )
    return medico
