#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
 MONITOR DE TONER - Impresoras de red
================================================================================
 Lee el nivel de toner de las impresoras de la red y avisa cuando alguna
 necesita reposicion. Reconoce Ricoh, Brother, Kyocera, HP, Canon, Epson,
 Lexmark, Xerox y cualquier otra que implemente el estandar Printer-MIB.

 Metodo principal : SNMP v1/v2c  (Printer-MIB, RFC 3805)
 Metodo respaldo  : Web Image Monitor (HTTP)

 NO requiere instalar nada con pip: usa solo la libreria estandar de Python.

 Uso rapido:
     python monitor_toner.py --config impresoras.json
     python monitor_toner.py --ip 192.168.1.50            (prueba una sola)
     python monitor_toner.py --descubrir 192.168.1.0/24   (buscar impresoras)
     python monitor_toner.py --config impresoras.json --demonio

 Codigos de salida (utiles para Zabbix / Nagios / Task Scheduler):
     0 = todo OK      1 = hay avisos      2 = hay criticos      3 = error
================================================================================
"""

import argparse
import csv
import html
import json
import os
import random
import re
import smtplib
import socket
import sys
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate

__version__ = "1.2"

# ==============================================================================
#  SECCION 1 - Cliente SNMP minimo (v1 / v2c), sin dependencias externas
# ==============================================================================
# Implementa codificacion/decodificacion BER y las operaciones GET y GETNEXT,
# que es todo lo que se necesita para leer el Printer-MIB.

# --- Etiquetas BER / ASN.1 ---
T_INTEGER = 0x02
T_OCTETSTR = 0x04
T_NULL = 0x05
T_OID = 0x06
T_SEQUENCE = 0x30
T_IPADDR = 0x40
T_COUNTER32 = 0x41
T_GAUGE32 = 0x42
T_TIMETICKS = 0x43
T_OPAQUE = 0x44
T_COUNTER64 = 0x46
T_NOSUCHOBJECT = 0x80
T_NOSUCHINSTANCE = 0x81
T_ENDOFMIBVIEW = 0x82

PDU_GET = 0xA0
PDU_GETNEXT = 0xA1
PDU_RESPONSE = 0xA2


class SNMPError(Exception):
    """Error de comunicacion o de protocolo SNMP."""


class SNMPTimeout(SNMPError):
    """El equipo no respondio: apagado, sin red, o SNMP deshabilitado."""


class _EndOfMib:
    """Marcador: se llego al final del subarbol."""
    def __repr__(self):
        return "<endOfMibView>"


class _NoSuchObject:
    def __repr__(self):
        return "<noSuchObject>"


def _enc_len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag, value):
    return bytes([tag]) + _enc_len(len(value)) + value


def _enc_int(v):
    """Entero con signo, en la minima cantidad de bytes (BER)."""
    length = max(1, (v.bit_length() + 8) // 8)
    while True:
        try:
            b = v.to_bytes(length, "big", signed=True)
            break
        except OverflowError:
            length += 1
    while len(b) > 1 and (
        (b[0] == 0x00 and b[1] < 0x80) or (b[0] == 0xFF and b[1] >= 0x80)
    ):
        b = b[1:]
    return _tlv(T_INTEGER, b)


def _enc_oid(oid):
    parts = [int(x) for x in oid.strip(".").split(".")]
    if len(parts) < 2:
        raise SNMPError("OID invalido: %s" % oid)
    out = bytearray([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        if p < 0x80:
            out.append(p)
        else:
            stack = []
            while p:
                stack.append(p & 0x7F)
                p >>= 7
            stack.reverse()
            for i, s in enumerate(stack):
                out.append(s | (0x80 if i < len(stack) - 1 else 0x00))
    return _tlv(T_OID, bytes(out))


def _dec_oid(b):
    if not b:
        return ""
    parts = [b[0] // 40, b[0] % 40]
    val = 0
    for byte in b[1:]:
        val = (val << 7) | (byte & 0x7F)
        if not byte & 0x80:
            parts.append(val)
            val = 0
    return ".".join(str(p) for p in parts)


def _read_tlv(data, i):
    """Devuelve (tag, contenido, indice_siguiente)."""
    if i + 2 > len(data):
        raise SNMPError("Respuesta SNMP truncada")
    tag = data[i]
    i += 1
    ln = data[i]
    i += 1
    if ln & 0x80:
        n = ln & 0x7F
        ln = int.from_bytes(data[i:i + n], "big")
        i += n
    end = i + ln
    if end > len(data):
        raise SNMPError("Respuesta SNMP truncada")
    return tag, data[i:end], end


def _dec_value(tag, raw):
    if tag == T_INTEGER:
        return int.from_bytes(raw, "big", signed=True)
    if tag in (T_COUNTER32, T_GAUGE32, T_TIMETICKS, T_COUNTER64):
        return int.from_bytes(raw, "big", signed=False)
    if tag == T_OCTETSTR:
        for enc in ("utf-8", "latin-1"):
            try:
                return raw.decode(enc).strip("\x00").strip()
            except UnicodeDecodeError:
                continue
        return raw.hex()
    if tag == T_OID:
        return _dec_oid(raw)
    if tag == T_IPADDR:
        return ".".join(str(b) for b in raw)
    if tag == T_NULL:
        return None
    if tag == T_ENDOFMIBVIEW:
        return _EndOfMib()
    if tag in (T_NOSUCHOBJECT, T_NOSUCHINSTANCE):
        return _NoSuchObject()
    return raw


def _build_request(community, oids, pdu_tag, req_id, version):
    varbinds = b"".join(_tlv(T_SEQUENCE, _enc_oid(o) + _tlv(T_NULL, b"")) for o in oids)
    pdu = _tlv(
        pdu_tag,
        _enc_int(req_id) + _enc_int(0) + _enc_int(0) + _tlv(T_SEQUENCE, varbinds),
    )
    ver = 0 if version == 1 else 1  # 0 = v1, 1 = v2c
    return _tlv(T_SEQUENCE, _enc_int(ver) + _tlv(T_OCTETSTR, community.encode()) + pdu)


def _parse_response(data, expect_id):
    _, body, _ = _read_tlv(data, 0)
    i = 0
    _, _, i = _read_tlv(body, i)            # version
    _, _, i = _read_tlv(body, i)            # community
    tag, pdu, i = _read_tlv(body, i)
    if tag != PDU_RESPONSE:
        raise SNMPError("PDU inesperada: 0x%02X" % tag)
    j = 0
    t, raw, j = _read_tlv(pdu, j)
    req_id = _dec_value(t, raw)
    t, raw, j = _read_tlv(pdu, j)
    err_status = _dec_value(t, raw)
    t, raw, j = _read_tlv(pdu, j)
    err_index = _dec_value(t, raw)
    if req_id != expect_id:
        raise SNMPError("request-id no coincide")
    if err_status != 0:
        errores = {
            1: "tooBig", 2: "noSuchName", 3: "badValue",
            4: "readOnly", 5: "genErr",
        }
        raise SNMPError(
            "El equipo respondio error %s (indice %s)"
            % (errores.get(err_status, err_status), err_index)
        )
    t, vbs, _ = _read_tlv(pdu, j)
    out, k = [], 0
    while k < len(vbs):
        _, vb, k = _read_tlv(vbs, k)
        m = 0
        t1, raw1, m = _read_tlv(vb, m)
        t2, raw2, m = _read_tlv(vb, m)
        out.append((_dec_oid(raw1), _dec_value(t2, raw2)))
    return out


class SNMPClient:
    """Cliente SNMP muy liviano. Solo GET y GETNEXT sobre UDP."""

    def __init__(self, host, community="public", port=161, timeout=3.0,
                 retries=2, version=2):
        self.host = host
        self.community = community
        self.port = port
        self.timeout = timeout
        self.retries = retries
        self.version = version
        self._id = random.randint(1, 0x7FFFFF)

    def _next_id(self):
        self._id = (self._id + 1) & 0x7FFFFFFF
        return self._id

    def _exchange(self, oids, pdu_tag):
        req_id = self._next_id()
        pkt = _build_request(self.community, oids, pdu_tag, req_id, self.version)
        last = None
        for _ in range(self.retries + 1):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(self.timeout)
            try:
                sock.sendto(pkt, (self.host, self.port))
                data, _addr = sock.recvfrom(65535)
                return _parse_response(data, req_id)
            except socket.timeout:
                last = SNMPTimeout(
                    "Sin respuesta de %s. Revisar: equipo encendido, cable/red, "
                    "SNMP habilitado y comunidad correcta." % self.host
                )
            except OSError as e:
                last = SNMPError("Error de red con %s: %s" % (self.host, e))
            finally:
                sock.close()
        raise last

    def get(self, *oids):
        return self._exchange(list(oids), PDU_GET)

    def get_one(self, oid, default=None):
        try:
            vb = self.get(oid)
            if not vb:
                return default
            val = vb[0][1]
            if isinstance(val, (_NoSuchObject, _EndOfMib)) or val is None:
                return default
            return val
        except SNMPError:
            return default

    def walk(self, base_oid, limite=500):
        """Recorre un subarbol con GETNEXT. Devuelve [(oid, valor), ...]."""
        resultados = []
        prefijo = base_oid.strip(".") + "."
        actual = base_oid.strip(".")
        while len(resultados) < limite:
            vb = self._exchange([actual], PDU_GETNEXT)
            if not vb:
                break
            oid, val = vb[0]
            if isinstance(val, (_EndOfMib, _NoSuchObject)):
                break
            if not oid.startswith(prefijo):
                break
            resultados.append((oid, val))
            actual = oid
        return resultados


# ==============================================================================
#  SECCION 2 - Lectura del Printer-MIB (RFC 3805)
# ==============================================================================

OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
OID_SYS_OBJECT_ID = "1.3.6.1.2.1.1.2.0"
OID_SYS_NAME = "1.3.6.1.2.1.1.5.0"
OID_SYS_LOCATION = "1.3.6.1.2.1.1.6.0"
OID_PRT_NAME = "1.3.6.1.2.1.43.5.1.1.16.1"
OID_PRT_SERIAL = "1.3.6.1.2.1.43.5.1.1.17.1"
OID_PAGINAS = "1.3.6.1.2.1.43.10.2.1.4.1.1"   # contador total de paginas

# Tabla prtMarkerSupplies (1.3.6.1.2.1.43.11.1.1.<columna>.<unidad>.<indice>)
OID_SUP_CLASS = "1.3.6.1.2.1.43.11.1.1.4"       # 1=otro 3=consumible 4=residuo
OID_SUP_TYPE = "1.3.6.1.2.1.43.11.1.1.5"
OID_SUP_DESC = "1.3.6.1.2.1.43.11.1.1.6"
OID_SUP_UNIT = "1.3.6.1.2.1.43.11.1.1.7"
OID_SUP_MAX = "1.3.6.1.2.1.43.11.1.1.8"
OID_SUP_LEVEL = "1.3.6.1.2.1.43.11.1.1.9"
OID_SUP_COLORANT = "1.3.6.1.2.1.43.11.1.1.3"
OID_COLORANT_VALUE = "1.3.6.1.2.1.43.12.1.1.4"

# Tabla prtAlert (1.3.6.1.2.1.43.18.1.1.<columna>.<indice>)
# Clave para las Brother: muchas no informan porcentaje, pero SI publican
# aca el aviso de "toner bajo" / "reemplazar toner".
OID_ALERT_SEVERITY = "1.3.6.1.2.1.43.18.1.1.2"
OID_ALERT_GROUP = "1.3.6.1.2.1.43.18.1.1.4"
OID_ALERT_GROUP_INDEX = "1.3.6.1.2.1.43.18.1.1.5"
OID_ALERT_CODE = "1.3.6.1.2.1.43.18.1.1.7"
OID_ALERT_DESC = "1.3.6.1.2.1.43.18.1.1.8"

GRUPO_SUMINISTROS = 11        # markerSupplies
GRUPO_COLORANTE = 12          # markerColorant

# Codigos de prtAlertCode (RFC 3805) que hablan de consumibles.
CODIGOS_CRITICOS = {
    11,    # subunitLifeOver
    13,    # subunitEmpty
    15,    # subunitFull
    1101,  # markerTonerEmpty
    1102,  # markerInkEmpty
    1103,  # markerPrintRibbonEmpty
    1109,  # markerWasteTonerReceptacleFull
    1110,  # markerWasteInkReceptacleFull
    1112,  # markerOpcLifeOver
    1114,  # markerDeveloperEmpty
    1115,  # markerTonerCartridgeMissing
}
CODIGOS_AVISO = {
    10,    # subunitLifeAlmostOver
    12,    # subunitAlmostEmpty
    14,    # subunitAlmostFull
    1104,  # markerTonerAlmostEmpty
    1105,  # markerInkAlmostEmpty
    1106,  # markerPrintRibbonAlmostEmpty
    1107,  # markerWasteTonerReceptacleAlmostFull
    1108,  # markerWasteInkReceptacleAlmostFull
    1111,  # markerOpcLifeAlmostOver
    1113,  # markerDeveloperAlmostEmpty
}

# Numero de empresa dentro de 1.3.6.1.4.1.<N>, para identificar la marca.
FABRICANTES = {
    367: "Ricoh", 2435: "Brother", 11: "HP", 1602: "Canon", 1248: "Epson",
    1347: "Kyocera", 641: "Lexmark", 253: "Xerox", 236: "Samsung",
    18334: "Konica Minolta", 2385: "Sharp", 2001: "OKI", 674: "Dell",
}
PALABRAS_MARCA = [
    ("brother", "Brother"), ("ricoh", "Ricoh"), ("lanier", "Ricoh"),
    ("savin", "Ricoh"), ("kyocera", "Kyocera"), ("hewlett", "HP"),
    ("hp ", "HP"), ("laserjet", "HP"), ("canon", "Canon"),
    ("epson", "Epson"), ("lexmark", "Lexmark"), ("xerox", "Xerox"),
    ("samsung", "Samsung"), ("konica", "Konica Minolta"),
    ("sharp", "Sharp"), ("oki", "OKI"), ("dell", "Dell"),
]

# OID propietario de Brother con datos de mantenimiento (formato no publicado).
# Solo se lee en modo --diagnostico, para inspeccion manual.
OID_BROTHER_MANTENIMIENTO = "1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.8.0"


def detectar_fabricante(equipo, sys_object_id):
    """Identifica la marca por texto y, si no alcanza, por el OID de empresa."""
    texto = " ".join(
        str(equipo.get(k, "")) for k in ("sysDescr", "modelo", "sysName")
    ).lower()
    for palabra, marca in PALABRAS_MARCA:
        if palabra in texto:
            return marca
    if sys_object_id and str(sys_object_id).startswith("1.3.6.1.4.1."):
        partes = str(sys_object_id).split(".")
        if len(partes) > 6:
            try:
                return FABRICANTES.get(int(partes[6]), "Desconocido")
            except ValueError:
                pass
    return "Desconocido"


def leer_alertas(cliente):
    """
    Lee prtAlertTable. Devuelve (alertas_por_suministro, alertas_generales).
    Es lo que permite saber que una Brother tiene el toner bajo aunque no
    informe ningun porcentaje.
    """
    def tabla(base):
        return {_indice(o, base): v for o, v in cliente.walk(base, limite=200)}

    try:
        codigos = tabla(OID_ALERT_CODE)
        if not codigos:
            return {}, []
        grupos = tabla(OID_ALERT_GROUP)
        indices = tabla(OID_ALERT_GROUP_INDEX)
        severidades = tabla(OID_ALERT_SEVERITY)
        descripciones = tabla(OID_ALERT_DESC)
    except SNMPError:
        return {}, []

    por_suministro, generales = {}, []
    for i, codigo in codigos.items():
        if not isinstance(codigo, int):
            continue
        desc = descripciones.get(i) or ""
        severidad = severidades.get(i)

        if codigo in CODIGOS_CRITICOS:
            estado = CRITICO
        elif codigo in CODIGOS_AVISO:
            estado = AVISO
        elif severidad == 3:
            estado = CRITICO
        elif severidad in (4, 5):
            estado = AVISO
        else:
            estado = None

        grupo = grupos.get(i)
        if grupo in (GRUPO_SUMINISTROS, GRUPO_COLORANTE) and estado:
            clave = indices.get(i)
            if clave is not None:
                previo = por_suministro.get(clave)
                if previo is None or ORDEN_GRAVEDAD[estado] > ORDEN_GRAVEDAD[previo[0]]:
                    por_suministro[clave] = (estado, desc or _texto_codigo(codigo))
        elif estado == CRITICO and desc:
            generales.append(desc)
    return por_suministro, generales


def _texto_codigo(codigo):
    textos = {
        10: "vida util por terminar", 11: "vida util terminada",
        12: "casi vacio", 13: "vacio", 14: "casi lleno", 15: "lleno",
        1101: "toner agotado", 1102: "tinta agotada",
        1104: "toner por agotarse", 1105: "tinta por agotarse",
        1107: "recipiente de residuos casi lleno",
        1109: "recipiente de residuos lleno",
        1111: "tambor por terminar", 1112: "tambor terminado",
        1115: "falta el cartucho",
    }
    return textos.get(codigo, "alerta %s" % codigo)

TIPOS_SUMINISTRO = {
    1: "otro", 2: "desconocido", 3: "toner", 4: "toner residual",
    5: "tinta", 6: "cartucho de tinta", 7: "cinta de tinta",
    8: "tinta residual", 9: "tambor OPC", 10: "revelador",
    11: "aceite de fusor", 12: "cera solida", 13: "cinta de cera",
    14: "cera residual", 15: "fusor", 16: "hilo de corona",
    17: "mecha de aceite", 18: "unidad de limpieza",
    19: "almohadilla de fusor", 20: "unidad de transferencia",
    21: "cartucho de toner", 22: "kit de mantenimiento",
}

# Consumibles que se GASTAN (el nivel baja): hay que reponerlos.
TIPOS_CONSUMO = {3, 5, 6, 7, 10, 12, 13, 21}
# Contenedores que se LLENAN (el nivel sube): hay que vaciarlos/cambiarlos.
TIPOS_RESIDUO = {4, 8, 14}

COLORES_ES = {
    "black": "Negro", "cyan": "Cian", "magenta": "Magenta",
    "yellow": "Amarillo", "noColorant": "-",
}


def _indice(oid, base):
    return oid[len(base.strip(".")) + 1:]


def _normalizar_color(texto):
    if not texto:
        return ""
    t = str(texto).strip()
    return COLORES_ES.get(t, COLORES_ES.get(t.lower(), t))


def _color_desde_descripcion(desc):
    d = (desc or "").lower()
    for clave, nombre in (
        ("black", "Negro"), ("negro", "Negro"), ("bk", "Negro"),
        ("cyan", "Cian"), ("magenta", "Magenta"),
        ("yellow", "Amarillo"), ("amarillo", "Amarillo"),
    ):
        if clave in d:
            return nombre
    return ""


def leer_suministros_snmp(cliente):
    """Lee la tabla de suministros. Devuelve (info_equipo, lista_suministros)."""
    # Todos los datos del equipo en UNA sola consulta (6 OIDs en un mismo GET).
    # Si el equipo no responde cortamos ya, sin esperar 6 timeouts seguidos.
    campos = [
        ("sysDescr", OID_SYS_DESCR), ("sysName", OID_SYS_NAME),
        ("sysLocation", OID_SYS_LOCATION), ("modelo", OID_PRT_NAME),
        ("serie", OID_PRT_SERIAL), ("paginas", OID_PAGINAS),
        ("sysObjectID", OID_SYS_OBJECT_ID),
    ]
    equipo = {}
    try:
        respuesta = dict(cliente.get(*[o for _, o in campos]))
        for nombre, oid in campos:
            v = respuesta.get(oid)
            equipo[nombre] = None if isinstance(v, (_NoSuchObject, _EndOfMib)) else v
    except SNMPTimeout:
        raise                      # equipo caido: no tiene sentido seguir
    except SNMPError:
        # SNMPv1 rechaza el lote entero si falta un OID: consultar uno por uno.
        for nombre, oid in campos:
            equipo[nombre] = cliente.get_one(oid)
    for nombre in ("sysDescr", "sysName", "sysLocation", "modelo", "serie"):
        equipo[nombre] = equipo.get(nombre) or ""

    def tabla(base):
        return {_indice(o, base): v for o, v in cliente.walk(base)}

    equipo["fabricante"] = detectar_fabricante(equipo, equipo.get("sysObjectID"))

    desc = tabla(OID_SUP_DESC)
    if not desc:
        raise SNMPError(
            "%s respondio por SNMP pero no expone la tabla de suministros "
            "(Printer-MIB). Verificar que sea una impresora y que la comunidad "
            "tenga permiso de lectura sobre todo el arbol."
            % (equipo.get("fabricante") or "El equipo")
        )

    tipo = tabla(OID_SUP_TYPE)
    clase = tabla(OID_SUP_CLASS)
    maximo = tabla(OID_SUP_MAX)
    nivel = tabla(OID_SUP_LEVEL)
    unidad = tabla(OID_SUP_UNIT)
    col_idx = tabla(OID_SUP_COLORANT)
    colorantes = {_indice(o, OID_COLORANT_VALUE): v
                  for o, v in cliente.walk(OID_COLORANT_VALUE)}

    alertas_sum, alertas_generales = leer_alertas(cliente)
    equipo["alertas"] = alertas_generales

    suministros = []
    for idx in sorted(desc.keys(), key=lambda s: [int(x) for x in s.split(".")]):
        d = desc.get(idx, "")
        t = tipo.get(idx, 2)
        mx = maximo.get(idx, -2)
        lv = nivel.get(idx, -2)

        color = ""
        ci = col_idx.get(idx)
        if ci not in (None, 0, -1):
            unidad_prefijo = idx.split(".")[0] if "." in idx else "1"
            for clave in ("%s.%s" % (unidad_prefijo, ci), str(ci)):
                if clave in colorantes:
                    color = _normalizar_color(colorantes[clave])
                    break
        if not color:
            color = _color_desde_descripcion(d)

        porcentaje, estado_lectura = _calcular_porcentaje(lv, mx)

        # prtAlertGroupIndex apunta al numero de suministro, sin la unidad:
        # el suministro "1.2" se corresponde con la alerta de indice 2.
        sufijo = int(idx.split(".")[-1])
        alerta = alertas_sum.get(sufijo)

        suministros.append({
            "alerta_estado": alerta[0] if alerta else None,
            "alerta_texto": alerta[1] if alerta else "",
            "indice": idx,
            "descripcion": d or TIPOS_SUMINISTRO.get(t, "suministro"),
            "tipo_num": t,
            "tipo": TIPOS_SUMINISTRO.get(t, "tipo %s" % t),
            "clase": clase.get(idx),
            "color": color,
            "nivel_bruto": lv,
            "maximo_bruto": mx,
            "unidad": unidad.get(idx),
            "porcentaje": porcentaje,
            "lectura": estado_lectura,
            "es_residuo": t in TIPOS_RESIDUO,
            "es_consumible": t in TIPOS_CONSUMO,
        })
    return equipo, suministros


def _calcular_porcentaje(nivel, maximo):
    """
    Traduce los valores del Printer-MIB a un porcentaje 0-100.
    Valores especiales definidos por la RFC 3805:
       -1 = otro / no medible      -2 = desconocido
       -3 = queda suministro, sin precision
    """
    if nivel is None or not isinstance(nivel, int):
        return None, "sin dato"
    if nivel == -3:
        return None, "queda toner (sin porcentaje)"
    if nivel == -2:
        return None, "desconocido"
    if nivel == -1:
        return None, "no medible"
    if nivel < 0:
        return None, "valor %s" % nivel

    if isinstance(maximo, int) and maximo > 0:
        return max(0.0, min(100.0, nivel * 100.0 / maximo)), "ok"
    # Muchas Ricoh informan maximo = -2 y el nivel ya viene en porcentaje.
    if 0 <= nivel <= 100:
        return float(nivel), "ok"
    return None, "escala desconocida"


# ==============================================================================
#  SECCION 3 - Respaldo por interfaz web (Web Image Monitor)
# ==============================================================================
# Solo se usa si SNMP esta deshabilitado en el equipo. Es "mejor esfuerzo":
# el HTML de Ricoh cambia entre modelos, por eso se prueban varias rutas.

RUTAS_WIM = [
    "/web/guest/en/websys/webArch/getStatus.cgi",
    "/web/guest/es/websys/webArch/getStatus.cgi",
    "/web/guest/en/websys/status/getUnificationCounter.cgi",
    "/web/guest/en/websys/status/summary.cgi",
    "/webArch/getStatus.cgi",
]


def leer_suministros_web(ip, timeout=6, usuario=None, clave=None):
    """Intenta leer el nivel de toner desde Web Image Monitor."""
    import urllib.request
    import urllib.error
    import base64

    ultimo_error = None
    for ruta in RUTAS_WIM:
        url = "http://%s%s" % (ip, ruta)
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "MonitorToner/%s" % __version__}
            )
            if usuario:
                cred = base64.b64encode(
                    ("%s:%s" % (usuario, clave or "")).encode()
                ).decode()
                req.add_header("Authorization", "Basic " + cred)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                cuerpo = r.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001 - queremos probar la siguiente ruta
            ultimo_error = e
            continue

        sums = _parsear_html_toner(cuerpo)
        if sums:
            return {"sysName": "", "modelo": "", "serie": "",
                    "sysDescr": "leido por web", "sysLocation": "",
                    "paginas": None}, sums

    raise SNMPError(
        "No se pudo leer el toner por la interfaz web de %s (%s). "
        "Ver README: seccion 'Ajustar el lector web'." % (ip, ultimo_error)
    )


def _parsear_html_toner(texto):
    """Busca niveles de toner en el XML/HTML de Web Image Monitor."""
    encontrados = []

    # Formato XML tipico: <toner ...><name>Black</name><level>70</level>
    for m in re.finditer(
        r"<(?:toner|supply|marker)[^>]*>(.{0,400}?)</(?:toner|supply|marker)>",
        texto, re.I | re.S,
    ):
        bloque = m.group(1)
        nombre = re.search(r"<(?:name|description)[^>]*>([^<]+)<", bloque, re.I)
        nivel = re.search(r"<(?:level|remain|value)[^>]*>\s*(\d{1,3})\s*<", bloque, re.I)
        if nivel:
            encontrados.append(_sum_web(
                nombre.group(1) if nombre else "Toner", int(nivel.group(1))
            ))

    # Formato de atributos: <toner color="black" level="70" />
    if not encontrados:
        for m in re.finditer(
            r'<[^>]*(?:toner|supply)[^>]*?(?:color|name)\s*=\s*"([^"]+)"'
            r'[^>]*?level\s*=\s*"(\d{1,3})"', texto, re.I,
        ):
            encontrados.append(_sum_web(m.group(1), int(m.group(2))))

    # Ultimo recurso: "Black ... 70%"
    if not encontrados:
        for color in ("black", "cyan", "magenta", "yellow",
                      "negro", "cian", "amarillo"):
            m = re.search(color + r"[^0-9%]{0,80}?(\d{1,3})\s*%", texto, re.I)
            if m and 0 <= int(m.group(1)) <= 100:
                encontrados.append(_sum_web(color, int(m.group(1))))

    return encontrados


def _sum_web(nombre, pct):
    pct = max(0, min(100, pct))
    return {
        "indice": "web", "descripcion": nombre, "tipo_num": 3, "tipo": "toner",
        "clase": 3, "color": _color_desde_descripcion(nombre) or _normalizar_color(nombre),
        "nivel_bruto": pct, "maximo_bruto": 100, "unidad": None,
        "porcentaje": float(pct), "lectura": "ok",
        "es_residuo": False, "es_consumible": True,
    }


# ==============================================================================
#  SECCION 4 - Evaluacion de estado
# ==============================================================================

OK, AVISO, CRITICO, DESCONOCIDO, ERROR = "OK", "AVISO", "CRITICO", "DESCONOCIDO", "ERROR"
ORDEN_GRAVEDAD = {OK: 0, DESCONOCIDO: 1, AVISO: 2, CRITICO: 3, ERROR: 4}


def evaluar(sumin, umbral_aviso, umbral_critico):
    """
    Combina dos fuentes: el porcentaje (cuando existe) y la alerta que publica
    la impresora. Se queda con la peor de las dos.

    Esto es lo que hace que funcionen marcas como Brother, donde muchos modelos
    laser no miden porcentaje -- solo saben "OK / bajo / vacio" -- y avisan
    unicamente por la tabla de alertas.
    """
    pct = sumin["porcentaje"]
    if pct is None:
        if sumin["lectura"].startswith("queda"):
            base = OK
        else:
            base = DESCONOCIDO
    elif sumin["es_residuo"]:
        # En un contenedor de residuos el porcentaje indica cuanto se LLENO.
        if pct >= 100 - umbral_critico:
            base = CRITICO
        elif pct >= 100 - umbral_aviso:
            base = AVISO
        else:
            base = OK
    elif pct <= umbral_critico:
        base = CRITICO
    elif pct <= umbral_aviso:
        base = AVISO
    else:
        base = OK

    alerta = sumin.get("alerta_estado")
    if alerta and ORDEN_GRAVEDAD[alerta] > ORDEN_GRAVEDAD[base]:
        return alerta
    return base


def _filtrar_negro(suministros, incluir_residual=False):
    """
    Deja solo el toner negro.

    Las monocromaticas suelen informar un unico toner SIN indicar color: en ese
    caso ese es el negro y se conserva. Si un equipo informa varios toners y
    ninguno declara color, no hay forma de distinguirlos, asi que se muestran
    todos: es preferible mostrar de mas que ocultar el negro por error.
    """
    consumibles = [s for s in suministros if s["es_consumible"]]
    sin_color = [s for s in consumibles if not s["color"]]
    con_color = [s for s in consumibles if s["color"]]

    if con_color or len(sin_color) <= 1:
        negros = [s for s in consumibles if s["color"] in ("", "Negro", "-")]
    else:
        negros = consumibles          # varios toners sin color declarado

    if incluir_residual:
        negros += [s for s in suministros if s["es_residuo"]]
    return negros


def consultar_impresora(imp, cfg):
    """Consulta una impresora y devuelve un diccionario con el resultado."""
    snmp_cfg = cfg.get("snmp", {})
    ip = imp["ip"]
    resultado = {
        "nombre": imp.get("nombre") or ip,
        "ip": ip,
        "ubicacion": imp.get("ubicacion", ""),
        "sucursal": imp.get("sucursal", ""),
        "grupo": imp.get("grupo", ""),
        "momento": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "estado": OK,
        "error": None,
        "equipo": {},
        "suministros": [],
    }
    metodo = imp.get("metodo", "snmp").lower()
    aviso = imp.get("umbral_aviso", cfg.get("umbrales", {}).get("aviso", 20))
    critico = imp.get("umbral_critico", cfg.get("umbrales", {}).get("critico", 10))
    resultado["umbral_aviso"] = aviso
    resultado["umbral_critico"] = critico

    try:
        if metodo == "web":
            equipo, sumin = leer_suministros_web(
                ip, usuario=imp.get("usuario_web"), clave=imp.get("clave_web")
            )
        else:
            cliente = SNMPClient(
                ip,
                community=imp.get("comunidad", snmp_cfg.get("comunidad", "public")),
                port=int(snmp_cfg.get("puerto", 161)),
                timeout=float(snmp_cfg.get("timeout", 3)),
                retries=int(snmp_cfg.get("reintentos", 2)),
                version=int(snmp_cfg.get("version", 2)),
            )
            try:
                equipo, sumin = leer_suministros_snmp(cliente)
            except SNMPError:
                if not imp.get("respaldo_web", cfg.get("respaldo_web", False)):
                    raise
                equipo, sumin = leer_suministros_web(
                    ip, usuario=imp.get("usuario_web"), clave=imp.get("clave_web")
                )

        # Ignorar piezas que no interesan (fusor, tambor) si asi se configuro.
        if cfg.get("solo_toner", True):
            sumin = [s for s in sumin
                     if s["es_consumible"] or s["es_residuo"] or "toner" in s["descripcion"].lower()]

        # Mostrar unicamente el toner negro. Pensado para parques monocromaticos:
        # descarta cian, magenta, amarillo, tambor, revelador y fusor.
        if cfg.get("solo_negro", False):
            sumin = _filtrar_negro(sumin, cfg.get("incluir_residual", False))

        for s in sumin:
            s["estado"] = evaluar(s, aviso, critico)

        resultado["equipo"] = equipo
        resultado["suministros"] = sumin
        if not sumin:
            resultado["estado"] = DESCONOCIDO
        else:
            resultado["estado"] = max(
                (s["estado"] for s in sumin), key=lambda e: ORDEN_GRAVEDAD[e]
            )
    except Exception as e:  # noqa: BLE001 - una impresora caida no debe frenar el resto
        resultado["estado"] = ERROR
        resultado["error"] = str(e)
    return resultado


def consultar_todas(cfg, hilos=8):
    impresoras = cfg.get("impresoras", [])
    resultados = [None] * len(impresoras)
    sem = threading.Semaphore(hilos)

    def tarea(i, imp):
        with sem:
            resultados[i] = consultar_impresora(imp, cfg)

    hs = [threading.Thread(target=tarea, args=(i, imp), daemon=True)
          for i, imp in enumerate(impresoras)]
    for h in hs:
        h.start()
    for h in hs:
        h.join()
    return [r for r in resultados if r]


# ==============================================================================
#  SECCION 5 - Presentacion en consola
# ==============================================================================

_COLOR = sys.stdout.isatty() and os.name != "nt"
C = {
    OK: "\033[92m", AVISO: "\033[93m", CRITICO: "\033[91m",
    DESCONOCIDO: "\033[90m", ERROR: "\033[95m", "fin": "\033[0m",
}
ICONO = {OK: "OK  ", AVISO: "AVISO", CRITICO: "CRIT", DESCONOCIDO: " ?  ", ERROR: "FALLA"}


def _pintar(texto, estado):
    if not _COLOR:
        return texto
    return "%s%s%s" % (C.get(estado, ""), texto, C["fin"])


def barra(pct, ancho=20):
    if pct is None:
        return "[" + "?" * ancho + "]"
    llenos = int(round(pct / 100.0 * ancho))
    return "[" + "#" * llenos + "." * (ancho - llenos) + "]"


def imprimir_consola(resultados):
    print()
    print("=" * 78)
    print(" MONITOR DE TONER - IMPRESORAS DE RED".ljust(58) +
          datetime.now().strftime("%d/%m/%Y %H:%M"))
    print("=" * 78)

    for r in resultados:
        cab = " %s  (%s)" % (r["nombre"], r["ip"])
        if r["ubicacion"]:
            cab += "  - " + r["ubicacion"]
        print()
        print(_pintar(cab, r["estado"]))
        modelo = r["equipo"].get("modelo") or r["equipo"].get("sysDescr", "")
        marca = r["equipo"].get("fabricante", "")
        if modelo:
            etiqueta_modelo = str(modelo)[:60]
            if (marca and marca != "Desconocido"
                    and marca.lower() not in etiqueta_modelo.lower()):
                etiqueta_modelo = "%s %s" % (marca, etiqueta_modelo)
            print("   Modelo: %s" % etiqueta_modelo)
        if r["equipo"].get("paginas") is not None:
            print("   Contador de paginas: %s" % r["equipo"]["paginas"])

        if r["error"]:
            print("   " + _pintar("FALLA: " + r["error"], ERROR))
            continue

        for s in r["suministros"]:
            etiqueta = s["descripcion"]
            if s["color"] and s["color"] not in etiqueta:
                etiqueta = "%s (%s)" % (etiqueta[:22], s["color"])
            etiqueta = etiqueta[:32]
            if s["porcentaje"] is None:
                # Sin porcentaje, lo que informa la alerta es el dato util.
                valor = s.get("alerta_texto") or s["lectura"]
            else:
                valor = "%5.1f%%" % s["porcentaje"]
                if s["es_residuo"]:
                    valor += " lleno"
            linea = "   %-32s %s %-8s %s" % (
                etiqueta, barra(s["porcentaje"]), valor, ICONO[s["estado"]]
            )
            print(_pintar(linea, s["estado"]))
            if s["porcentaje"] is not None and s.get("alerta_texto"):
                print(_pintar("       -> la impresora avisa: %s"
                              % s["alerta_texto"], s["estado"]))

        for aviso_general in r["equipo"].get("alertas", []):
            print(_pintar("   Atencion: %s" % aviso_general, AVISO))

    print()
    print("-" * 78)
    conteo = {}
    for r in resultados:
        conteo[r["estado"]] = conteo.get(r["estado"], 0) + 1
    resumen = "  ".join("%s: %d" % (k, v) for k, v in sorted(conteo.items()))
    print(" Resumen -> " + (resumen or "sin datos"))
    print("-" * 78)


# ==============================================================================
#  SECCION 6 - Reportes (CSV historico y HTML)
# ==============================================================================

def guardar_csv(resultados, ruta):
    nuevo = not os.path.exists(ruta)
    with open(ruta, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        if nuevo:
            w.writerow(["fecha_hora", "grupo", "impresora", "ip", "ubicacion",
                        "marca", "modelo", "numero_serie", "suministro", "color",
                        "porcentaje", "aviso_impresora", "estado",
                        "contador_paginas"])
        for r in resultados:
            if r["error"]:
                w.writerow([r["momento"], r.get("grupo", ""), r["nombre"], r["ip"],
                            r["ubicacion"], "", "", "",
                            "ERROR: " + r["error"][:120], "", "", "", ERROR, ""])
                continue
            for s in r["suministros"]:
                pct = "" if s["porcentaje"] is None else ("%.1f" % s["porcentaje"]).replace(".", ",")
                w.writerow([r["momento"], r.get("grupo", ""), r["nombre"], r["ip"],
                            r["ubicacion"], r["equipo"].get("fabricante", ""),
                            r["equipo"].get("modelo", ""),
                            r["equipo"].get("serie", ""), s["descripcion"],
                            s["color"], pct, s.get("alerta_texto", ""),
                            s["estado"], r["equipo"].get("paginas", "")])


CSS_HTML = """
:root{
  color-scheme:only light;
  --papel:#e8eaee; --hoja:#ffffff; --tinta:#14171c; --gris:#69727e;
  --linea:#d5dae0; --linea-suave:#e7eaee;
  --ok:#1f7a4d; --aviso:#b87400; --critico:#b3261e; --mudo:#6d5a99;
  --c:#00a2e1; --m:#e5007e; --y:#e8c400; --k:#14171c;
  --sans:"Segoe UI",system-ui,-apple-system,Roboto,Arial,sans-serif;
  --mono:Consolas,"SF Mono",Menlo,"DejaVu Sans Mono",monospace;
}
*{box-sizing:border-box}
html{background:#e8eaee}
body{background:#e8eaee; color:#14171c; font-family:var(--sans); font-size:14px;
     line-height:1.45; margin:0; padding:24px 20px 60px}
.envoltura{max-width:1000px; margin:0 auto}
.ojo{font-family:var(--mono); font-size:10px; letter-spacing:.16em;
     text-transform:uppercase; color:#69727e}
h1{font-size:21px; font-weight:600; color:#14171c; margin:2px 0 0; line-height:1.15}
.registro{display:inline-flex; gap:3px; vertical-align:middle; margin-left:9px}
.registro i{width:9px; height:9px; border-radius:1px; display:inline-block}
.registro i.rc{background:#00a2e1} .registro i.rm{background:#e5007e}
.registro i.ry{background:#e8c400} .registro i.rk{background:#14171c}
.fecha{font-family:var(--mono); font-size:11px; color:#69727e; margin-top:6px}

.marcadores{display:flex; gap:8px; flex-wrap:wrap; margin:18px 0 6px}
.marcador{border:1px solid #d5dae0; border-radius:3px; padding:5px 11px;
          min-width:78px; background:#ffffff}
.marcador b{display:block; font-family:var(--mono); font-size:19px; line-height:1.1;
            font-weight:600; color:#14171c}
.marcador span{display:block; font-size:10px; letter-spacing:.1em;
               text-transform:uppercase; color:#69727e; margin-top:2px}
.m-crit b{color:#b3261e} .m-avis b{color:#b87400}
.m-ok b{color:#1f7a4d} .m-err b{color:#6d5a99}

.grupo{margin-top:30px}
.grupo-tope{display:flex; align-items:center; gap:12px; margin-bottom:2px}
.grupo-tope h2.g{margin:0; font-size:12px; font-weight:700; letter-spacing:.2em;
  text-transform:uppercase; color:#69727e; padding:3px 9px;
  border:1px solid #d5dae0; border-radius:2px; background:#ffffff}
.grupo-tope .raya{flex:1; height:1px; background:#d5dae0}
.grupo-tope .tot{font-family:var(--mono); font-size:11px; color:#69727e}
.sucursal{margin-top:16px}
.sucursal-tope{display:flex; align-items:baseline; gap:12px; padding-bottom:6px;
               border-bottom:1.5px solid #14171c; margin-bottom:10px}
.sucursal-tope h2{margin:0; font-size:13px; font-weight:700; letter-spacing:.13em;
                  text-transform:uppercase; color:#14171c}
.cuenta{font-family:var(--mono); font-size:11px; color:#69727e; margin-left:auto}
.foco{font-family:var(--mono); font-size:11px; font-weight:600}
.foco.CRITICO{color:#b3261e} .foco.AVISO{color:#b87400}
.foco.ERROR{color:#6d5a99} .foco.OK{color:#1f7a4d} .foco.DESCONOCIDO{color:#69727e}

.equipo{background:#ffffff; border:1px solid #d5dae0; border-left:3px solid #d5dae0;
        border-radius:3px; padding:11px 14px; margin-bottom:7px;
        display:grid; grid-template-columns:250px 1fr; gap:18px; align-items:start}
.equipo.CRITICO{border-left-color:#b3261e} .equipo.AVISO{border-left-color:#b87400}
.equipo.OK{border-left-color:#1f7a4d} .equipo.ERROR{border-left-color:#6d5a99}
.equipo.DESCONOCIDO{border-left-color:#69727e}
.sector{font-weight:600; font-size:14px; color:#14171c}
.datos{font-family:var(--mono); font-size:11px; color:#69727e; margin-top:2px;
       word-break:break-all}
.ficha{font-family:var(--mono); font-size:10.5px; color:#98a1ac; margin-top:2px}
.tiras{display:flex; flex-direction:column; gap:5px; min-width:0}

.tira{display:grid; grid-template-columns:16px 140px 1fr 76px; gap:9px;
      align-items:center}
.chip{width:11px; height:11px; border-radius:1px; border:1px solid rgba(0,0,0,.18);
      background:#9aa3ad}
.chip.Negro{background:#14171c} .chip.Cian{background:#00a2e1}
.chip.Magenta{background:#e5007e} .chip.Amarillo{background:#e8c400}
.chip.residuo{background:repeating-linear-gradient(45deg,#9aa3ad 0 2px,#e8eaee 2px 4px)}
.nombre-sum{font-family:var(--mono); font-size:11px; color:#69727e;
            overflow:hidden; text-overflow:ellipsis; white-space:nowrap}
.celdas{display:flex; gap:2px; height:15px}
.celda{flex:1; background:#e7eaee; border-radius:1px; min-width:4px}
.celda.on{background:#9aa3ad}
.celda.on.Negro{background:#14171c} .celda.on.Cian{background:#00a2e1}
.celda.on.Magenta{background:#e5007e} .celda.on.Amarillo{background:#e8c400}
.celda.on.residuo{background:#b87400}
.celdas.sinDato .celda{background:repeating-linear-gradient(45deg,#d5dae0 0 3px,#ffffff 3px 6px)}
.valor{font-family:var(--mono); font-size:12px; font-weight:600; text-align:right;
       white-space:nowrap; color:#14171c}
.valor.CRITICO{color:#b3261e} .valor.AVISO{color:#b87400}
.valor.DESCONOCIDO{color:#69727e}
.valor.texto{font-size:10.5px}
.aviso-equipo{font-family:var(--mono); font-size:11px; color:#b87400; margin-top:3px}
.falla{font-family:var(--mono); font-size:11.5px; color:#6d5a99}
.pie{font-family:var(--mono); font-size:11px; color:#69727e; margin-top:26px}
@media (max-width:700px){
  .equipo{grid-template-columns:1fr; gap:9px}
  .tira{grid-template-columns:16px 1fr 70px; gap:7px}
  .nombre-sum{display:none}
}
"""


def _celdas_html(s):
    """Barra segmentada en 10 bloques: el dato de origen viene en pasos de 10%."""
    sin_dato = s["porcentaje"] is None
    llenas = 0 if sin_dato else int(round(s["porcentaje"] / 10.0))
    clase = "residuo" if s["es_residuo"] else (s["color"] or "")
    partes = ['<div class="celdas%s">' % (" sinDato" if sin_dato else "")]
    for i in range(10):
        partes.append('<div class="celda%s"></div>'
                      % ((" on " + clase) if i < llenas else ""))
    partes.append("</div>")
    return "".join(partes)


def _tira_html(s):
    clase = "residuo" if s["es_residuo"] else (s["color"] or "")
    if s["porcentaje"] is None:
        valor = s.get("alerta_texto") or s.get("lectura") or "sin dato"
        extra = " texto"
    else:
        valor = "%.0f%%" % s["porcentaje"] + (" lleno" if s["es_residuo"] else "")
        extra = ""
    return ('<div class="tira">'
            '<div class="chip %s" title="%s"></div>'
            '<div class="nombre-sum">%s</div>%s'
            '<div class="valor %s%s">%s</div></div>'
            % (html.escape(clase), html.escape(s["descripcion"]),
               html.escape(s["descripcion"]), _celdas_html(s),
               html.escape(s["estado"]), extra, html.escape(valor)))


def guardar_html(resultados, ruta):
    """Reporte estatico, mismo lenguaje visual que el panel web.

    Nota: se fuerza 'color-scheme: only light' y se declara el color de texto
    en cada regla. Sin eso, Chrome y Edge con Windows en tema oscuro aplican su
    conversion automatica, dejan el texto en blanco y no se lee nada.
    """
    etiquetas = {OK: "En regla", AVISO: "Aviso", CRITICO: "Critico",
                 ERROR: "Sin respuesta", DESCONOCIDO: "Sin dato"}
    conteo = {}
    for r in resultados:
        conteo[r["estado"]] = conteo.get(r["estado"], 0) + 1

    p = ['<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">',
         '<meta name="viewport" content="width=device-width,initial-scale=1">',
         '<meta name="color-scheme" content="light">',
         "<title>Estado de toner</title><style>%s</style></head><body>" % CSS_HTML,
         '<div class="envoltura">',
         '<div class="ojo">Monitoreo de consumibles</div>',
         '<h1>Estado de toner<span class="registro"><i class="rc"></i>'
         '<i class="rm"></i><i class="ry"></i><i class="rk"></i></span></h1>',
         '<div class="fecha">Generado el %s</div>'
         % datetime.now().strftime("%d/%m/%Y a las %H:%M")]

    p.append('<div class="marcadores">')
    for estado, css, rotulo in ((CRITICO, "m-crit", "Critico"),
                                (AVISO, "m-avis", "Aviso"),
                                (OK, "m-ok", "En regla"),
                                (ERROR, "m-err", "Sin respuesta")):
        p.append('<div class="marcador %s"><b>%d</b><span>%s</span></div>'
                 % (css, conteo.get(estado, 0), rotulo))
    p.append("</div>")

    # Dos niveles: grupo -> sucursal. Primero lo que tiene algo mas grave.
    por_grupo = {}
    for r in resultados:
        g = r.get("grupo") or "SIN GRUPO"
        por_grupo.setdefault(g, {}).setdefault(
            r.get("sucursal") or "SIN SUCURSAL", []).append(r)

    def peor_de(equipos):
        return max(ORDEN_GRAVEDAD[x["estado"]] for x in equipos)

    orden_grupos = sorted(
        por_grupo.keys(),
        key=lambda g: (-peor_de([x for l in por_grupo[g].values() for x in l]), g))

    for grupo in orden_grupos:
        sucursales = por_grupo[grupo]
        todos = [x for l in sucursales.values() for x in l]
        p.append('<section class="grupo"><div class="grupo-tope">'
                 '<h2 class="g">%s</h2><span class="raya"></span>'
                 '<span class="tot">%d equipos</span></div>'
                 % (html.escape(grupo), len(todos)))

        orden_suc = sorted(sucursales.keys(),
                           key=lambda s: (-peor_de(sucursales[s]), s))
        for suc in orden_suc:
            lista = sorted(sucursales[suc],
                           key=lambda r: (-ORDEN_GRAVEDAD[r["estado"]], r["nombre"]))
            peor = lista[0]["estado"]
            p.append('<section class="sucursal"><div class="sucursal-tope">'
                     '<h2>%s</h2><span class="foco %s">%s</span>'
                     '<span class="cuenta">%d equipo%s</span></div>'
                     % (html.escape(suc), peor, etiquetas.get(peor, peor),
                        len(lista), "s" if len(lista) > 1 else ""))

            for r in lista:
                p.append('<article class="equipo %s">' % r["estado"])
                titulo = r.get("ubicacion") or r["nombre"]
                datos = " &middot; ".join(
                    html.escape(str(x)) for x in
                    (r["ip"], r["equipo"].get("fabricante", ""),
                     str(r["equipo"].get("modelo") or "")[:40]) if x
                    and x != "Desconocido"
                )
                ficha = []
                if r["equipo"].get("serie"):
                    ficha.append("S/N %s" % html.escape(str(r["equipo"]["serie"])))
                if r["equipo"].get("paginas") is not None:
                    ficha.append("{:,} pag.".format(int(r["equipo"]["paginas"]))
                                 .replace(",", "."))
                linea_ficha = ('<div class="ficha">%s</div>' % " &middot; ".join(ficha)
                               if ficha else "")
                p.append('<div><div class="sector">%s</div>'
                         '<div class="datos">%s</div>%s</div>'
                         % (html.escape(titulo), datos, linea_ficha))
                p.append('<div class="tiras">')
                if r["error"]:
                    p.append('<div class="falla">%s</div>' % html.escape(r["error"]))
                elif not r["suministros"]:
                    p.append('<div class="falla">No informa consumibles.</div>')
                else:
                    for s in r["suministros"]:
                        p.append(_tira_html(s))
                    for aviso in r["equipo"].get("alertas", []):
                        p.append('<div class="aviso-equipo">Atencion: %s</div>'
                                 % html.escape(aviso))
                p.append("</div></article>")
            p.append("</section>")          # cierra la sucursal
        p.append("</section>")              # cierra el grupo

    p.append('<div class="pie">%d impresoras consultadas</div>' % len(resultados))
    p.append("</div></body></html>")

    with open(ruta, "w", encoding="utf-8") as f:
        f.write("\n".join(p))


# ==============================================================================
#  SECCION 7 - Avisos por correo (con control de repeticion)
# ==============================================================================

def _detalle_nivel(s):
    """Texto corto del nivel: porcentaje si lo hay, si no lo que avisa el equipo."""
    if s["porcentaje"] is None:
        return s.get("alerta_texto") or s.get("lectura") or "sin dato"
    texto = "%.0f%%" % s["porcentaje"]
    if s["es_residuo"]:
        texto += " lleno"
    if s.get("alerta_texto"):
        texto += " (%s)" % s["alerta_texto"]
    return texto


def cargar_estado(ruta):
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def guardar_estado(ruta, estado):
    try:
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump(estado, f, indent=2, ensure_ascii=False)
    except OSError as e:
        print("  Aviso: no se pudo guardar el archivo de estado: %s" % e)


def filtrar_novedades(resultados, estado_previo, horas_repetir):
    """
    Devuelve solo lo que amerita un correo nuevo, para no llenar la casilla:
      - un suministro que empeoro de estado
      - o que sigue mal pero ya paso el tiempo de recordatorio
    """
    ahora = datetime.now()
    pendientes = []
    for r in resultados:
        if r["estado"] not in (AVISO, CRITICO, ERROR):
            continue
        items = []
        if r["error"]:
            claves = [("%s|error" % r["ip"], r["estado"], "Sin comunicacion")]
        else:
            claves = [("%s|%s" % (r["ip"], s["indice"]), s["estado"],
                       "%s: %s" % (s["descripcion"], _detalle_nivel(s)))
                      for s in r["suministros"]
                      if s["estado"] in (AVISO, CRITICO)]
        for clave, est, detalle in claves:
            previo = estado_previo.get(clave, {})
            est_previo = previo.get("estado")
            avisar = False
            if est_previo != est:
                avisar = True
            else:
                try:
                    ultimo = datetime.strptime(previo.get("ultimo_aviso", ""),
                                               "%Y-%m-%d %H:%M:%S")
                    if ahora - ultimo >= timedelta(hours=horas_repetir):
                        avisar = True
                except ValueError:
                    avisar = True
            if avisar:
                items.append(detalle)
                estado_previo[clave] = {
                    "estado": est,
                    "ultimo_aviso": ahora.strftime("%Y-%m-%d %H:%M:%S"),
                }
        if items:
            pendientes.append((r, items))

    # Limpiar los que ya se resolvieron.
    activos = set()
    for r in resultados:
        activos.add("%s|error" % r["ip"])
        for s in r["suministros"]:
            activos.add("%s|%s" % (r["ip"], s["indice"]))
    for clave in list(estado_previo.keys()):
        if clave in activos:
            sigue_mal = False
            for r in resultados:
                if r["error"] and clave == "%s|error" % r["ip"]:
                    sigue_mal = True
                for s in r["suministros"]:
                    if clave == "%s|%s" % (r["ip"], s["indice"]) and \
                            s["estado"] in (AVISO, CRITICO):
                        sigue_mal = True
            if not sigue_mal:
                estado_previo.pop(clave, None)
    return pendientes


def enviar_correo(cfg_correo, asunto, cuerpo_texto, cuerpo_html=None):
    servidor = cfg_correo.get("servidor")
    if not servidor:
        raise RuntimeError("Falta configurar 'servidor' en la seccion correo")

    clave = cfg_correo.get("clave") or os.environ.get(
        cfg_correo.get("clave_env", "TONER_SMTP_CLAVE"), ""
    )
    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = cfg_correo.get("de") or cfg_correo.get("usuario", "")
    destinos = cfg_correo.get("para", [])
    if isinstance(destinos, str):
        destinos = [destinos]
    msg["To"] = ", ".join(destinos)
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(cuerpo_texto)
    if cuerpo_html:
        msg.add_alternative(cuerpo_html, subtype="html")

    puerto = int(cfg_correo.get("puerto", 587))
    timeout = float(cfg_correo.get("timeout", 20))
    if cfg_correo.get("ssl"):
        smtp = smtplib.SMTP_SSL(servidor, puerto, timeout=timeout)
    else:
        smtp = smtplib.SMTP(servidor, puerto, timeout=timeout)
    try:
        smtp.ehlo()
        if cfg_correo.get("tls", True) and not cfg_correo.get("ssl"):
            smtp.starttls()
            smtp.ehlo()
        if cfg_correo.get("usuario"):
            smtp.login(cfg_correo["usuario"], clave)
        smtp.send_message(msg)
    finally:
        smtp.quit()


def armar_correo(pendientes):
    lineas = ["Impresoras que requieren atencion:", ""]
    filas_html = []
    for r, items in pendientes:
        titulo = "%s (%s)%s" % (r["nombre"], r["ip"],
                                " - " + r["ubicacion"] if r["ubicacion"] else "")
        lineas.append("* " + titulo)
        for it in items:
            lineas.append("    - " + it)
        lineas.append("")
        filas_html.append(
            "<li><b>%s</b><ul>%s</ul></li>"
            % (html.escape(titulo),
               "".join("<li>%s</li>" % html.escape(i) for i in items))
        )
    lineas.append("Generado automaticamente por Monitor de Toner v%s el %s."
                  % (__version__, datetime.now().strftime("%d/%m/%Y %H:%M")))
    cuerpo_html = (
        '<div style="font-family:Segoe UI,Arial,sans-serif">'
        "<h3>Impresoras que requieren atencion</h3><ul>%s</ul>"
        '<p style="color:#6b7a8c;font-size:12px">Generado automaticamente el %s.</p></div>'
        % ("".join(filas_html), datetime.now().strftime("%d/%m/%Y %H:%M"))
    )
    criticos = sum(1 for r, _ in pendientes if r["estado"] == CRITICO)
    asunto = "[Toner] %d impresora(s) requieren atencion%s" % (
        len(pendientes), " - %d CRITICO" % criticos if criticos else ""
    )
    return asunto, "\n".join(lineas), cuerpo_html


# ==============================================================================
#  SECCION 8 - Descubrimiento de impresoras en la red
# ==============================================================================

def descubrir(red, comunidad="public", timeout=1.0, hilos=64):
    base = red.split("/")[0].rsplit(".", 1)[0]
    print("Buscando impresoras en %s.1 - %s.254 ...\n" % (base, base))
    print("  %-16s %-15s %s" % ("IP", "MARCA", "NOMBRE / MODELO"))
    print("  " + "-" * 74)
    hallados = []
    lock = threading.Lock()
    sem = threading.Semaphore(hilos)

    def probar(ip):
        with sem:
            c = SNMPClient(ip, community=comunidad, timeout=timeout, retries=0)
            descr = c.get_one(OID_SYS_DESCR)
            if descr is None:
                return
            nombre = c.get_one(OID_SYS_NAME, "") or ""
            modelo = c.get_one(OID_PRT_NAME, "") or ""
            oid_emp = c.get_one(OID_SYS_OBJECT_ID, "")
            marca = detectar_fabricante(
                {"sysDescr": descr, "modelo": modelo, "sysName": nombre}, oid_emp
            )
            es_impresora = c.get_one(OID_SUP_DESC + ".1.1") is not None or bool(modelo)
            with lock:
                hallados.append({
                    "ip": ip, "sysName": str(nombre), "modelo": str(modelo),
                    "marca": marca, "descr": str(descr)[:70],
                    "impresora": es_impresora,
                })
                print("  %-16s %-15s %s"
                      % (ip, marca, str(nombre or modelo or descr)[:44]))

    hs = [threading.Thread(target=probar, args=("%s.%d" % (base, i),), daemon=True)
          for i in range(1, 255)]
    for h in hs:
        h.start()
    for h in hs:
        h.join()

    impresoras = [h for h in hallados if h["impresora"]]
    print("\n%d equipos respondieron, %d parecen impresoras.\n"
          % (len(hallados), len(impresoras)))
    if impresoras:
        por_marca = {}
        for h in impresoras:
            por_marca[h["marca"]] = por_marca.get(h["marca"], 0) + 1
        print("Por marca: %s\n"
              % ", ".join("%s %d" % (m, n) for m, n in sorted(por_marca.items())))
        print("Podes copiar esto a tu archivo de configuracion:\n")
        bloque = []
        for h in impresoras:
            nombre = h["sysName"] or h["modelo"] or h["ip"]
            if h["marca"] != "Desconocido" and h["marca"].lower() not in nombre.lower():
                nombre = "%s %s" % (h["marca"], nombre)
            bloque.append({"nombre": nombre, "ip": h["ip"], "ubicacion": ""})
        print(json.dumps({"impresoras": bloque}, indent=2, ensure_ascii=False))
    return impresoras


def diagnostico(ip, comunidad="public", puerto=161, version=2):
    """Vuelca los datos crudos de una impresora. Sirve para ver por que un
    modelo no informa lo esperado, o para ajustar el programa a una marca."""
    c = SNMPClient(ip, community=comunidad, port=puerto, timeout=4,
                   retries=1, version=version)
    print("\n=== DIAGNOSTICO DE %s (SNMP v%s, comunidad '%s') ===\n"
          % (ip, "1" if version == 1 else "2c", comunidad))

    basicos = [("sysDescr", OID_SYS_DESCR), ("sysObjectID", OID_SYS_OBJECT_ID),
               ("sysName", OID_SYS_NAME), ("modelo", OID_PRT_NAME),
               ("serie", OID_PRT_SERIAL), ("paginas", OID_PAGINAS)]
    equipo = {}
    for nombre, oid in basicos:
        equipo[nombre] = c.get_one(oid)
        print("  %-12s %s" % (nombre + ":", equipo[nombre]))
    marca = detectar_fabricante(equipo, equipo.get("sysObjectID"))
    print("  %-12s %s" % ("marca:", marca))

    print("\n--- Tabla de suministros (prtMarkerSupplies) ---")
    vacia = True
    for base, etiqueta in ((OID_SUP_DESC, "descripcion"), (OID_SUP_TYPE, "tipo"),
                           (OID_SUP_LEVEL, "nivel"), (OID_SUP_MAX, "maximo")):
        for oid, val in c.walk(base):
            vacia = False
            print("  %-12s [%s] = %s" % (etiqueta, _indice(oid, base), val))
    if vacia:
        print("  (vacia: el equipo no publica suministros por SNMP)")

    print("\n--- Tabla de alertas (prtAlertTable) ---")
    hay = False
    for oid, val in c.walk(OID_ALERT_CODE):
        hay = True
        i = _indice(oid, OID_ALERT_CODE)
        print("  alerta [%s]  codigo=%s  grupo=%s  indice=%s  sev=%s  %s"
              % (i, val,
                 c.get_one(OID_ALERT_GROUP + "." + i),
                 c.get_one(OID_ALERT_GROUP_INDEX + "." + i),
                 c.get_one(OID_ALERT_SEVERITY + "." + i),
                 c.get_one(OID_ALERT_DESC + "." + i, "")))
    if not hay:
        print("  (sin alertas activas)")

    if marca == "Brother":
        print("\n--- Datos propietarios de Brother ---")
        crudo = c.get_one(OID_BROTHER_MANTENIMIENTO)
        if crudo:
            print("  brInfoMaintenance = %s" % crudo)
            print("  (formato no documentado por el fabricante; si tu modelo no"
                  "\n   informa porcentaje, guardá esta línea para analizarla)")
        else:
            print("  (no responde ese OID)")
    print()


# ==============================================================================
#  SECCION 9 - Configuracion y linea de comandos
# ==============================================================================

CONFIG_EJEMPLO = {
    "snmp": {"comunidad": "public", "puerto": 161, "timeout": 3,
             "reintentos": 2, "version": 2},
    "umbrales": {"aviso": 20, "critico": 10},
    "solo_toner": True,
    "respaldo_web": False,
    "horas_entre_avisos": 24,
    "salida": {"csv": "historial_toner.csv", "html": "reporte_toner.html",
               "estado": "estado_toner.json"},
    "correo": {
        "activo": False, "servidor": "smtp.office365.com", "puerto": 587,
        "tls": True, "ssl": False, "usuario": "alertas@ejemplo.com",
        "clave_env": "TONER_SMTP_CLAVE", "de": "alertas@ejemplo.com",
        "para": ["soporte@ejemplo.com"],
    },
    "impresoras": [
        {"nombre": "Ricoh Recepcion", "ip": "192.168.1.50", "ubicacion": "Planta baja"},
        {"nombre": "Ricoh Administracion", "ip": "192.168.1.51",
         "ubicacion": "Piso 1", "umbral_aviso": 30},
        {"nombre": "Brother Ventas", "ip": "192.168.1.60", "ubicacion": "Ventas"},
        {"nombre": "Ricoh Deposito", "ip": "192.168.1.52", "ubicacion": "Deposito",
         "metodo": "snmp", "comunidad": "public"},
    ],
}


def cargar_config(ruta):
    if not os.path.exists(ruta):
        raise SystemExit(
            "No encuentro el archivo de configuracion '%s'.\n"
            "Podes crear uno de ejemplo con:  python %s --crear-config %s"
            % (ruta, os.path.basename(sys.argv[0]), ruta)
        )
    with open(ruta, encoding="utf-8") as f:
        return json.load(f)


def una_pasada(cfg, args):
    resultados = consultar_todas(cfg, hilos=int(cfg.get("hilos", 8)))
    if not args.silencioso:
        imprimir_consola(resultados)

    salida = cfg.get("salida", {})
    if salida.get("csv"):
        guardar_csv(resultados, salida["csv"])
    if salida.get("html"):
        guardar_html(resultados, salida["html"])
        if not args.silencioso:
            print(" Reporte HTML: %s" % os.path.abspath(salida["html"]))

    cfg_correo = cfg.get("correo", {})
    if cfg_correo.get("activo") and not args.sin_correo:
        ruta_estado = salida.get("estado", "estado_toner.json")
        previo = cargar_estado(ruta_estado)
        pendientes = filtrar_novedades(
            resultados, previo, float(cfg.get("horas_entre_avisos", 24))
        )
        if pendientes:
            asunto, texto, cuerpo_html = armar_correo(pendientes)
            try:
                enviar_correo(cfg_correo, asunto, texto, cuerpo_html)
                print(" Correo de aviso enviado a: %s"
                      % ", ".join(cfg_correo.get("para", [])))
                guardar_estado(ruta_estado, previo)
            except Exception as e:  # noqa: BLE001
                print(" No se pudo enviar el correo: %s" % e)
        else:
            guardar_estado(ruta_estado, previo)
            if not args.silencioso:
                print(" Sin novedades para avisar por correo.")

    peor = max((ORDEN_GRAVEDAD[r["estado"]] for r in resultados), default=0)
    if peor >= ORDEN_GRAVEDAD[ERROR]:
        return 3
    if peor >= ORDEN_GRAVEDAD[CRITICO]:
        return 2
    if peor >= ORDEN_GRAVEDAD[AVISO]:
        return 1
    return 0


def main():
    ap = argparse.ArgumentParser(
        description="Monitor de toner para impresoras de red (Ricoh, Brother y otras)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("-c", "--config", default="impresoras.json",
                    help="archivo de configuracion (por defecto impresoras.json)")
    ap.add_argument("--ip", help="consultar una sola impresora por IP, sin configuracion")
    ap.add_argument("--comunidad", default="public",
                    help="comunidad SNMP para --ip y --descubrir")
    ap.add_argument("--metodo", choices=["snmp", "web"], default="snmp",
                    help="metodo de lectura para --ip")
    ap.add_argument("--descubrir", metavar="RED",
                    help="buscar impresoras en una red, ej: 192.168.1.0/24")
    ap.add_argument("--diagnostico", metavar="IP",
                    help="volcar los datos crudos de una impresora")
    ap.add_argument("--puerto", type=int, default=161,
                    help="puerto SNMP para --ip y --diagnostico")
    ap.add_argument("--snmp-version", type=int, choices=[1, 2], default=2,
                    help="version SNMP para --ip y --diagnostico")
    ap.add_argument("--crear-config", metavar="RUTA",
                    help="generar un archivo de configuracion de ejemplo")
    ap.add_argument("--demonio", action="store_true",
                    help="quedarse ejecutando y revisar cada cierto tiempo")
    ap.add_argument("--intervalo", type=int, default=60,
                    help="minutos entre revisiones en modo demonio (por defecto 60)")
    ap.add_argument("--sin-correo", action="store_true",
                    help="no enviar correos en esta ejecucion")
    ap.add_argument("--silencioso", action="store_true",
                    help="no imprimir en pantalla (para tareas programadas)")
    ap.add_argument("--version", action="version", version="Monitor de Toner " + __version__)
    args = ap.parse_args()

    if args.crear_config:
        if os.path.exists(args.crear_config):
            raise SystemExit("Ya existe '%s'. Borralo o elegi otro nombre."
                             % args.crear_config)
        with open(args.crear_config, "w", encoding="utf-8") as f:
            json.dump(CONFIG_EJEMPLO, f, indent=2, ensure_ascii=False)
        print("Configuracion de ejemplo creada en '%s'." % args.crear_config)
        print("Editala con las IP reales de las Ricoh y volve a ejecutar.")
        return 0

    if args.descubrir:
        descubrir(args.descubrir, comunidad=args.comunidad)
        return 0

    if args.diagnostico:
        try:
            diagnostico(args.diagnostico, comunidad=args.comunidad,
                        puerto=args.puerto, version=args.snmp_version)
        except SNMPError as e:
            print("\nNo se pudo consultar: %s\n" % e)
            return 3
        return 0

    if args.ip:
        cfg = {
            "snmp": {"comunidad": args.comunidad, "puerto": args.puerto,
                     "version": args.snmp_version},
            "umbrales": {"aviso": 20, "critico": 10},
            "salida": {},
            "impresoras": [{"nombre": args.ip, "ip": args.ip, "metodo": args.metodo}],
        }
    else:
        cfg = cargar_config(args.config)

    if args.demonio:
        print("Modo demonio: revisando cada %d minutos. Ctrl+C para salir."
              % args.intervalo)
        try:
            while True:
                una_pasada(cfg, args)
                time.sleep(max(60, args.intervalo * 60))
        except KeyboardInterrupt:
            print("\nDetenido por el usuario.")
            return 0

    return una_pasada(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
