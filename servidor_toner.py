#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
 SERVIDOR DE MONITOREO DE TONER
================================================================================
 Servicio que queda corriendo 24/7. Consulta las impresoras cada cierto tiempo
 y publica un panel web para verlo desde cualquier navegador de la red.

 Uso:
     python servidor_toner.py
     python servidor_toner.py --puerto 8080 --config impresoras.json

 Despues abrir en el navegador:  http://<ip-del-servidor>:8080

 No requiere instalar nada con pip. Usa monitor_toner.py, que debe estar
 en la misma carpeta.
================================================================================
"""

import argparse
import json
import os
import socket
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import monitor_toner as mt
except ImportError:
    sys.exit("Falta monitor_toner.py: tiene que estar en la misma carpeta que este archivo.")

__version__ = "1.0"


# ==============================================================================
#  Estado compartido
# ==============================================================================

class Estado:
    """Guarda la ultima lectura. Lo escribe el hilo lector, lo leen las visitas."""

    def __init__(self):
        self.lock = threading.Lock()
        self.resultados = []
        self.ultima_lectura = None
        self.leyendo = False
        self.proxima_lectura = None
        self.lecturas_hechas = 0
        self.arranque = datetime.now()

    def instantanea(self):
        with self.lock:
            return {
                "impresoras": [_limpiar(r) for r in self.resultados],
                "resumen": _resumen(self.resultados),
                "ultima_lectura": (self.ultima_lectura.isoformat()
                                   if self.ultima_lectura else None),
                "proxima_lectura": (self.proxima_lectura.isoformat()
                                    if self.proxima_lectura else None),
                "leyendo": self.leyendo,
                "lecturas_hechas": self.lecturas_hechas,
                "arranque": self.arranque.isoformat(),
                "version": __version__,
            }


ESTADO = Estado()
CFG = {}
PEDIDO_LECTURA = threading.Event()

# Ruta del archivo de configuracion y candado para escribirlo. El panel permite
# dar de alta y apartar impresoras, y esas dos cosas tocan el mismo archivo.
RUTA_CONFIG = "impresoras.json"
CFG_LOCK = threading.Lock()


def _ruta_hermana(nombre):
    """Un archivo al lado del .py, sin depender de desde donde se ejecuto."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), nombre)


def ip_valida(texto):
    partes = str(texto).strip().split(".")
    if len(partes) != 4:
        return False
    for p in partes:
        if not p.isdigit() or not 0 <= int(p) <= 255 or (len(p) > 1 and p[0] == "0"):
            return False
    return True


def _guardar_config():
    """Reescribe impresoras.json sin riesgo de dejarlo a medias."""
    destino = RUTA_CONFIG if os.path.isabs(RUTA_CONFIG) else _ruta_hermana(RUTA_CONFIG)
    temporal = destino + ".tmp"
    with open(temporal, "w", encoding="utf-8") as f:
        json.dump(CFG, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(temporal, destino)


def _leer_apartadas():
    try:
        with open(_ruta_hermana("impresoras_sin_acceso.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {"impresoras": d}
    except (FileNotFoundError, ValueError):
        return {"_nota": "Impresoras apartadas del monitor por no responder.",
                "impresoras": []}


def _guardar_apartadas(d):
    destino = _ruta_hermana("impresoras_sin_acceso.json")
    temporal = destino + ".tmp"
    with open(temporal, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(temporal, destino)


def _limpiar(r):
    """Deja solo lo que el panel necesita."""
    return {
        "nombre": r["nombre"],
        "sucursal": r.get("sucursal") or "SIN SUCURSAL",
        "grupo": r.get("grupo") or "SIN GRUPO",
        "ubicacion": r.get("ubicacion", ""),
        "ip": r["ip"],
        "estado": r["estado"],
        "error": r["error"],
        "marca": r["equipo"].get("fabricante", ""),
        "modelo": str(r["equipo"].get("modelo") or "")[:48],
        "serie": str(r["equipo"].get("serie") or ""),
        "paginas": r["equipo"].get("paginas"),
        "alertas": r["equipo"].get("alertas", []),
        "momento": r["momento"],
        "suministros": [{
            "descripcion": s["descripcion"],
            "color": s["color"],
            "porcentaje": s["porcentaje"],
            "estado": s["estado"],
            "residuo": s["es_residuo"],
            "aviso": s.get("alerta_texto", ""),
            "lectura": s["lectura"],
        } for s in r["suministros"]],
    }


def _resumen(resultados):
    conteo = {e: 0 for e in (mt.OK, mt.AVISO, mt.CRITICO, mt.DESCONOCIDO, mt.ERROR)}
    for r in resultados:
        conteo[r["estado"]] = conteo.get(r["estado"], 0) + 1
    conteo["total"] = len(resultados)
    return conteo


# ==============================================================================
#  Hilo lector
# ==============================================================================

def hilo_lector():
    intervalo = max(60, int(CFG.get("servidor", {}).get("intervalo_minutos", 10)) * 60)
    while True:
        with ESTADO.lock:
            ESTADO.leyendo = True
        inicio = time.time()
        try:
            resultados = mt.consultar_todas(CFG, hilos=int(CFG.get("hilos", 12)))
        except Exception as e:  # noqa: BLE001 - el servicio no debe caerse nunca
            print("  [lector] error inesperado: %s" % e)
            resultados = []

        if resultados:
            with ESTADO.lock:
                ESTADO.resultados = resultados
                ESTADO.ultima_lectura = datetime.now()
                ESTADO.lecturas_hechas += 1
            _tareas_posteriores(resultados)

        tardanza = time.time() - inicio
        with ESTADO.lock:
            ESTADO.leyendo = False
            ESTADO.proxima_lectura = datetime.fromtimestamp(time.time() + intervalo)
        print("  [lector] %d impresoras en %.1f s  (%s)"
              % (len(resultados), tardanza,
                 " ".join("%s:%d" % (k, v) for k, v in _resumen(resultados).items()
                          if v and k != "total")))

        # Espera el intervalo, salvo que alguien pida una lectura desde el panel.
        PEDIDO_LECTURA.wait(timeout=intervalo)
        PEDIDO_LECTURA.clear()


def _tareas_posteriores(resultados):
    """Historial en CSV y aviso por correo, igual que la version de consola."""
    salida = CFG.get("salida", {})
    try:
        if salida.get("csv"):
            mt.guardar_csv(resultados, salida["csv"])
        if salida.get("html"):
            mt.guardar_html(resultados, salida["html"])
    except OSError as e:
        print("  [lector] no se pudo escribir el historial: %s" % e)

    # Pedidos de toner: primero cerramos los que ya fueron repuestos y despues
    # armamos los nuevos. En ese orden, una impresora a la que le cambiaron el
    # toner y volvio a bajar puede pedir de nuevo sin quedar trabada.
    try:
        cerrar_pedidos_repuestos(resultados)
        revisar_umbrales(resultados)
    except Exception as e:  # noqa: BLE001 - el servicio no debe caerse nunca
        print("  [pedidos] error al revisar umbrales: %s" % e)

    correo = CFG.get("correo", {})
    if not correo.get("activo"):
        return
    ruta = salida.get("estado", "estado_toner.json")
    previo = mt.cargar_estado(ruta)
    pendientes = mt.filtrar_novedades(
        resultados, previo, float(CFG.get("horas_entre_avisos", 24))
    )
    if pendientes:
        try:
            asunto, texto, cuerpo = mt.armar_correo(pendientes)
            mt.enviar_correo(correo, asunto, texto, cuerpo)
            print("  [correo] aviso enviado (%d impresora/s)" % len(pendientes))
        except Exception as e:  # noqa: BLE001
            print("  [correo] no se pudo enviar: %s" % e)
    mt.guardar_estado(ruta, previo)


# ==============================================================================
#  Sucursales y pedidos automaticos de toner
# ==============================================================================
# La direccion y la ciudad no salen de la impresora: las carga el usuario una
# sola vez por sucursal, desde el panel. El pedido las toma de ahi.

PEDIDOS_LOCK = threading.Lock()


def _leer_json_hermano(nombre, vacio):
    try:
        with open(_ruta_hermana(nombre), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else vacio
    except (FileNotFoundError, ValueError):
        return dict(vacio)


def _guardar_json_hermano(nombre, datos):
    destino = _ruta_hermana(nombre)
    temporal = destino + ".tmp"
    with open(temporal, "w", encoding="utf-8") as f:
        json.dump(datos, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(temporal, destino)


def leer_sucursales():
    return _leer_json_hermano("sucursales.json", {"sucursales": []})


def mapa_sucursales():
    """{nombre de sucursal: {direccion, ciudad}}"""
    return {s.get("sucursal", ""): s for s in leer_sucursales().get("sucursales", [])}


def leer_pedidos():
    return _leer_json_hermano("pedidos_toner.json", {"pedidos": []})


# ---- armado del mensaje -------------------------------------------------

# A quien se le manda y quienes pueden firmar. Todo se edita desde el panel,
# en "Pedir toner": si entra un tecnico nuevo o cambia el proveedor, no hay
# que tocar codigo.
# Dos proveedores: Proveedor B atiende las Kyocera y Samsung, Proveedor A el resto.
# El que tiene "marcas" vacio es el que recibe todo lo que no cae en otro.
PROVEEDORES_POR_DEFECTO = [
    {"id": "proveedor_a", "nombre": "Proveedor A", "numero": "595210000000",
     "marcas": []},
    {"id": "proveedor_b", "nombre": "Proveedor B", "numero": "",
     # taskalfa y ecosys son lineas Kyocera: sirven cuando el equipo no
     # declara bien el fabricante pero si el modelo.
     "marcas": ["kyocera", "samsung", "taskalfa", "ecosys"]},
]

TECNICO_POR_DEFECTO = {
    "id": "tecnico-demo",
    "nombre": "Nombre Apellido",
    "correo": "tecnico@empresa-demo.com",
    "telefono": "0981000000",
    "entidad": "Empresa Demo S.A.",
}


def _id_desde_nombre(nombre, tomados):
    base = "".join(c if c.isalnum() else "-" for c in str(nombre).lower())
    base = "-".join(x for x in base.split("-") if x) or "tecnico"
    cand, n = base, 2
    while cand in tomados:
        cand = "%s-%d" % (base, n)
        n += 1
    return cand


def leer_config_pedido():
    """Proveedor, lista de tecnicos y cual esta firmando ahora."""
    d = _leer_json_hermano("config_pedido.json", {}) or {}
    salida = {}

    provs = []
    tomados_p = set()
    for pr in d.get("proveedores", []):
        if not isinstance(pr, dict) or not str(pr.get("nombre", "")).strip():
            continue
        pid = str(pr.get("id", "")).strip() or _id_desde_nombre(pr["nombre"], tomados_p)
        if pid in tomados_p:
            pid = _id_desde_nombre(pr["nombre"], tomados_p)
        tomados_p.add(pid)
        marcas = pr.get("marcas", [])
        if isinstance(marcas, str):
            marcas = [x.strip() for x in marcas.split(",")]
        provs.append({
            "id": pid,
            "nombre": str(pr.get("nombre", "")).strip(),
            "numero": solo_digitos(pr.get("numero", "")),
            "marcas": [str(m).strip().lower() for m in marcas if str(m).strip()],
        })

    if not provs:
        # Archivo viejo de un solo proveedor: lo convertimos sin perder el numero.
        provs = [dict(x) for x in PROVEEDORES_POR_DEFECTO]
        if str(d.get("proveedor_numero", "")).strip():
            provs[0]["numero"] = solo_digitos(d["proveedor_numero"])
        if str(d.get("proveedor_nombre", "")).strip():
            nom = d["proveedor_nombre"].strip()
            if nom.lower() not in ("proveedor de tóner", "proveedor de toner"):
                provs[0]["nombre"] = nom
    salida["proveedores"] = provs

    tecnicos = []
    tomados = set()
    for t in d.get("tecnicos", []):
        if not isinstance(t, dict) or not str(t.get("nombre", "")).strip():
            continue
        tid = str(t.get("id", "")).strip() or _id_desde_nombre(t["nombre"], tomados)
        if tid in tomados:
            tid = _id_desde_nombre(t["nombre"], tomados)
        tomados.add(tid)
        tecnicos.append({
            "id": tid,
            "nombre": str(t.get("nombre", "")).strip(),
            "correo": str(t.get("correo", "")).strip(),
            "telefono": str(t.get("telefono", "")).strip(),
            "entidad": str(t.get("entidad", "")).strip(),
        })

    # Arranque limpio o archivo viejo de un solo solicitante: lo convertimos.
    if not tecnicos:
        if str(d.get("nombre", "")).strip():
            tecnicos = [{
                "id": _id_desde_nombre(d["nombre"], set()),
                "nombre": str(d.get("nombre", "")).strip(),
                "correo": str(d.get("correo", "")).strip(),
                "telefono": str(d.get("telefono", "")).strip(),
                "entidad": str(d.get("entidad", "")).strip(),
            }]
        else:
            tecnicos = [dict(TECNICO_POR_DEFECTO)]

    actual = str(d.get("tecnico_actual", "")).strip()
    if actual not in {t["id"] for t in tecnicos}:
        actual = tecnicos[0]["id"]

    salida["tecnicos"] = tecnicos
    salida["tecnico_actual"] = actual
    return salida


def proveedor_para(marca, modelo="", cfg=None):
    """A que proveedor le toca ese equipo, segun la marca que informa por SNMP.

    Proveedor B lleva Kyocera y Samsung; lo demas va al proveedor general. Miramos
    tambien el modelo porque hay equipos que no declaran bien el fabricante
    (una TASKalfa es Kyocera aunque la planilla diga otra cosa).
    """
    c = cfg or leer_config_pedido()
    provs = c["proveedores"]
    texto = ("%s %s" % (marca or "", modelo or "")).lower()
    for pr in provs:
        for m in pr["marcas"]:
            if m and m in texto:
                return pr
    for pr in provs:
        if not pr["marcas"]:
            return pr
    return provs[0]


def proveedor_por_id(id_prov, cfg=None):
    c = cfg or leer_config_pedido()
    for pr in c["proveedores"]:
        if pr["id"] == id_prov:
            return pr
    return None


def tecnico_que_firma(cfg=None, id_pedido=None):
    c = cfg or leer_config_pedido()
    buscado = id_pedido or c.get("tecnico_actual")
    for t in c["tecnicos"]:
        if t["id"] == buscado:
            return t
    return c["tecnicos"][0]


def solo_digitos(texto):
    return "".join(c for c in str(texto) if c.isdigit())

def texto_pedido(p, cfg=None):
    """El mensaje tal cual se manda, con los datos del tecnico al pie."""
    c = cfg or leer_config_pedido()
    t = tecnico_que_firma(c, p.get("tecnico"))
    filas = [
        ("Serie de equipo", p.get("serie", "")),
        ("Modelo de equipo", p.get("modelo", "")),
        ("Contador a la fecha", p.get("contador", "")),
        ("Colores que se precisan", ", ".join(p.get("colores", []))),
        ("Dirección de asistencia", p.get("direccion", "")),
        ("Ciudad", p.get("ciudad", "")),
        ("Nombre del solicitante", t["nombre"]),
        ("Correo", t["correo"]),
        ("Teléfono de contacto", t["telefono"]),
        ("Entidad", t["entidad"]),
    ]
    return ("Solicitud de Tóner:\n\n"
            + "\n".join("* %s: %s" % (k, v) for k, v in filas))


def _nivel_negro(r):
    """El porcentaje de toner negro que informa ese equipo, o None."""
    for s in r.get("suministros", []):
        if not s.get("es_residuo") and s.get("porcentaje") is not None:
            return float(s["porcentaje"])
    return None


def cerrar_pedidos_repuestos(resultados):
    """Saca de la bandeja los pedidos de impresoras a las que ya le cambiaron
    el toner.

    Lo detectamos de dos formas: la impresora volvio a estado OK, o el nivel
    subio bastante respecto de cuando se pidio. Un toner no se llena solo, asi
    que si subio es porque alguien puso uno nuevo, y ese es justamente el dato
    que interesa: el de reserva se consumio.
    """
    por_ip = {}
    for r in resultados:
        ip = r.get("ip")
        if ip:
            por_ip[ip] = r

    ahora = datetime.now()
    cerrados = 0
    with PEDIDOS_LOCK:
        archivo = leer_pedidos()
        for p in archivo.get("pedidos", []):
            if p.get("estado") not in ("pendiente", "enviado"):
                continue
            r = por_ip.get(p.get("ip"))
            if not r or r.get("estado") == "ERROR":
                continue

            nivel_ahora = _nivel_negro(r)
            antes = p.get("nivel_al_pedir")
            repuesto = False

            if r.get("estado") == "OK":
                repuesto = True
            elif nivel_ahora is not None and antes is not None:
                # 15 puntos de suba no pasan por redondeo ni por ruido del
                # sensor: es un cartucho nuevo.
                if nivel_ahora - float(antes) >= 15:
                    repuesto = True

            if repuesto:
                p["estado"] = "repuesto"
                p["repuesto_el"] = ahora.isoformat(timespec="seconds")
                p["nivel_al_reponer"] = nivel_ahora
                cerrados += 1

        if cerrados:
            try:
                _guardar_json_hermano("pedidos_toner.json", archivo)
                print("  [pedidos] %d pedido/s cerrado/s: le cambiaron el toner"
                      % cerrados)
            except OSError as e:
                print("  [pedidos] no se pudo guardar el cierre: %s" % e)
                return 0
    return cerrados


def _colores_que_faltan(r):
    """Que consumible pedir. El parque es monocromatico: siempre toner negro.

    Si alguna vez entra una impresora a color, hay que sacar "solo_negro" de
    impresoras.json y volver a mirar esta funcion.
    """
    return ["Negro"]


def revisar_umbrales(resultados):
    """Arma un pedido por cada impresora que cayo bajo su umbral.

    No repite: si ya hay un pedido pendiente para esa impresora, o si se envio
    uno hace poco, lo saltea. Devuelve cuantos pedidos nuevos quedaron.
    """
    ajustes = CFG.get("pedidos_automaticos", {})
    if not ajustes.get("activo", True):
        return 0

    disparo = str(ajustes.get("disparar_en", "AVISO")).upper()
    quiero = ("CRITICO",) if disparo == "CRITICO" else ("CRITICO", "AVISO")
    dias = float(ajustes.get("dias_entre_pedidos", 15))
    ahora = datetime.now()
    sucs = mapa_sucursales()

    with PEDIDOS_LOCK:
        archivo = leer_pedidos()
        pedidos = archivo.setdefault("pedidos", [])

        pendiente_de = {p["ip"] for p in pedidos if p.get("estado") == "pendiente"}
        ultimo_envio = {}
        for p in pedidos:
            if p.get("estado") == "enviado" and p.get("enviado_el"):
                previo = ultimo_envio.get(p["ip"])
                if not previo or p["enviado_el"] > previo:
                    ultimo_envio[p["ip"]] = p["enviado_el"]

        nuevos = 0
        for r in resultados:
            if r.get("estado") not in quiero:
                continue
            ip = r.get("ip")
            if not ip or ip in pendiente_de:
                continue
            anterior = ultimo_envio.get(ip)
            if anterior:
                try:
                    cuando = datetime.fromisoformat(anterior)
                    if (ahora - cuando).total_seconds() < dias * 86400:
                        continue
                except ValueError:
                    pass

            sucursal = r.get("sucursal") or ""
            ficha = sucs.get(sucursal, {})
            equipo = r.get("equipo", {})
            marca = equipo.get("fabricante", "")
            modelo = equipo.get("modelo", "")
            paginas = equipo.get("paginas")
            prov = proveedor_para(marca, modelo)

            pedidos.append({
                "id": "%s-%s" % (ip.replace(".", "_"), ahora.strftime("%Y%m%d%H%M%S")),
                "ip": ip,
                "grupo": r.get("grupo", ""),
                "sucursal": sucursal,
                "ubicacion": r.get("ubicacion", ""),
                "serie": equipo.get("serie") or "",
                "modelo": " ".join(x for x in (marca, modelo)
                                   if x and x != "Desconocido"),
                "contador": "" if paginas is None else str(paginas),
                "marca": marca,
                "proveedor": prov["id"],
                "nivel_al_pedir": _nivel_negro(r),
                "colores": _colores_que_faltan(r),
                "direccion": ficha.get("direccion", ""),
                "ciudad": ficha.get("ciudad", ""),
                "estado_equipo": r.get("estado"),
                "creado_el": ahora.isoformat(timespec="seconds"),
                "estado": "pendiente",
                "enviado_el": None,
            })
            nuevos += 1

        if nuevos:
            # El historial no crece para siempre: guardamos los ultimos 400.
            if len(pedidos) > 400:
                archivo["pedidos"] = pedidos[-400:]
            try:
                _guardar_json_hermano("pedidos_toner.json", archivo)
            except OSError as e:
                print("  [pedidos] no se pudo guardar: %s" % e)
                return 0
            print("  [pedidos] %d pedido/s de toner armado/s" % nuevos)
        return nuevos


def marcar_pedido(id_pedido, nuevo_estado):
    with PEDIDOS_LOCK:
        archivo = leer_pedidos()
        for p in archivo.get("pedidos", []):
            if p.get("id") == id_pedido:
                p["estado"] = nuevo_estado
                if nuevo_estado == "enviado":
                    p["enviado_el"] = datetime.now().isoformat(timespec="seconds")
                elif nuevo_estado == "pendiente":
                    # Si vuelve atras, la fecha de envio ya no vale: sino queda
                    # un pedido "pendiente" con fecha de mandado.
                    p["enviado_el"] = None
                    p.pop("repuesto_el", None)
                    p.pop("nivel_al_reponer", None)
                _guardar_json_hermano("pedidos_toner.json", archivo)
                return p
    return None


# ==============================================================================
#  Servidor HTTP
# ==============================================================================

class Manejador(BaseHTTPRequestHandler):
    server_version = "MonitorToner/" + __version__

    def log_message(self, formato, *args):
        pass  # sin ruido en consola

    def _responder(self, codigo, tipo, cuerpo, descarga=None):
        if isinstance(cuerpo, str):
            cuerpo = cuerpo.encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        if descarga:
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % descarga)
        self.end_headers()
        try:
            self.wfile.write(cuerpo)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        ruta = self.path.split("?")[0]

        if ruta in ("/", "/index.html"):
            self._responder(200, "text/html; charset=utf-8", PAGINA)

        elif ruta == "/api/estado":
            datos = ESTADO.instantanea()
            # Marcamos las que ya tienen pedido abierto: el panel las muestra
            # como "ya pedido" en vez de ofrecer pedir de nuevo.
            abiertos = {}
            for p in leer_pedidos().get("pedidos", []):
                if p.get("estado") in ("pendiente", "enviado") and p.get("ip"):
                    previo = abiertos.get(p["ip"])
                    if not previo or p.get("creado_el", "") > previo.get("creado_el", ""):
                        abiertos[p["ip"]] = p
            for imp in datos.get("impresoras", []):
                p = abiertos.get(imp.get("ip"))
                if p:
                    imp["pedido"] = {"estado": p["estado"],
                                     "cuando": p.get("enviado_el") or p.get("creado_el")}
            self._responder(200, "application/json; charset=utf-8",
                            json.dumps(datos, ensure_ascii=False))

        elif ruta == "/api/refrescar":
            PEDIDO_LECTURA.set()
            self._responder(200, "application/json", '{"ok":true}')

        elif ruta == "/api/historial":
            csv = CFG.get("salida", {}).get("csv", "historial_toner.csv")
            if os.path.exists(csv):
                with open(csv, "rb") as f:
                    self._responder(200, "text/csv; charset=utf-8", f.read(),
                                    descarga=os.path.basename(csv))
            else:
                self._responder(404, "text/plain; charset=utf-8",
                                "Todavia no hay historial.")

        elif ruta == "/api/guardadas":
            # Equipos que la empresa conserva pero que no se consultan por SNMP.
            try:
                aqui = os.path.dirname(os.path.abspath(__file__))
                with open(os.path.join(aqui, "impresoras_guardadas.json"),
                          encoding="utf-8") as f:
                    self._responder(200, "application/json; charset=utf-8",
                                    f.read().encode("utf-8"))
            except FileNotFoundError:
                self._responder(200, "application/json; charset=utf-8",
                                b'{"equipos":[]}')
            except Exception as e:
                self._responder(500, "application/json; charset=utf-8",
                                json.dumps({"error": str(e)}).encode("utf-8"))

        elif ruta.startswith("/static/"):
            # Tipografia propia, servida por el mismo servidor: el panel se ve
            # igual en una red sin salida a internet.
            self._estatico(ruta)

        elif ruta.startswith("/fuentes/"):
            # Nunito Sans, servida desde la carpeta del proyecto. Sin internet.
            nombre = os.path.basename(ruta)
            if not nombre.endswith(".woff2"):
                return self._responder(404, "text/plain", "No existe.")
            try:
                with open(os.path.join(_ruta_hermana("fuentes"), nombre), "rb") as f:
                    cuerpo = f.read()
            except OSError:
                return self._responder(404, "text/plain", "Falta esa fuente.")
            self.send_response(200)
            self.send_header("Content-Type", "font/woff2")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            try:
                self.wfile.write(cuerpo)
            except (BrokenPipeError, ConnectionResetError):
                pass

        elif ruta == "/api/sucursales":
            self._responder(200, "application/json; charset=utf-8",
                            json.dumps(leer_sucursales(), ensure_ascii=False))

        elif ruta == "/api/config-pedido":
            self._responder(200, "application/json; charset=utf-8",
                            json.dumps(leer_config_pedido(), ensure_ascii=False))

        elif ruta == "/api/pedidos":
            d = leer_pedidos()
            cfgp = leer_config_pedido()
            pedidos = []
            for p in d.get("pedidos", []):
                pr = (proveedor_por_id(p.get("proveedor"), cfgp)
                      or proveedor_para(p.get("marca", ""), p.get("modelo", ""), cfgp))
                pedidos.append(dict(p, mensaje=texto_pedido(p, cfgp),
                                    proveedor=pr["id"],
                                    proveedor_nombre=pr["nombre"],
                                    proveedor_numero=pr["numero"]))
            pedidos.sort(key=lambda p: p.get("creado_el", ""), reverse=True)
            self._responder(200, "application/json; charset=utf-8",
                            json.dumps({"pedidos": pedidos}, ensure_ascii=False))

        elif ruta == "/api/apartadas":
            d = _leer_apartadas()
            self._responder(200, "application/json; charset=utf-8",
                            json.dumps(d, ensure_ascii=False))

        elif ruta == "/api/grupos":
            # Para los desplegables del formulario de alta.
            with CFG_LOCK:
                ims = list(CFG.get("impresoras", []))
            grupos, sucs = [], {}
            for p in ims:
                g, s = p.get("grupo", ""), p.get("sucursal", "")
                if g and g not in grupos:
                    grupos.append(g)
                if s:
                    sucs.setdefault(g, [])
                    if s not in sucs[g]:
                        sucs[g].append(s)
            self._responder(200, "application/json; charset=utf-8",
                            json.dumps({"grupos": sorted(grupos),
                                        "sucursales": {k: sorted(v)
                                                       for k, v in sucs.items()}},
                                       ensure_ascii=False))

        elif ruta == "/salud":
            with ESTADO.lock:
                viva = ESTADO.ultima_lectura is not None
            self._responder(200 if viva else 503, "text/plain",
                            "ok" if viva else "sin lecturas todavia")
        else:
            self._responder(404, "text/plain; charset=utf-8", "No existe esa pagina.")

    # ------------------------------------------------------------------
    #  Altas y bajas desde el panel
    # ------------------------------------------------------------------

    def _cuerpo_json(self):
        largo = int(self.headers.get("Content-Length") or 0)
        if largo <= 0 or largo > 100000:
            return None
        return json.loads(self.rfile.read(largo).decode("utf-8"))

    TIPOS = {".woff2": "font/woff2", ".woff": "font/woff", ".css": "text/css",
             ".js": "application/javascript", ".png": "image/png",
             ".svg": "image/svg+xml", ".ico": "image/x-icon"}

    def _estatico(self, ruta):
        """Sirve archivos de la carpeta static/, sin dejar salir de ahi."""
        raiz = _ruta_hermana("static")
        pedido = os.path.normpath(os.path.join(raiz, ruta[len("/static/"):]))
        if not pedido.startswith(raiz + os.sep):
            return self._responder(403, "text/plain; charset=utf-8", "Fuera de lugar.")
        if not os.path.isfile(pedido):
            return self._responder(404, "text/plain; charset=utf-8", "No existe.")
        tipo = self.TIPOS.get(os.path.splitext(pedido)[1].lower(),
                              "application/octet-stream")
        with open(pedido, "rb") as f:
            cuerpo = f.read()
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "public, max-age=604800")
        self.end_headers()
        try:
            self.wfile.write(cuerpo)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _ok(self, mensaje, **extra):
        d = {"ok": True, "mensaje": mensaje}
        d.update(extra)
        self._responder(200, "application/json; charset=utf-8",
                        json.dumps(d, ensure_ascii=False))

    def _falla(self, mensaje, codigo=400):
        self._responder(codigo, "application/json; charset=utf-8",
                        json.dumps({"ok": False, "mensaje": mensaje},
                                   ensure_ascii=False))

    def do_POST(self):
        ruta = self.path.split("?")[0]
        try:
            datos = self._cuerpo_json()
        except (ValueError, UnicodeDecodeError):
            return self._falla("No entendí los datos enviados.")
        if datos is None:
            return self._falla("Vinieron vacíos los datos.")

        if ruta == "/api/agregar":
            return self._alta(datos)
        if ruta == "/api/sucursales":
            return self._guardar_sucursales(datos)
        if ruta == "/api/config-pedido":
            return self._guardar_config_pedido(datos)
        if ruta == "/api/pedido-estado":
            return self._estado_pedido(datos)
        if ruta == "/api/pedido-manual":
            return self._pedido_manual(datos)
        if ruta == "/api/apartar":
            return self._apartar(datos)
        if ruta == "/api/restaurar":
            return self._restaurar(datos)
        self._falla("No existe esa acción.", 404)

    def _alta(self, d):
        ip = str(d.get("ip", "")).strip()
        grupo = str(d.get("grupo", "")).strip().upper()
        sucursal = str(d.get("sucursal", "")).strip().upper()
        ubicacion = str(d.get("ubicacion", "")).strip().upper()
        marca = str(d.get("marca", "")).strip()

        if not ip_valida(ip):
            return self._falla("La IP «%s» no tiene forma de IP. "
                               "Tiene que ser algo como 192.168.30.15." % ip)
        if not sucursal:
            return self._falla("Falta la sucursal.")
        if not ubicacion:
            return self._falla("Falta el sector o ubicación.")
        if not grupo:
            return self._falla("Falta el grupo.")

        try:
            aviso = int(d.get("umbral_aviso") or 30)
        except (TypeError, ValueError):
            aviso = 30
        aviso = min(90, max(1, aviso))

        nueva = {
            "nombre": ("%s %s %s" % (sucursal, marca, ubicacion)).replace("  ", " ").strip(),
            "grupo": grupo,
            "sucursal": sucursal,
            "ubicacion": ubicacion,
            "ip": ip,
            "umbral_aviso": aviso,
        }

        with CFG_LOCK:
            ims = CFG.setdefault("impresoras", [])
            repetida = next((p for p in ims if p.get("ip") == ip), None)
            if repetida:
                return self._falla("Esa IP ya está cargada: %s."
                                   % repetida.get("nombre", ip))
            # la deja junto a las de su misma sucursal
            ultimas = [i for i, p in enumerate(ims)
                       if p.get("sucursal") == sucursal]
            ims.insert(ultimas[-1] + 1 if ultimas else len(ims), nueva)
            try:
                _guardar_config()
            except OSError as e:
                ims.remove(nueva)
                return self._falla("No se pudo guardar el archivo: %s" % e, 500)
            total = len(ims)

        # Que la lea ya mismo, sin esperar al proximo ciclo.
        PEDIDO_LECTURA.set()
        self._ok("Se agregó «%s». La estoy consultando ahora." % nueva["nombre"],
                 impresora=nueva, total=total)

    def _guardar_sucursales(self, d):
        lista = d.get("sucursales")
        if not isinstance(lista, list):
            return self._falla("No vino la lista de sucursales.")
        limpias = []
        for s in lista[:300]:
            if not isinstance(s, dict):
                continue
            nombre = str(s.get("sucursal", "")).strip()
            if not nombre:
                continue
            limpias.append({
                "sucursal": nombre,
                "grupo": str(s.get("grupo", "")).strip(),
                "direccion": str(s.get("direccion", "")).strip()[:400],
                "ciudad": str(s.get("ciudad", "")).strip()[:120],
            })
        actual = leer_sucursales()
        actual["sucursales"] = limpias
        try:
            _guardar_json_hermano("sucursales.json", actual)
        except OSError as e:
            return self._falla("No se pudo guardar: %s" % e, 500)
        # Los pedidos que ya estaban armados sin direccion se completan ahora.
        porNombre = {s["sucursal"]: s for s in limpias}
        completados = 0
        with PEDIDOS_LOCK:
            archivo = leer_pedidos()
            for p in archivo.get("pedidos", []):
                if p.get("estado") != "pendiente":
                    continue
                if p.get("direccion") and p.get("ciudad"):
                    continue
                ficha = porNombre.get(p.get("sucursal", ""))
                if ficha and ficha["direccion"] and ficha["ciudad"]:
                    p["direccion"] = ficha["direccion"]
                    p["ciudad"] = ficha["ciudad"]
                    completados += 1
            if completados:
                try:
                    _guardar_json_hermano("pedidos_toner.json", archivo)
                except OSError:
                    completados = 0

        cargadas = sum(1 for s in limpias if s["direccion"] and s["ciudad"])
        aviso = "Guardado. %d de %d sucursales tienen dirección y ciudad." % (
            cargadas, len(limpias))
        if completados:
            aviso += " Completé %d pedido%s que estaba%s esperando la dirección." % (
                completados, "s" if completados > 1 else "",
                "n" if completados > 1 else "")
        self._ok(aviso, cargadas=cargadas, total=len(limpias),
                 completados=completados)

    def _guardar_config_pedido(self, d):
        nueva = leer_config_pedido()

        # ---- lista de tecnicos ----
        if "tecnicos" in d:
            lista = d.get("tecnicos")
            if not isinstance(lista, list) or not lista:
                return self._falla("Tiene que quedar al menos un técnico.")
            limpios, tomados = [], set()
            for t in lista[:40]:
                if not isinstance(t, dict):
                    continue
                nombre = str(t.get("nombre", "")).strip()[:120]
                if not nombre:
                    continue
                correo = str(t.get("correo", "")).strip()[:160]
                telefono = str(t.get("telefono", "")).strip()[:40]
                entidad = str(t.get("entidad", "")).strip()[:120]
                if not (correo and telefono and entidad):
                    return self._falla(
                        "A «%s» le falta correo, teléfono o entidad." % nombre)
                tid = str(t.get("id", "")).strip()
                if not tid or tid in tomados:
                    tid = _id_desde_nombre(nombre, tomados)
                tomados.add(tid)
                limpios.append({"id": tid, "nombre": nombre, "correo": correo,
                                "telefono": telefono, "entidad": entidad})
            if not limpios:
                return self._falla("Tiene que quedar al menos un técnico con nombre.")
            nueva["tecnicos"] = limpios
            if nueva.get("tecnico_actual") not in tomados:
                nueva["tecnico_actual"] = limpios[0]["id"]

        if "tecnico_actual" in d:
            pedido = str(d.get("tecnico_actual", "")).strip()
            if pedido not in {t["id"] for t in nueva["tecnicos"]}:
                return self._falla("Ese técnico no está en la lista.")
            nueva["tecnico_actual"] = pedido

        if "proveedores" in d:
            lista = d.get("proveedores")
            if not isinstance(lista, list) or not lista:
                return self._falla("Tiene que quedar al menos un proveedor.")
            limpios, tomados = [], set()
            for pr in lista[:20]:
                if not isinstance(pr, dict):
                    continue
                nombre = str(pr.get("nombre", "")).strip()[:120]
                if not nombre:
                    continue
                crudo = str(pr.get("numero", ""))
                numero = solo_digitos(crudo)
                if numero and not 8 <= len(numero) <= 15:
                    return self._falla(
                        "El número de «%s» («%s») no parece un WhatsApp. Va con "
                        "código de país y sin signos: para Paraguay, 595 y después "
                        "el número sin el 0." % (nombre, crudo.strip()))
                marcas = pr.get("marcas", [])
                if isinstance(marcas, str):
                    marcas = marcas.split(",")
                marcas = [str(m).strip().lower() for m in marcas if str(m).strip()]
                pid = str(pr.get("id", "")).strip()
                if not pid or pid in tomados:
                    pid = _id_desde_nombre(nombre, tomados)
                tomados.add(pid)
                limpios.append({"id": pid, "nombre": nombre,
                                "numero": numero, "marcas": marcas})
            if not limpios:
                return self._falla("Tiene que quedar al menos un proveedor con nombre.")
            if not any(not pr["marcas"] for pr in limpios):
                return self._falla(
                    "Uno de los proveedores tiene que quedar sin marcas: ese recibe "
                    "todo lo que no cae en los demás. Dejale el campo de marcas vacío.")
            nueva["proveedores"] = limpios

        try:
            _guardar_json_hermano("config_pedido.json", nueva)
        except OSError as e:
            return self._falla("No se pudo guardar: %s" % e, 500)
        firma = tecnico_que_firma(nueva)
        sin_num = [pr["nombre"] for pr in nueva["proveedores"] if not pr["numero"]]
        aviso = "Guardado. %d técnico%s y %d proveedor%s; firma %s." % (
            len(nueva["tecnicos"]), "s" if len(nueva["tecnicos"]) > 1 else "",
            len(nueva["proveedores"]),
            "es" if len(nueva["proveedores"]) > 1 else "", firma["nombre"])
        if sin_num:
            aviso += " Ojo: %s todavía no tiene número, sus pedidos no se pueden enviar." % (
                " y ".join(sin_num))
        self._ok(aviso, config=nueva)

    def _pedido_manual(self, d):
        """Anota en la bandeja un pedido hecho a mano desde Pedir toner.

        Entra ya como "enviado": el usuario acaba de abrir WhatsApp con el
        mensaje. Asi queda el mismo rastro que con los automaticos, y cuenta
        para no repetir el pedido de ese equipo.
        """
        ip = str(d.get("ip", "")).strip()
        ahora = datetime.now()

        sucursal = str(d.get("sucursal", "")).strip()
        ubicacion = str(d.get("ubicacion", "")).strip()
        grupo = ""
        if ip:
            with CFG_LOCK:
                equipo = next((x for x in CFG.get("impresoras", [])
                               if x.get("ip") == ip), None)
            if equipo:
                sucursal = sucursal or equipo.get("sucursal", "")
                ubicacion = ubicacion or equipo.get("ubicacion", "")
                grupo = equipo.get("grupo", "")

        colores = d.get("colores") or ["Negro"]
        if isinstance(colores, str):
            colores = [colores]

        nuevo = {
            "id": "manual-%s" % ahora.strftime("%Y%m%d%H%M%S"),
            "ip": ip,
            "grupo": grupo,
            "sucursal": sucursal or "(cargado a mano)",
            "ubicacion": ubicacion or "—",
            "serie": str(d.get("serie", "")).strip(),
            "modelo": str(d.get("modelo", "")).strip(),
            "contador": str(d.get("contador", "")).strip(),
            "colores": [str(c) for c in colores][:6],
            "direccion": str(d.get("direccion", "")).strip(),
            "ciudad": str(d.get("ciudad", "")).strip(),
            "marca": str(d.get("modelo", "")).strip(),
            "proveedor": str(d.get("proveedor", "")).strip(),
            "tecnico": str(d.get("tecnico", "")).strip(),
            "estado_equipo": "MANUAL",
            "origen": "manual",
            "creado_el": ahora.isoformat(timespec="seconds"),
            "estado": "enviado",
            "enviado_el": ahora.isoformat(timespec="seconds"),
            "nivel_al_pedir": None,
        }

        with PEDIDOS_LOCK:
            archivo = leer_pedidos()
            pedidos = archivo.setdefault("pedidos", [])
            # Si ya habia uno pendiente para ese equipo, este lo reemplaza.
            if ip:
                for p in pedidos:
                    if p.get("ip") == ip and p.get("estado") == "pendiente":
                        p["estado"] = "enviado"
                        p["enviado_el"] = nuevo["enviado_el"]
            pedidos.append(nuevo)
            if len(pedidos) > 400:
                archivo["pedidos"] = pedidos[-400:]
            try:
                _guardar_json_hermano("pedidos_toner.json", archivo)
            except OSError as e:
                return self._falla("No se pudo anotar el pedido: %s" % e, 500)

        self._ok("Pedido anotado como enviado.", id=nuevo["id"])

    def _estado_pedido(self, d):
        id_pedido = str(d.get("id", "")).strip()
        estado = str(d.get("estado", "")).strip()
        if estado not in ("enviado", "descartado", "pendiente"):
            return self._falla("Ese estado no existe.")
        p = marcar_pedido(id_pedido, estado)
        if not p:
            return self._falla("No encuentro ese pedido.", 404)
        dicho = {"enviado": "Marcado como enviado",
                 "descartado": "Pedido descartado",
                 "pendiente": "Vuelto a pendiente"}[estado]
        self._ok("%s: %s · %s." % (dicho, p.get("sucursal", ""),
                                   p.get("ubicacion", "")))

    def _apartar(self, d):
        ip = str(d.get("ip", "")).strip()
        motivo = str(d.get("motivo", "")).strip() or "Apartada desde el panel"
        with CFG_LOCK:
            ims = CFG.get("impresoras", [])
            p = next((x for x in ims if x.get("ip") == ip), None)
            if not p:
                return self._falla("No tengo ninguna impresora con esa IP.", 404)
            ims.remove(p)
            try:
                _guardar_config()
            except OSError as e:
                ims.append(p)
                return self._falla("No se pudo guardar el archivo: %s" % e, 500)
            total = len(ims)

        fuera = _leer_apartadas()
        guardada = dict(p)
        guardada["motivo"] = motivo
        guardada["apartada_el"] = datetime.now().strftime("%Y-%m-%d")
        fuera.setdefault("impresoras", [])
        fuera["impresoras"] = [x for x in fuera["impresoras"] if x.get("ip") != ip]
        fuera["impresoras"].append(guardada)
        try:
            _guardar_apartadas(fuera)
        except OSError:
            pass
        self._ok("Aparté «%s». Queda registrada por si vuelve."
                 % p.get("nombre", ip), total=total)

    def _restaurar(self, d):
        ip = str(d.get("ip", "")).strip()
        fuera = _leer_apartadas()
        p = next((x for x in fuera.get("impresoras", []) if x.get("ip") == ip), None)
        if not p:
            return self._falla("Esa IP no está en la lista de apartadas.", 404)

        limpia = {k: v for k, v in p.items()
                  if k not in ("motivo", "apartada_el")}
        with CFG_LOCK:
            ims = CFG.setdefault("impresoras", [])
            if any(x.get("ip") == ip for x in ims):
                return self._falla("Esa IP ya está en el monitor.")
            ims.append(limpia)
            try:
                _guardar_config()
            except OSError as e:
                ims.remove(limpia)
                return self._falla("No se pudo guardar el archivo: %s" % e, 500)
            total = len(ims)

        fuera["impresoras"] = [x for x in fuera["impresoras"] if x.get("ip") != ip]
        try:
            _guardar_apartadas(fuera)
        except OSError:
            pass
        PEDIDO_LECTURA.set()
        self._ok("Volvió «%s» al monitor." % limpia.get("nombre", ip), total=total)


# ==============================================================================
#  Panel web
# ==============================================================================
# Todo va en un solo archivo, sin CDN ni fuentes externas: el servidor puede
# estar en una red sin salida a internet.

PAGINA = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>Monitor de Tóner · Empresa Demo</title>
<style>
@font-face{font-family:"Nunito Sans";font-weight:400;font-style:normal;font-display:swap;
  src:url(/fuentes/nunito-sans-400.woff2) format("woff2")}
@font-face{font-family:"Nunito Sans";font-weight:600;font-style:normal;font-display:swap;
  src:url(/fuentes/nunito-sans-600.woff2) format("woff2")}
@font-face{font-family:"Nunito Sans";font-weight:700;font-style:normal;font-display:swap;
  src:url(/fuentes/nunito-sans-700.woff2) format("woff2")}
@font-face{font-family:"Nunito Sans";font-weight:800;font-style:normal;font-display:swap;
  src:url(/fuentes/nunito-sans-800.woff2) format("woff2")}

:root{
  color-scheme:only light;
  --bg:#F4F7FB; --bg2:#FFFFFF; --bg3:#F1F5FA;
  --accent:#2D98DA; --accent-osc:#1F7FC0; --accent2:#4B6CF0;
  --success:#1FA971; --danger:#E5484D; --warning:#E8A317; --mudo:#6D5A99;
  --text:#1F2A37; --text2:#6B7787; --border:#E3E9F1; --sel:#E6F2FB; --hover:#F6F9FD;
  --side-w:250px;
  --sombra:0 4px 30px rgba(20,45,80,.08);
  --sombra-chica:0 2px 10px rgba(20,45,80,.07);
  --radio:20px;
  --c:#00A2E1; --m:#E5007E; --y:#E8C400; --k:#1F2A37;
  --mono:Consolas,"Cascadia Mono",ui-monospace,Menlo,monospace;
}
*{box-sizing:border-box}
[hidden]{display:none !important}
html,body{margin:0;padding:0}
body{
  background:var(--bg); color:var(--text);
  font-family:"Nunito Sans","Segoe UI",system-ui,sans-serif;
  font-size:14.5px; line-height:1.45; -webkit-font-smoothing:antialiased;
}

/* ══════════════ Barra lateral ══════════════ */
.sidebar{
  position:fixed; top:0; left:0; width:var(--side-w); height:100vh;
  background:linear-gradient(165deg,#4DB0F3 0%,#2D98DA 55%,#1D7EC4 100%);
  color:#fff; padding:22px 16px 18px; display:flex; flex-direction:column;
  z-index:40; transition:transform .22s ease;
}
.marca{
  display:flex; align-items:center; gap:12px; padding:2px 8px 20px;
  margin-bottom:12px; border-bottom:1px solid rgba(255,255,255,.22);
}
.logo{
  width:44px; height:44px; border-radius:14px; background:rgba(255,255,255,.2);
  display:grid; place-items:center; flex-shrink:0;
  box-shadow:inset 0 0 0 1px rgba(255,255,255,.25);
}
.logo svg{width:24px; height:24px}
.marca b{display:block; font-weight:800; font-size:15px; letter-spacing:.01em}
.marca small{display:block; font-size:12px; opacity:.9; font-weight:600}

#nav{display:flex; flex-direction:column; gap:4px}
#nav button{
  display:flex; align-items:center; gap:11px; width:100%; text-align:left;
  background:transparent; border:none; color:rgba(255,255,255,.92);
  font:inherit; font-weight:700; font-size:14px; cursor:pointer;
  padding:11px 13px; border-radius:13px; transition:background .14s,color .14s;
}
#nav button:hover{background:rgba(255,255,255,.15); color:#fff}
#nav button.activo{
  background:#fff; color:var(--accent); box-shadow:0 6px 18px rgba(10,60,110,.18);
}
#nav button svg{width:20px; height:20px; flex-shrink:0}
#nav button .cuentita{
  margin-left:auto; font-size:12px; font-weight:800; background:rgba(255,255,255,.22);
  padding:1px 8px; border-radius:999px; min-width:24px; text-align:center;
}
#nav button.activo .cuentita{background:var(--sel); color:var(--accent-osc)}
.side-pie{
  margin-top:auto; padding:14px 8px 0; border-top:1px solid rgba(255,255,255,.22);
  font-size:12px; opacity:.85; font-weight:600;
}

.velo{
  position:fixed; inset:0; background:rgba(16,38,64,.44); z-index:35;
  opacity:0; pointer-events:none; transition:opacity .2s;
}

/* ══════════════ Página ══════════════ */
.pagina{margin-left:var(--side-w); min-height:100vh; display:flex; flex-direction:column}

.topbar{
  position:sticky; top:0; z-index:20; background:rgba(244,247,251,.92);
  backdrop-filter:blur(8px); border-bottom:1px solid var(--border);
  display:flex; align-items:center; gap:14px; padding:0 26px; height:62px;
}
.btn-menu{
  display:none; width:40px; height:40px; border-radius:12px; border:none;
  background:var(--bg3); color:var(--text); cursor:pointer; place-items:center;
  flex-shrink:0;
}
.btn-menu svg{width:22px; height:22px}
.migas{
  font-size:14px; color:var(--text2); font-weight:600;
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
.migas b{color:var(--text); font-weight:800}
.fecha-hoy{font-size:13px; color:var(--text2); font-weight:600; white-space:nowrap}
.estado-conn{
  display:flex; align-items:center; gap:7px; font-size:12.5px; font-weight:700;
  color:var(--text2); white-space:nowrap;
}
.estado-conn .dot{
  width:9px; height:9px; border-radius:50%; background:var(--text2); flex-shrink:0;
}
.estado-conn .dot.bien{background:var(--success); box-shadow:0 0 0 3px rgba(31,169,113,.18)}
.estado-conn .dot.leyendo{background:var(--warning); animation:latido 1.1s infinite}
.estado-conn .dot.mal{background:var(--danger); box-shadow:0 0 0 3px rgba(229,72,77,.18)}
@keyframes latido{0%,100%{opacity:1}50%{opacity:.3}}

main{padding:24px 26px 40px; flex:1; max-width:1320px; width:100%}
h2{font-size:21px; font-weight:800; margin:0 0 3px}
.muted{color:var(--text2); font-size:13.5px; margin-bottom:18px}
.tab{display:none}
.tab.activa{display:block}

/* ══════════════ Tarjetas ══════════════ */
.card{
  background:var(--bg2); border:none; border-radius:var(--radio);
  padding:24px; margin-bottom:20px; box-shadow:var(--sombra);
}
.card.pegada{padding:0; overflow:hidden}

/* ══════════════ Marcadores ══════════════ */
.marcadores{
  display:grid; grid-template-columns:repeat(4,1fr); gap:14px; margin-bottom:20px;
}
.marcador{
  background:var(--bg2); border:2px solid transparent; border-radius:16px;
  box-shadow:var(--sombra-chica); padding:15px 17px; cursor:pointer;
  text-align:left; font:inherit; color:var(--text); transition:border-color .14s,transform .1s;
}
.marcador:hover{border-color:var(--border); transform:translateY(-1px)}
.marcador[aria-pressed="true"]{border-color:var(--accent); background:var(--sel)}
.marcador b{
  display:block; font-size:27px; font-weight:800; line-height:1.05; margin-bottom:2px;
}
.marcador span{
  display:block; font-size:11px; letter-spacing:.07em; text-transform:uppercase;
  color:var(--text2); font-weight:800;
}
.marcador.CRITICO b{color:var(--danger)}
.marcador.AVISO b{color:var(--warning)}
.marcador.OK b{color:var(--success)}
.marcador.ERROR b{color:var(--mudo)}
.ya-pedido{
  display:inline-block; margin-top:7px; font-size:11px; font-weight:800;
  padding:4px 11px; border-radius:999px; background:var(--bg3);
  color:var(--text2); text-transform:uppercase; letter-spacing:.04em;
  white-space:nowrap;
}
.ya-pedido.mandado{background:#E6F7EF; color:#13804F}
.btn-pedir.otra-vez{
  background:#fff; border-color:#D9E1EB; color:var(--text2); font-weight:700;
  margin-top:5px;
}
.btn-pedir.otra-vez:hover{background:var(--hover); border-color:var(--accent);
  color:var(--accent)}
.equipo.ya-pedido-fila .suministros{opacity:.62}
.equipo.ya-pedido-fila:hover .suministros{opacity:1}

/* ══════════════ Filtros ══════════════ */
.filtros{
  display:flex; align-items:center; gap:11px; flex-wrap:wrap; margin-bottom:18px;
}
.buscador{
  flex:1; min-width:230px; background:#fff; border:1px solid #D9E1EB;
  color:var(--text); border-radius:12px; padding:10px 14px; font-size:14.5px;
  font-family:inherit; transition:border-color .15s,box-shadow .15s;
}
.buscador:focus{
  outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(45,152,218,.16);
}
.pestanas{display:flex; gap:7px; flex-wrap:wrap}
.pestana{
  background:#fff; border:1px solid #D9E1EB; color:var(--text2);
  border-radius:999px; padding:8px 16px; font-size:13px; font-weight:700;
  font-family:inherit; cursor:pointer; transition:all .14s;
}
.pestana:hover{border-color:var(--accent); color:var(--accent)}
.pestana[aria-pressed="true"]{
  background:var(--accent); border-color:var(--accent); color:#fff;
  box-shadow:0 6px 16px rgba(45,152,218,.3);
}
.btn{
  display:inline-flex; align-items:center; justify-content:center; gap:6px;
  background:var(--accent); color:#fff; border:none; border-radius:999px;
  padding:10px 20px; font-weight:700; font-size:14px; font-family:inherit;
  cursor:pointer; transition:background .15s,box-shadow .15s;
}
.btn:hover{background:var(--accent-osc); box-shadow:0 8px 20px rgba(45,152,218,.32)}
.btn:disabled{opacity:.55; cursor:default; box-shadow:none}
.btn.claro{
  background:#fff; border:1px solid #D9E1EB; color:var(--text);
}
.btn.claro:hover{background:var(--hover); border-color:var(--accent); box-shadow:none}

/* ══════════════ Grupos y sucursales ══════════════ */
.grupo{margin-bottom:26px}
.grupo-tope{
  display:flex; align-items:center; gap:12px; margin-bottom:13px; padding:0 4px;
}
.grupo-tope h1{
  font-size:16px; font-weight:800; margin:0; letter-spacing:.02em;
  text-transform:uppercase; color:var(--text);
}
.grupo-tope .raya{flex:1; height:1px; background:var(--border)}
.grupo-tope .tot{font-size:12.5px; color:var(--text2); font-weight:700}
.grupo-tope .mal{
  font-size:12px; font-weight:800; padding:3px 11px; border-radius:999px;
  background:#FDECEC; color:#A3272B;
}

.sucursal{
  background:var(--bg2); border-radius:var(--radio); box-shadow:var(--sombra-chica);
  margin-bottom:14px; overflow:hidden;
}
.sucursal-tope{
  display:flex; align-items:center; gap:10px;
  padding:14px 20px; border-bottom:1px solid var(--border); background:#FAFCFE;
}
.sucursal-tope h3{font-size:14.5px; font-weight:800; margin:0}
.sucursal-tope .cuenta{margin-left:auto; font-size:12px; color:var(--text2); font-weight:700}
.foco{
  font-size:11px; font-weight:800; padding:3px 10px; border-radius:999px;
  text-transform:uppercase; letter-spacing:.04em;
}
.foco.OK{background:#E6F7EF; color:#13804F}
.foco.AVISO{background:#FDF3E0; color:#8A6000}
.foco.CRITICO{background:#FDECEC; color:#A3272B}
.foco.ERROR{background:#EFEBF7; color:#54457A}
.foco.DESCONOCIDO{background:var(--bg3); color:var(--text2)}

/* ══════════════ Equipo ══════════════ */
.equipo{
  display:grid; grid-template-columns:250px minmax(0,1fr) 112px; gap:20px;
  align-items:center;
  padding:14px 20px; border-bottom:1px solid #EEF2F7;
}
.equipo:last-child{border-bottom:none}
.equipo:hover{background:var(--hover)}
.equipo-id h4{font-size:14px; font-weight:800; margin:0 0 2px}
.equipo-id .ip{font-family:var(--mono); font-size:12px; color:var(--text2)}
.equipo-id .meta{font-size:11.5px; color:var(--text2); margin-top:3px}
.equipo-id .meta span{white-space:nowrap}
.suministros{display:flex; flex-direction:column; gap:7px; min-width:0}
.equipo-estado{text-align:right}
.tira{display:grid; grid-template-columns:118px minmax(0,1fr) 86px; gap:12px;
  align-items:center}
.nombre-sum{
  font-size:11.5px; color:var(--text2); font-weight:700; text-transform:uppercase;
  letter-spacing:.04em; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
}
.celdas{display:flex; gap:3px}
.celda{
  flex:1; height:11px; border-radius:3px; background:#E8EEF5; min-width:5px;
}
.celda.on{background:var(--text2)}
.celda.on.negro{background:var(--k)}
.celda.on.cian{background:var(--c)}
.celda.on.magenta{background:var(--m)}
.celda.on.amarillo{background:var(--y)}
.celda.on.residuo{background:var(--mudo)}
.celdas.sinDato .celda{background:#EDF1F6}
.porc{
  font-family:var(--mono); font-size:13px; font-weight:700; text-align:right;
  white-space:nowrap;
}
.porc.bajo{color:var(--danger)}
.porc.medio{color:var(--warning)}
.porc.alto{color:var(--success)}
.porc.nada{color:var(--text2); font-size:11px; font-family:inherit; font-weight:600;
  white-space:normal; line-height:1.25}
.aviso-equipo{
  font-size:12.5px; color:#8A6000; background:#FDF3E0; border-radius:9px;
  padding:6px 11px; font-weight:600;
}
.aviso-equipo.error{color:#54457A; background:#EFEBF7}

/* ══════════════ Tablas ══════════════ */
table{width:100%; border-collapse:separate; border-spacing:0; font-size:14px}
th{
  text-align:left; color:var(--text2); font-size:11.5px; font-weight:800;
  text-transform:uppercase; letter-spacing:.05em; background:#F6F9FC;
  padding:11px 16px; border-bottom:1px solid var(--border);
}
td{
  text-align:left; padding:12px 16px; border-bottom:1px solid #EEF2F7;
  vertical-align:middle;
}
tbody tr{transition:background .12s}
tbody tr:hover td{background:var(--hover)}
tbody tr:last-child td{border-bottom:none}
td.sec{font-weight:800}
td.ser{font-family:var(--mono); font-size:12.5px; color:var(--text2); white-space:nowrap}

/* ══════════════ Formulario ══════════════ */
form.alta{display:grid; grid-template-columns:repeat(3,1fr); gap:16px;
  align-items:start}
/* La ayuda cuelga debajo del campo sin empujar a los vecinos: si no, el
   campo que la tiene queda a distinta altura que los de al lado. */
form.alta label{position:relative; padding-bottom:0}
form.alta label:has(.ayuda){padding-bottom:20px}
form.alta .ayuda{position:absolute; left:0; right:0; bottom:0; margin:0}
form.alta label{display:flex; flex-direction:column; gap:6px; min-width:0}
form.alta label > span{
  font-size:11.5px; letter-spacing:.05em; text-transform:uppercase;
  color:var(--text2); font-weight:800;
}
form.alta label i{font-style:normal; text-transform:none; letter-spacing:0; font-weight:600}
form.alta input{
  width:100%; background:#fff; border:1px solid #D9E1EB; color:var(--text);
  border-radius:12px; padding:10px 14px; font-size:14.5px; font-family:inherit;
  transition:border-color .15s,box-shadow .15s;
}
form.alta input:focus{
  outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(45,152,218,.16);
}
form.alta input.ip{font-family:var(--mono)}
form.alta .acciones{
  grid-column:1/-1; display:flex; gap:13px; align-items:center; flex-wrap:wrap;
}
form.alta .pista{font-size:13px; color:var(--text2)}
.recado{
  grid-column:1/-1; font-size:13.5px; padding:12px 15px; border-radius:13px;
  font-weight:600; display:none;
}
.recado.bien{display:block; color:#13804F; background:#E6F7EF}
.recado.mal{display:block; color:#A3272B; background:#FDECEC}

/* ══════════════ Pedido por WhatsApp ══════════════ */
form.pedido .ancho-todo{grid-column:1/-1}
form.pedido .ancho2{grid-column:span 2}
form.pedido select{
  width:100%; background:#fff; border:1px solid #D9E1EB; color:var(--text);
  border-radius:12px; padding:10px 14px; font-size:14.5px; font-family:inherit;
}
form.pedido select:focus{
  outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(45,152,218,.16);
}
.colores{display:flex; gap:9px; flex-wrap:wrap; padding-top:2px}
.tilde{
  display:inline-flex !important; flex-direction:row !important; align-items:center;
  gap:7px; background:#fff; border:1px solid #D9E1EB; border-radius:999px;
  padding:8px 15px 8px 12px; font-size:13.5px; font-weight:700; cursor:pointer;
  white-space:nowrap;
  transition:all .14s; user-select:none;
}
.tilde:hover{border-color:var(--accent)}
.tilde:has(input:checked){background:var(--sel); border-color:var(--accent); color:var(--accent-osc)}
.tilde input{width:16px; height:16px; margin:0; accent-color:var(--accent); cursor:pointer}
.btn.verde{background:#25A75B}
.btn.verde:hover{background:#1C8A49; box-shadow:0 8px 20px rgba(37,167,91,.3)}
.btn.verde svg{flex-shrink:0}

.previa-bloque{margin-bottom:20px}
.previa-tope{
  display:flex; align-items:baseline; gap:10px; margin:0 4px 9px;
  font-size:11.5px; font-weight:800; letter-spacing:.05em; text-transform:uppercase;
  color:var(--text2);
}
.previa-tope .destino{
  font-family:var(--mono); letter-spacing:0; text-transform:none; font-weight:600;
}
.globo{
  background:#DCF8C6; border-radius:4px 16px 16px 16px; padding:15px 18px;
  max-width:560px; box-shadow:var(--sombra-chica); color:#111B21;
  font-size:14px; line-height:1.6; white-space:pre-wrap; word-break:break-word;
  font-family:"Nunito Sans","Segoe UI",system-ui,sans-serif;
}
.globo.vacio-previa{
  background:var(--bg3); color:var(--text2); font-style:italic; box-shadow:none;
}

.card.fijos{padding:18px 24px}
.fijos-tope{
  font-size:11.5px; font-weight:800; letter-spacing:.05em; text-transform:uppercase;
  color:var(--text2); margin-bottom:13px;
  display:flex; align-items:center; gap:12px;
}
.btn.chiquito{
  padding:5px 14px; font-size:12px; letter-spacing:0; text-transform:none;
  margin-left:auto;
}
.fijos-grilla{display:grid; grid-template-columns:repeat(5,1fr); gap:16px}
form.firma{padding-top:4px}
.sub-tope{
  font-size:11px; font-weight:800; letter-spacing:.06em; text-transform:uppercase;
  color:var(--text2); margin:18px 0 10px;
}
.sub-tope:first-child{margin-top:4px}
.pista-marcas{
  font-size:12.5px; line-height:1.55; color:var(--text2); margin:10px 0 2px;
}
.pista-marcas code{
  font-family:var(--mono); font-size:12px; background:var(--bg3);
  padding:2px 7px; border-radius:6px;
}
.pista-marcas b{color:var(--text)}
#tablaProveedores input{
  width:100%; background:#fff; border:1px solid #D9E1EB; color:var(--text);
  border-radius:10px; padding:8px 11px; font-size:13.5px; font-family:inherit;
}
#tablaProveedores input:focus{
  outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(45,152,218,.14);
}
#tablaProveedores td{padding:8px 10px}
#tablaProveedores th{padding:9px 10px}
#tablaProveedores input.num{font-family:var(--mono)}
.prov-et{
  font-size:11px; font-weight:800; padding:3px 10px; border-radius:999px;
  background:var(--sel); color:var(--accent-osc); text-transform:uppercase;
  letter-spacing:.04em; white-space:nowrap;
}
.prov-et.sin-numero{background:#FDF3E0; color:#8A6000}
#tablaTecnicos input{
  width:100%; background:#fff; border:1px solid #D9E1EB; color:var(--text);
  border-radius:10px; padding:8px 11px; font-size:13.5px; font-family:inherit;
}
#tablaTecnicos input:focus{
  outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(45,152,218,.14);
}
#tablaTecnicos td{padding:8px 10px}
#tablaTecnicos th{padding:9px 10px}
.quitar-tec{
  font:inherit; font-size:17px; line-height:1; cursor:pointer; color:var(--text2);
  background:transparent; border:1px solid transparent; border-radius:9px;
  padding:6px 10px; transition:all .14s;
}
.quitar-tec:hover{background:#FDECEC; color:var(--danger); border-color:#F0BDB9}
.btn.suelto{margin:12px 0 2px}
#pTecnico{font-weight:700}
form.firma .ayuda{
  font-size:11.5px; color:var(--text2); font-weight:600; line-height:1.4;
}
.nota-remitente{
  grid-column:1/-1; font-size:12.5px; line-height:1.55; color:var(--text2);
  background:var(--bg3); border-radius:12px; padding:11px 14px;
}
.nota-remitente b{color:var(--text)}
.fijos-grilla b{
  display:block; font-size:11px; color:var(--text2); font-weight:800;
  text-transform:uppercase; letter-spacing:.04em; margin-bottom:2px;
}
.fijos-grilla span{font-size:13.5px; word-break:break-word}

.btn-pedir{
  font:inherit; font-size:11.5px; font-weight:800; cursor:pointer; white-space:nowrap;
  padding:5px 12px; border-radius:999px; border:1px solid #BFE5CC;
  background:#EEF9F1; color:#15733F; margin-top:7px; transition:all .14s;
}
.btn-pedir:hover{background:#25A75B; border-color:#25A75B; color:#fff}

@media (max-width:1040px){
  form.pedido .ancho2{grid-column:span 2}
  .fijos-grilla{grid-template-columns:repeat(2,1fr)}
}
@media (max-width:560px){
  form.pedido .ancho2{grid-column:span 1}
  .fijos-grilla{grid-template-columns:1fr}
  .globo{max-width:100%}
}

/* ══════════════ Bandeja de pedidos ══════════════ */
.pedido-ficha{
  background:var(--bg2); border-radius:var(--radio); box-shadow:var(--sombra-chica);
  margin-bottom:14px; overflow:hidden;
}
.pedido-tope{
  display:flex; align-items:center; gap:11px; flex-wrap:wrap;
  padding:14px 20px; border-bottom:1px solid var(--border); background:#FAFCFE;
}
.pedido-tope h3{font-size:14.5px; font-weight:800; margin:0}
.pedido-tope .cuando{
  margin-left:auto; font-size:12px; color:var(--text2); font-weight:700;
  white-space:nowrap;
}
.pedido-cuerpo{
  display:grid; grid-template-columns:minmax(0,1fr) 230px; gap:20px; padding:18px 20px;
  align-items:start;
}
.pedido-cuerpo .globo{max-width:none; font-size:13.5px}
.pedido-datos{display:flex; flex-direction:column; gap:11px}
.pedido-acciones{display:flex; flex-direction:column; gap:9px}
.pedido-acciones .btn{width:100%}
.falta-dir{
  font-size:12.5px; line-height:1.5; color:#7A4E00; background:#FDF6E7;
  border:1px solid #EFDCB4; border-radius:12px; padding:10px 12px; font-weight:600;
}
.falta-dir a{color:#6B4400; font-weight:800}
.pedido-ficha.listo-no .pedido-tope{background:#FEFAF0}
.pedido-ficha.repuesto .pedido-tope{background:#F1FAF5}
.pedido-ficha.repuesto .globo{background:#EDF2EE; color:#4A5A52}
.etiq-colores{display:flex; gap:6px; flex-wrap:wrap}
.etiq-color{
  font-size:11px; font-weight:800; padding:3px 10px; border-radius:999px;
  background:var(--bg3); color:var(--text2); text-transform:uppercase;
  letter-spacing:.04em;
}
.etiq-color.Negro{background:#E7EAEE; color:#2B3440}
.etiq-color.Cian{background:#DFF3FC; color:#06607F}
.etiq-color.Magenta{background:#FCE4F1; color:#8E1157}
.etiq-color.Amarillo{background:#FCF4D6; color:#7A6000}

/* ══════════════ Sucursales ══════════════ */
#tablaSucursales input{
  width:100%; background:#fff; border:1px solid #D9E1EB; color:var(--text);
  border-radius:10px; padding:8px 11px; font-size:13.5px; font-family:inherit;
}
#tablaSucursales input:focus{
  outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(45,152,218,.14);
}
#tablaSucursales tr.incompleta td:first-child{box-shadow:inset 3px 0 0 var(--warning)}
#tablaSucursales td{padding:9px 14px}
.acciones-pie{
  display:flex; gap:13px; align-items:center; flex-wrap:wrap; margin:16px 0 4px;
}
.acciones-pie .pista{font-size:13px; color:var(--text2)}
#tab-sucursales .recado{display:none}
#tab-sucursales .recado.bien,#tab-sucursales .recado.mal{display:block; max-width:620px}

@media (max-width:1040px){
  .pedido-cuerpo{grid-template-columns:1fr}
}

/* ══════════════ Avisos ══════════════ */
.aviso-canon{
  margin-bottom:18px; padding:14px 17px; font-size:13.5px; line-height:1.55;
  color:#7A4E00; background:#FDF6E7; border-radius:14px;
  border:1px solid #EFDCB4;
}
.aviso-canon b{color:#6B4400; font-weight:800}
.marca-et{
  display:inline-block; font-size:10.5px; letter-spacing:.06em; font-weight:800;
  text-transform:uppercase; padding:2px 8px; border-radius:999px;
  background:#F4E9D4; color:#7A4E00; margin-right:7px;
}
.volver{
  font:inherit; font-size:12.5px; font-weight:700; cursor:pointer; white-space:nowrap;
  padding:7px 14px; border-radius:999px; border:1px solid #D9E1EB;
  background:#fff; color:var(--text); transition:all .14s;
}
.volver:hover{border-color:var(--accent); color:var(--accent); background:var(--sel)}
.volver:disabled{opacity:.5; cursor:default}

.vacio{
  text-align:center; padding:60px 20px; color:var(--text2); font-size:14.5px;
  background:var(--bg2); border-radius:var(--radio); box-shadow:var(--sombra-chica);
}

/* ══════════════ Pantallas chicas ══════════════ */
@media (max-width:1040px){
  .marcadores{grid-template-columns:repeat(2,1fr)}
  form.alta{grid-template-columns:repeat(2,1fr)}
}
@media (max-width:880px){
  .sidebar{transform:translateX(-105%)}
  .sidebar.abierta{transform:none}
  .velo.visible{opacity:1; pointer-events:auto}
  .pagina{margin-left:0}
  .btn-menu{display:grid}
  .topbar{padding:0 15px; gap:10px}
  main{padding:18px 15px 36px}
  .equipo{grid-template-columns:1fr; gap:11px}
  .equipo-estado{text-align:left}
  .tira{grid-template-columns:96px minmax(0,1fr) 80px; gap:9px}
  .fecha-hoy{display:none}
  table{font-size:13px}
  th,td{padding:10px 12px}
  .card{padding:18px}
}
@media (max-width:560px){
  .marcadores{grid-template-columns:repeat(2,1fr); gap:10px}
  form.alta{grid-template-columns:1fr}
  .nombre-sum{display:none}
  .tira{grid-template-columns:minmax(0,1fr) 76px}
  .tablita-scroll{overflow-x:auto}
}
@media (prefers-reduced-motion:reduce){
  *{transition:none !important; animation:none !important}
}
</style>
</head>
<body>

<aside class="sidebar" id="sidebar">
  <div class="marca">
    <div class="logo">
      <svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <rect x="3" y="8" width="18" height="9" rx="2"/>
        <path d="M7 8V6a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v2"/>
        <path d="M6.5 12.5h5"/>
      </svg>
    </div>
    <div><b>Empresa Demo</b><small>Monitor de Tóner</small></div>
  </div>
  <nav id="nav">
    <button data-vista="panel" class="activo">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <rect x="3" y="3" width="7" height="9" rx="1.5"/>
        <rect x="14" y="3" width="7" height="5" rx="1.5"/>
        <rect x="14" y="12" width="7" height="9" rx="1.5"/>
        <rect x="3" y="16" width="7" height="5" rx="1.5"/>
      </svg>
      Panel <span class="cuentita" id="cuentaPanel">—</span>
    </button>
    <button data-vista="alta">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <circle cx="12" cy="12" r="9"/><path d="M12 8v8M8 12h8"/>
      </svg>
      Agregar impresora
    </button>
    <button data-vista="pedidos">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <path d="M6 2h9l5 5v13a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2z"/>
        <path d="M14 2v6h6"/><path d="M9 14l2 2 4-4"/>
      </svg>
      Pedidos <span class="cuentita" id="cuentaPedidos">0</span>
    </button>
    <button data-vista="pedido">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 8.6 8.6 0 0 1-4-1L3 21l2.2-4.9A8.4 8.4
                 0 0 1 12 3a8.4 8.4 0 0 1 9 8.5z"/>
      </svg>
      Pedir tóner
    </button>
    <button data-vista="apartadas">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 3a9 9 0 1 0 9 9"/><path d="M12 7v5l3 2"/><path d="M17 3l4 4-4 4"/>
      </svg>
      Sin acceso <span class="cuentita" id="cuentaApartadas">0</span>
    </button>
    <button data-vista="guardadas">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <path d="M21 8l-9-5-9 5 9 5 9-5z"/><path d="M3 8v8l9 5 9-5V8"/>
      </svg>
      Guardadas <span class="cuentita" id="cuentaGuardadas">0</span>
    </button>
    <button data-vista="sucursales">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 21s-7-5.6-7-11a7 7 0 0 1 14 0c0 5.4-7 11-7 11z"/>
        <circle cx="12" cy="10" r="2.6"/>
      </svg>
      Sucursales <span class="cuentita" id="cuentaSucursales">0</span>
    </button>
  </nav>
  <div class="side-pie">Versión <span id="verPie">—</span> · Red interna</div>
</aside>
<div class="velo" id="velo"></div>

<div class="pagina">
<header class="topbar">
  <button class="btn-menu" id="btnMenu" aria-label="Abrir menú">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"
         stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg>
  </button>
  <div class="migas"><span>Proveedor A › </span><b id="migaSeccion">Panel</b></div>
  <div style="flex:1"></div>
  <span class="fecha-hoy" id="fechaHoy"></span>
  <div class="estado-conn">
    <span class="dot" id="dotConn"></span><span id="txtConn">iniciando…</span>
  </div>
  <button class="btn" id="btnActualizar">Actualizar</button>
</header>

<main>

  <!-- ═══════════ PANEL ═══════════ -->
  <section class="tab activa" id="tab-panel">
    <h2>Niveles de tóner</h2>
    <div class="muted">
      Se relee solo cada <span id="intervalo">—</span> ·
      <a href="/api/historial">Descargar historial</a>
    </div>

    <div class="marcadores" id="marcadores"></div>

    <div class="filtros">
      <input class="buscador" id="buscador" type="search"
             placeholder="Buscar sucursal, sector, IP o número de serie…" autocomplete="off">
      <button class="btn claro" id="btnTodas">Ver todas</button>
      <div class="pestanas" id="pestanas"></div>
    </div>

    <div id="hoja">
      <div class="vacio">Leyendo las impresoras por primera vez…</div>
    </div>
  </section>

  <!-- ═══════════ ALTA ═══════════ -->
  <section class="tab" id="tab-alta">
    <h2>Agregar una impresora</h2>
    <div class="muted">
      Se guarda en impresoras.json y se consulta al instante.
      No hace falta reiniciar el servicio.
    </div>
    <div class="card">
      <form class="alta" id="formAlta" autocomplete="off">
        <label><span>Sucursal</span>
          <input id="fSucursal" list="listaSucursales" required placeholder="SUCURSAL CENTRO"></label>
        <datalist id="listaSucursales"></datalist>

        <label><span>Sector o ubicación</span>
          <input id="fUbicacion" required placeholder="FACTURACIÓN"></label>

        <label><span>Dirección IP</span>
          <input id="fIp" class="ip" required placeholder="192.168.30.15" inputmode="decimal"></label>

        <label><span>Grupo</span>
          <input id="fGrupo" list="listaGrupos" required placeholder="GRUPO B"></label>
        <datalist id="listaGrupos"></datalist>

        <label><span>Marca <i>(opcional)</i></span>
          <input id="fMarca" list="listaMarcas" placeholder="Ricoh"></label>
        <datalist id="listaMarcas">
          <option>Ricoh</option><option>Kyocera</option><option>Samsung</option>
          <option>Canon</option><option>Brother</option><option>HP</option>
          <option>Epson</option>
        </datalist>

        <label><span>Avisar bajo %</span>
          <input id="fUmbral" type="number" min="1" max="90" value="30"></label>

        <div class="acciones">
          <button class="btn" type="submit" id="btnAlta">Agregar y leer ahora</button>
          <span class="pista">Si la sucursal ya existe, el grupo se completa solo.</span>
        </div>
        <div class="recado" id="recadoAlta"></div>
      </form>
    </div>
  </section>

  <!-- ═══════════ PEDIDOS ARMADOS ═══════════ -->
  <section class="tab" id="tab-pedidos">
    <h2>Pedidos de tóner</h2>
    <div class="muted">
      El monitor arma el pedido solo cuando una impresora cae bajo su umbral.
      Revisalo y mandalo con un clic. WhatsApp no deja enviar sin que una persona
      apriete el botón, así que ese paso queda tuyo.
    </div>
    <div class="filtros">
      <div class="pestanas" id="pestanasPedidos">
        <button class="pestana" data-estped="pendiente" aria-pressed="true">Pendientes</button>
        <button class="pestana" data-estped="enviado">Enviados</button>
        <button class="pestana" data-estped="repuesto">Repuestos</button>
        <button class="pestana" data-estped="descartado">Descartados</button>
      </div>
    </div>
    <div id="cajaPedidos"></div>
  </section>

  <!-- ═══════════ SUCURSALES ═══════════ -->
  <section class="tab" id="tab-sucursales">
    <h2>Direcciones de las sucursales</h2>
    <div class="muted">
      Cargalas una sola vez. El pedido de tóner completa solo la dirección y la
      ciudad según dónde esté la impresora. Podés poner la dirección escrita
      o pegar un enlace de Google Maps.
    </div>
    <div class="card pegada">
      <div class="tablita-scroll">
        <table id="tablaSucursales"><thead><tr>
          <th style="width:190px">Sucursal</th>
          <th style="width:150px">Grupo</th>
          <th>Dirección de asistencia</th>
          <th style="width:190px">Ciudad</th>
        </tr></thead><tbody></tbody></table>
      </div>
    </div>
    <div class="acciones-pie">
      <button class="btn" id="btnGuardarSuc">Guardar direcciones</button>
      <span class="pista" id="pistaSuc"></span>
    </div>
    <div class="recado" id="recadoSuc"></div>
  </section>

  <!-- ═══════════ PEDIR TÓNER ═══════════ -->
  <section class="tab" id="tab-pedido">
    <h2>Pedir tóner al proveedor</h2>
    <div class="muted">
      Arma el mensaje y lo abre en WhatsApp Web listo para enviar.
      El pedido sale desde tu número, el 0981000000.
    </div>

    <div class="card">
      <form class="alta pedido" id="formPedido" autocomplete="off">
        <label><span>Técnico solicitante</span>
          <select id="pTecnico"></select></label>

        <label><span>Proveedor</span>
          <select id="pProveedor"></select>
          <small class="ayuda" id="ayudaProv">Se elige solo según la marca.</small></label>

        <label class="ancho-todo"><span>Traer datos de una impresora del panel</span>
          <select id="pElegir">
            <option value="">— cargar a mano —</option>
          </select></label>

        <label><span>Serie del equipo</span>
          <input id="pSerie" required placeholder="G988X473338"></label>

        <label><span>Modelo del equipo</span>
          <input id="pModelo" required placeholder="RICOH MP 501"></label>

        <label><span>Contador a la fecha</span>
          <input id="pContador" required placeholder="91557" inputmode="numeric"></label>

        <label class="ancho-todo"><span>Colores que se precisan</span>
          <div class="colores" id="pColores">
            <label class="tilde"><input type="checkbox" value="Negro" checked> Negro</label>
          </div></label>

        <label class="ancho2"><span>Dirección de asistencia</span>
          <input id="pDireccion" required
                 placeholder="Av. Eusebio Ayala 1234 c/ Santísima Trinidad"></label>

        <label><span>Ciudad</span>
          <input id="pCiudad" required placeholder="Asunción"></label>

        <div class="acciones">
          <button class="btn verde" type="submit" id="btnPedido">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"
                 stroke-linecap="round" stroke-linejoin="round" width="17" height="17">
              <path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 8.6 8.6 0 0 1-4-1L3 21l2.2-4.9A8.4
                       8.4 0 0 1 12 3a8.4 8.4 0 0 1 9 8.5z"/>
            </svg>
            Enviar pedido
          </button>
          <button class="btn claro" type="button" id="btnCopiar">Copiar el texto</button>
          <button class="btn claro" type="button" id="btnLimpiar">Limpiar</button>
          <span class="pista">Se abre WhatsApp con el mensaje escrito. Vos apretás enviar.</span>
        </div>
        <div class="recado" id="recadoPedido"></div>
      </form>
    </div>

    <div class="previa-bloque">
      <div class="previa-tope">
        <span>Así va a llegar el mensaje</span>
        <span class="destino">a +595 21 728 9615</span>
      </div>
      <div class="globo" id="previaPedido"></div>
    </div>

    <div class="card fijos">
      <div class="fijos-tope">
        Quién firma y a quién le llega
        <button class="btn claro chiquito" id="btnEditarFirma">Cambiar</button>
      </div>
      <div class="fijos-grilla" id="firmaVista">
        <div><b>Destinatario</b><span id="vProveedor">—</span></div>
        <div><b>Firma ahora</b><span id="vNombre">—</span></div>
        <div><b>Correo</b><span id="vCorreo">—</span></div>
        <div><b>Teléfono de contacto</b><span id="vTelefono">—</span></div>
        <div><b>Entidad</b><span id="vEntidad">—</span></div>
      </div>

      <div id="formFirma" hidden>
        <div class="sub-tope">Técnicos que pueden pedir</div>
        <div class="tablita-scroll">
          <table id="tablaTecnicos"><thead><tr>
            <th style="width:22%">Nombre</th>
            <th style="width:28%">Correo</th>
            <th style="width:18%">Teléfono</th>
            <th style="width:22%">Entidad</th>
            <th style="width:60px"></th>
          </tr></thead><tbody></tbody></table>
        </div>
        <button class="btn claro chiquito suelto" type="button" id="btnAgregarTec">
          + Agregar técnico
        </button>

        <div class="sub-tope">Proveedores y qué marcas atiende cada uno</div>
        <div class="tablita-scroll">
          <table id="tablaProveedores"><thead><tr>
            <th style="width:26%">Proveedor</th>
            <th style="width:26%">WhatsApp</th>
            <th>Marcas que atiende</th>
            <th style="width:60px"></th>
          </tr></thead><tbody></tbody></table>
        </div>
        <button class="btn claro chiquito suelto" type="button" id="btnAgregarProv">
          + Agregar proveedor
        </button>
        <div class="pista-marcas">
          El que quede <b>sin marcas</b> recibe todo lo demás. Separá con comas:
          <code>kyocera, samsung</code>. El número va con código de país y sin
          el 0: para Paraguay, 595 y después el número.
        </div>

        <form class="alta firma" id="formProveedor" autocomplete="off">
          <div class="acciones">
            <button class="btn" type="submit" id="btnGuardarFirma">Guardar todo</button>
            <button class="btn claro" type="button" id="btnCancelarFirma">Cancelar</button>
          </div>
          <div class="recado" id="recadoFirma"></div>
          <div class="nota-remitente">
            Esto cambia el texto del mensaje y a quién se le manda. El número
            <b>desde el que sale</b> es el de la sesión de WhatsApp Web abierta en
            esta computadora: para mandar desde otra línea, cerrá sesión en
            WhatsApp Web y entrá con la otra cuenta.
          </div>
        </form>
      </div>
    </div>
  </section>

  <!-- ═══════════ SIN ACCESO ═══════════ -->
  <section class="tab" id="tab-apartadas">
    <h2>Sin acceso</h2>
    <div class="muted">
      Impresoras que están en la red pero no contestaron por SNMP, así que las aparté
      para que no ensucien el panel. Nada se perdió.
    </div>
    <div id="cajaApartadas"></div>
  </section>

  <!-- ═══════════ GUARDADAS ═══════════ -->
  <section class="tab" id="tab-guardadas">
    <h2>Equipos guardados</h2>
    <div class="muted">
      Impresoras que seguimos teniendo pero que no están conectadas a la red.
      Si alguna vuelve a instalarse, cargala desde «Agregar impresora».
    </div>
    <div id="cajaGuardadas"></div>
  </section>

</main>
</div>

<script>
const ORDEN = {CRITICO:0, ERROR:1, AVISO:2, DESCONOCIDO:3, OK:4};
const ETIQUETA = {CRITICO:"Crítico", AVISO:"Aviso", OK:"En regla",
                  ERROR:"Sin respuesta", DESCONOCIDO:"Sin dato",
                  MANUAL:"Cargado a mano"};
const TITULO = {panel:"Panel", alta:"Agregar impresora", pedido:"Pedir tóner",
                pedidos:"Pedidos", sucursales:"Sucursales",
                apartadas:"Sin acceso", guardadas:"Guardadas"};
let datos = null, filtro = null, grupo = null, busqueda = "";

function texto(s){ return (s==null?"":String(s)); }
function escapar(s){
  return texto(s).replace(/[&<>"']/g, c =>
    ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

/* ───────── navegación ───────── */
function irA(vista){
  document.querySelectorAll(".tab").forEach(t =>
    t.classList.toggle("activa", t.id === "tab-" + vista));
  document.querySelectorAll("#nav button").forEach(b =>
    b.classList.toggle("activo", b.dataset.vista === vista));
  document.getElementById("migaSeccion").textContent = TITULO[vista] || "Panel";
  cerrarMenu();
  window.scrollTo({top:0});
}
document.getElementById("nav").addEventListener("click", ev => {
  const b = ev.target.closest("[data-vista]");
  if(b) irA(b.dataset.vista);
});
function cerrarMenu(){
  document.getElementById("sidebar").classList.remove("abierta");
  document.getElementById("velo").classList.remove("visible");
}
document.getElementById("btnMenu").addEventListener("click", () => {
  document.getElementById("sidebar").classList.add("abierta");
  document.getElementById("velo").classList.add("visible");
});
document.getElementById("velo").addEventListener("click", cerrarMenu);

/* ───────── barras de nivel ───────── */
function celdas(sum){
  const sinDato = sum.porcentaje === null;
  const llenas = sinDato ? 0 : Math.round(sum.porcentaje/10);
  const clase = sum.residuo ? "residuo" : (sum.color || "otro");
  let h = '<div class="celdas'+(sinDato?" sinDato":"")+'">';
  for(let i=0;i<10;i++){
    h += '<div class="celda'+(i<llenas?" on "+escapar(clase):"")+'"></div>';
  }
  return h + '</div>';
}

function tira(sum){
  const p = sum.porcentaje;
  let clase = "nada", valor;
  if(p === null){
    valor = sum.aviso || sum.lectura || "sin dato";
  } else {
    const n = Math.round(p);
    valor = n + "%" + (sum.residuo ? " lleno" : "");
    clase = sum.residuo
      ? (n >= 90 ? "bajo" : (n >= 75 ? "medio" : "alto"))
      : (n <= 10 ? "bajo" : (n <= 25 ? "medio" : "alto"));
  }
  return '<div class="tira">'
    + '<div class="nombre-sum" title="'+escapar(sum.descripcion)+'">'
    +   escapar(sum.descripcion)+'</div>'
    + celdas(sum)
    + '<div class="porc '+clase+'">'+escapar(valor)+'</div>'
    + '</div>';
}

function equipo(p){
  let cuerpo;
  if(p.error){
    cuerpo = '<div class="aviso-equipo error">'+escapar(p.error)+'</div>';
  } else if(!p.suministros || !p.suministros.length){
    cuerpo = '<div class="aviso-equipo">Respondió, pero no informa consumibles.</div>';
  } else {
    cuerpo = p.suministros.map(tira).join("");
    (p.alertas || []).forEach(a => {
      cuerpo += '<div class="aviso-equipo">Atención: '+escapar(a)+'</div>';
    });
  }

  const meta = [];
  [p.marca, p.modelo].forEach(x => {
    if(x && x !== "Desconocido") meta.push('<span>'+escapar(x)+'</span>');
  });
  if(p.serie) meta.push('<span>S/N '+escapar(p.serie)+'</span>');
  if(p.paginas !== null && p.paginas !== undefined)
    meta.push('<span>'+Number(p.paginas).toLocaleString("es-PY")+' pág.</span>');

  return '<div class="equipo'+(p.pedido ? " ya-pedido-fila" : "")+'">'
    + '<div class="equipo-id">'
    +   '<h4>'+escapar(p.ubicacion || p.nombre)+'</h4>'
    +   '<div class="ip">'+escapar(p.ip)+'</div>'
    +   (meta.length ? '<div class="meta">'+meta.join(" · ")+'</div>' : '')
    + '</div>'
    + '<div class="suministros">'+cuerpo+'</div>'
    + '<div class="equipo-estado"><span class="foco '+escapar(p.estado)+'">'
    +   (ETIQUETA[p.estado] || p.estado) + '</span>'
    +   (p.error ? '' :
          (p.pedido
            ? '<br><span class="ya-pedido'+(p.pedido.estado==="enviado"?" mandado":"")
              + '" title="Pedido del '+escapar(fechaCorta(p.pedido.cuando))+'">'
              + (p.pedido.estado==="enviado" ? "Tóner pedido" : "Listo sin enviar")
              + '</span>'
              + '<br><button class="btn-pedir otra-vez" data-pedir="'
              + escapar(p.ip)+'">Pedir de nuevo</button>'
            : '<br><button class="btn-pedir" data-pedir="'
              + escapar(p.ip)+'">Pedir tóner</button>')) + '</div>'
    + '</div>';
}

/* ───────── filtro ───────── */
function pasaFiltro(p){
  if(filtro && p.estado !== filtro) return false;
  if(grupo && p.grupo !== grupo) return false;
  if(busqueda){
    const saco = [p.nombre, p.sucursal, p.ubicacion, p.ip, p.grupo,
                  p.marca, p.modelo, p.serie].map(texto).join(" ").toLowerCase();
    if(!saco.includes(busqueda)) return false;
  }
  return true;
}

/* ───────── pintar ───────── */
function pintar(){
  if(!datos) return;
  const r = datos.resumen || {};
  document.getElementById("cuentaPanel").textContent = r.total || 0;

  document.getElementById("marcadores").innerHTML = [
    ["CRITICO","Críticos"], ["AVISO","En aviso"],
    ["OK","En regla"], ["ERROR","Sin respuesta"]
  ].map(([k, rot]) =>
    '<button class="marcador '+k+'" data-filtro="'+k+'" aria-pressed="'
    +(filtro===k)+'"><b>'+(r[k]||0)+'</b><span>'+rot+'</span></button>'
  ).join("");

  const grupos = [];
  datos.impresoras.forEach(p => { if(!grupos.includes(p.grupo)) grupos.push(p.grupo); });
  document.getElementById("pestanas").innerHTML = grupos.length > 1
    ? grupos.map(g =>
        '<button class="pestana" data-grupo="'+escapar(g)+'" aria-pressed="'
        +(grupo===g)+'">'+escapar(g)+'</button>').join("")
    : "";

  const visibles = datos.impresoras.filter(pasaFiltro);
  const hoja = document.getElementById("hoja");

  if(!visibles.length){
    hoja.innerHTML = '<div class="vacio">Nada coincide con ese filtro.<br>'
      + 'Probá con «Ver todas».</div>';
  } else {
    const porGrupo = {};
    visibles.forEach(p => {
      porGrupo[p.grupo] = porGrupo[p.grupo] || {};
      (porGrupo[p.grupo][p.sucursal] = porGrupo[p.grupo][p.sucursal] || []).push(p);
    });

    const peorDe = lista => Math.min(...lista.map(p => ORDEN[p.estado] ?? 9));
    const ordenGrupos = Object.keys(porGrupo).sort((a,b) => {
      const ta = [].concat(...Object.values(porGrupo[a]));
      const tb = [].concat(...Object.values(porGrupo[b]));
      return peorDe(ta) - peorDe(tb) || a.localeCompare(b);
    });

    hoja.innerHTML = ordenGrupos.map(g => {
      const sucs = porGrupo[g];
      const todos = [].concat(...Object.values(sucs));
      const malos = todos.filter(p => p.estado==="CRITICO" || p.estado==="AVISO").length;
      const orden = Object.keys(sucs).sort((a,b) =>
        peorDe(sucs[a]) - peorDe(sucs[b]) || a.localeCompare(b));

      const cabecera = '<div class="grupo-tope"><h1>'+escapar(g)+'</h1>'
        + (malos ? '<span class="mal">'+malos+' por reponer</span>' : '')
        + '<span class="raya"></span>'
        + '<span class="tot">'+todos.length+' equipos</span></div>';

      const cuerpo = orden.map(s => {
        const lista = sucs[s].slice().sort((a,b) =>
          (ORDEN[a.estado]??9)-(ORDEN[b.estado]??9) ||
          a.ubicacion.localeCompare(b.ubicacion));
        const peor = lista[0].estado;
        return '<section class="sucursal"><div class="sucursal-tope">'
          + '<h3>'+escapar(s)+'</h3>'
          + '<span class="foco '+escapar(peor)+'">'+(ETIQUETA[peor]||peor)+'</span>'
          + '<span class="cuenta">'+lista.length+' equipo'+(lista.length>1?"s":"")+'</span>'
          + '</div>' + lista.map(equipo).join("") + '</section>';
      }).join("");

      return '<div class="grupo">'+cabecera+cuerpo+'</div>';
    }).join("");
  }

  const dot = document.getElementById("dotConn");
  const txt = document.getElementById("txtConn");
  const btn = document.getElementById("btnActualizar");
  if(datos.leyendo){
    dot.className = "dot leyendo"; txt.textContent = "leyendo…";
    btn.disabled = true; btn.textContent = "Leyendo…";
  } else {
    dot.className = "dot bien"; btn.disabled = false; btn.textContent = "Actualizar";
    if(datos.ultima_lectura){
      const d = new Date(datos.ultima_lectura);
      txt.textContent = "última " + d.toLocaleTimeString("es-PY",
        {hour:"2-digit", minute:"2-digit"});
    } else { txt.textContent = "sin lecturas"; }
  }
  document.getElementById("verPie").textContent = datos.version || "—";
  llenarElegir();
}

async function traer(){
  try{
    const res = await fetch("/api/estado", {cache:"no-store"});
    datos = await res.json();
    pintar();
  }catch(e){
    document.getElementById("dotConn").className = "dot mal";
    document.getElementById("txtConn").textContent = "sin conexión";
  }
}

/* ───────── quiénes pueden pedir y a quién le llega ───────── */
let configPedido = {proveedores:[], tecnicos:[], tecnico_actual:""};
let provElegido = "";   // "" = que lo decida la marca

function numeroLindo(n){
  const d = String(n || "").replace(/\D/g, "");
  if(d.length > 10 && d.startsWith("595"))
    return "+595 " + d.slice(3, 5) + " " + d.slice(5, 8) + " " + d.slice(8);
  return d ? "+" + d : "—";
}

function tecnicoActual(){
  const c = configPedido;
  return (c.tecnicos || []).find(t => t.id === c.tecnico_actual)
      || (c.tecnicos || [])[0] || {nombre:"", correo:"", telefono:"", entidad:""};
}

function datosSolicitante(){
  const t = tecnicoActual();
  return [
    ["Nombre del solicitante", t.nombre],
    ["Correo", t.correo],
    ["Teléfono de contacto", t.telefono],
    ["Entidad", t.entidad]
  ];
}
/* Misma regla que usa el servidor: Proveedor B lleva Kyocera y Samsung, el que
   quedó sin marcas recibe el resto. */
function proveedorPara(marca, modelo){
  const provs = configPedido.proveedores || [];
  const texto = ((marca || "") + " " + (modelo || "")).toLowerCase();
  for(const pr of provs)
    for(const m of (pr.marcas || []))
      if(m && texto.includes(m)) return pr;
  return provs.find(pr => !(pr.marcas || []).length) || provs[0] || {numero:"", nombre:"—"};
}

function proveedorDelFormulario(){
  const provs = configPedido.proveedores || [];
  if(provElegido){
    const fijo = provs.find(pr => pr.id === provElegido);
    if(fijo) return fijo;
  }
  return proveedorPara("", document.getElementById("pModelo").value);
}

function numeroProveedor(){ return proveedorDelFormulario().numero || ""; }

function pintarFirma(){
  const c = configPedido, t = tecnicoActual();
  document.getElementById("vProveedor").innerHTML =
    (c.proveedores || []).map(pr =>
      '<div>' + escapar(pr.nombre) + ' · '
      + (pr.numero ? escapar(numeroLindo(pr.numero))
                   : '<b style="color:#8A6000">sin número</b>')
      + ((pr.marcas || []).length
          ? ' <small style="color:var(--text2)">(' + escapar(pr.marcas.join(", "))
            + ')</small>'
          : ' <small style="color:var(--text2)">(el resto)</small>')
      + '</div>').join("");
  document.getElementById("vNombre").textContent = t.nombre || "—";
  document.getElementById("vCorreo").textContent = t.correo || "—";
  document.getElementById("vTelefono").textContent = t.telefono || "—";
  document.getElementById("vEntidad").textContent = t.entidad || "—";

  // selector de arriba
  const sel = document.getElementById("pTecnico");
  sel.innerHTML = (c.tecnicos || []).map(x =>
    '<option value="'+escapar(x.id)+'"'+(x.id === c.tecnico_actual ? ' selected' : '')
    + '>'+escapar(x.nombre)+(x.telefono ? ' · '+escapar(x.telefono) : '')
    + '</option>').join("");

  const selP = document.getElementById("pProveedor");
  selP.innerHTML = '<option value="">— según la marca —</option>'
    + (c.proveedores || []).map(pr =>
        '<option value="'+escapar(pr.id)+'"'+(pr.id === provElegido ? ' selected' : '')
        + '>'+escapar(pr.nombre)+'</option>').join("");

  const d = document.querySelector("#tab-pedido .muted");
  if(d) d.textContent = "Arma el mensaje y lo abre en WhatsApp Web listo para enviar."
    + (t.telefono ? " Queda firmado por " + t.nombre + ", " + t.telefono + "." : "");
  pintarDestino();
}

function pintarDestino(){
  const pr = proveedorDelFormulario();
  const prev = document.querySelector(".previa-tope .destino");
  if(prev) prev.textContent = pr.numero
    ? ("a " + pr.nombre + " · " + numeroLindo(pr.numero))
    : ("a " + pr.nombre + " — todavía sin número cargado");
  const ay = document.getElementById("ayudaProv");
  if(ay) ay.textContent = provElegido
    ? "Elegido a mano."
    : ("Se eligió solo: " + pr.nombre + ".");
  const b = document.getElementById("btnPedido");
  if(b) b.disabled = !pr.numero;
}

document.getElementById("pProveedor").addEventListener("change", ev => {
  provElegido = ev.target.value;
  pintarDestino();
});
document.getElementById("pModelo").addEventListener("input", pintarDestino);

async function traerConfigPedido(){
  try{
    const res = await fetch("/api/config-pedido", {cache:"no-store"});
    configPedido = await res.json();
    pintarFirma();
    pintarPrevia();
  }catch(e){ /* quedan los valores de arranque */ }
}

/* cambiar de firmante desde el selector: se guarda para que valga también
   en los pedidos automáticos */
document.getElementById("pTecnico").addEventListener("change", async ev => {
  const id = ev.target.value;
  configPedido.tecnico_actual = id;
  pintarFirma(); pintarPrevia();
  try{
    await fetch("/api/config-pedido", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({tecnico_actual: id})
    });
    traerPedidos();
  }catch(e){ /* igual quedó aplicado en pantalla */ }
});

/* ---- edición de la lista ---- */
function filaTecnico(t){
  t = t || {nombre:"", correo:"", telefono:"", entidad:"", id:""};
  return '<tr data-id="'+escapar(t.id || "")+'">'
    + '<td><input class="tNom" value="'+escapar(t.nombre)+'" placeholder="Nombre y apellido"></td>'
    + '<td><input class="tMail" value="'+escapar(t.correo)+'" placeholder="correo@ejemplo.com"></td>'
    + '<td><input class="tTel" value="'+escapar(t.telefono)+'" placeholder="0981000000"></td>'
    + '<td><input class="tEnt" value="'+escapar(t.entidad)+'" placeholder="Empresa Demo S.A."></td>'
    + '<td><button type="button" class="quitar-tec" title="Quitar">×</button></td>'
    + '</tr>';
}

function filaProveedor(pr){
  pr = pr || {nombre:"", numero:"", marcas:[], id:""};
  return '<tr data-id="'+escapar(pr.id || "")+'">'
    + '<td><input class="pNom" value="'+escapar(pr.nombre)+'" placeholder="Proveedor B"></td>'
    + '<td><input class="pNum num" value="'+escapar(pr.numero)+'" placeholder="595210000000"></td>'
    + '<td><input class="pMar" value="'+escapar((pr.marcas || []).join(", "))
    +   '" placeholder="kyocera, samsung — vacío = el resto"></td>'
    + '<td><button type="button" class="quitar-tec" title="Quitar">×</button></td>'
    + '</tr>';
}

function abrirFirma(abrir){
  document.getElementById("formFirma").hidden = !abrir;
  document.getElementById("firmaVista").hidden = abrir;
  document.getElementById("btnEditarFirma").hidden = abrir;
  if(abrir){
    document.querySelector("#tablaTecnicos tbody").innerHTML =
      (configPedido.tecnicos || []).map(filaTecnico).join("");
    document.querySelector("#tablaProveedores tbody").innerHTML =
      (configPedido.proveedores || []).map(filaProveedor).join("");
    document.getElementById("recadoFirma").className = "recado";
  }
}

document.getElementById("btnAgregarProv").addEventListener("click", () => {
  document.querySelector("#tablaProveedores tbody")
          .insertAdjacentHTML("beforeend", filaProveedor(null));
  const filas = document.querySelectorAll("#tablaProveedores tbody tr");
  filas[filas.length - 1].querySelector(".pNom").focus();
});

document.getElementById("tablaProveedores").addEventListener("click", ev => {
  const b = ev.target.closest(".quitar-tec");
  if(!b) return;
  const filas = document.querySelectorAll("#tablaProveedores tbody tr");
  if(filas.length <= 1){
    const r = document.getElementById("recadoFirma");
    r.textContent = "Tiene que quedar al menos un proveedor.";
    r.className = "recado mal";
    return;
  }
  b.closest("tr").remove();
});
document.getElementById("btnEditarFirma").addEventListener("click", () => abrirFirma(true));
document.getElementById("btnCancelarFirma").addEventListener("click", () => abrirFirma(false));

document.getElementById("btnAgregarTec").addEventListener("click", () => {
  document.querySelector("#tablaTecnicos tbody")
          .insertAdjacentHTML("beforeend", filaTecnico(null));
  const filas = document.querySelectorAll("#tablaTecnicos tbody tr");
  filas[filas.length - 1].querySelector(".tNom").focus();
});

document.getElementById("tablaTecnicos").addEventListener("click", ev => {
  const b = ev.target.closest(".quitar-tec");
  if(!b) return;
  const filas = document.querySelectorAll("#tablaTecnicos tbody tr");
  if(filas.length <= 1){
    const r = document.getElementById("recadoFirma");
    r.textContent = "Tiene que quedar al menos un técnico.";
    r.className = "recado mal";
    return;
  }
  b.closest("tr").remove();
});

document.getElementById("formProveedor").addEventListener("submit", async ev => {
  ev.preventDefault();
  const boton = document.getElementById("btnGuardarFirma");
  const r = document.getElementById("recadoFirma");
  const tecnicos = Array.from(document.querySelectorAll("#tablaTecnicos tbody tr"))
    .map(tr => ({
      id: tr.dataset.id || "",
      nombre:   tr.querySelector(".tNom").value,
      correo:   tr.querySelector(".tMail").value,
      telefono: tr.querySelector(".tTel").value,
      entidad:  tr.querySelector(".tEnt").value
    }))
    .filter(t => t.nombre.trim());

  if(!tecnicos.length){
    r.textContent = "Cargá al menos un técnico con nombre.";
    r.className = "recado mal"; return;
  }

  boton.disabled = true; boton.textContent = "Guardando…";
  try{
    const res = await fetch("/api/config-pedido", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({
        tecnicos: tecnicos,
        proveedores: Array.from(
          document.querySelectorAll("#tablaProveedores tbody tr"))
          .map(tr => ({
            id: tr.dataset.id || "",
            nombre: tr.querySelector(".pNom").value,
            numero: tr.querySelector(".pNum").value,
            marcas: tr.querySelector(".pMar").value
          }))
          .filter(pr => pr.nombre.trim())
      })
    });
    const d = await res.json();
    r.textContent = d.mensaje; r.className = "recado " + (d.ok ? "bien" : "mal");
    if(d.ok){
      configPedido = d.config || configPedido;
      pintarFirma(); pintarPrevia(); traerPedidos();
      setTimeout(() => abrirFirma(false), 1100);
    }
  }catch(e){
    r.textContent = "No se pudo hablar con el servidor."; r.className = "recado mal";
  }
  boton.disabled = false; boton.textContent = "Guardar todo";
});

/* ───────── bandeja de pedidos armados ───────── */
let filtroPedidos = "pendiente", todosLosPedidos = [];

function fechaCorta(iso){
  if(!iso) return "";
  const d = new Date(iso);
  if(isNaN(d)) return iso;
  return d.toLocaleDateString("es-PY", {day:"2-digit", month:"2-digit"})
       + " " + d.toLocaleTimeString("es-PY", {hour:"2-digit", minute:"2-digit"});
}

function fichaPedido(p){
  const faltaDir = !p.direccion || !p.ciudad;
  const faltaNum = !p.proveedor_numero;
  const falta = faltaDir || faltaNum;
  const colores = (p.colores || []).map(c =>
    '<span class="etiq-color '+escapar(c.split(" ")[0])+'">'+escapar(c)+'</span>').join("");

  let acciones;
  if(p.estado === "pendiente"){
    acciones = (faltaDir
        ? '<div class="falta-dir">Falta la dirección de <b>'+escapar(p.sucursal)+'</b>. '
          + 'Cargala en <a href="#" data-ira="sucursales">Sucursales</a> y el pedido '
          + 'se completa solo.</div>'
        : '')
      + (faltaNum
        ? '<div class="falta-dir"><b>'+escapar(p.proveedor_nombre)+'</b> todavía no '
          + 'tiene número de WhatsApp. Cargalo en «Quién firma y a quién le llega», '
          + 'abajo de <a href="#" data-ira="pedido">Pedir tóner</a>.</div>'
        : '')
      + '<button class="btn verde" data-enviar="'+escapar(p.id)+'"'
      +   (falta ? ' disabled' : '') + '>Enviar por WhatsApp</button>'
      + '<button class="btn claro" data-copiar="'+escapar(p.id)+'">Copiar el texto</button>'
      + '<button class="btn claro" data-descartar="'+escapar(p.id)+'">Descartar</button>';
  } else if(p.estado === "repuesto"){
    const subio = (p.nivel_al_pedir !== null && p.nivel_al_pedir !== undefined
                   && p.nivel_al_reponer !== null && p.nivel_al_reponer !== undefined)
      ? (". El nivel pasó de " + Math.round(p.nivel_al_pedir) + "% a "
         + Math.round(p.nivel_al_reponer) + "%.")
      : "";
    acciones = '<div class="falta-dir" style="background:#E6F7EF;border-color:#A9D9C1;'
      + 'color:#13804F"><b>Tóner repuesto</b> el '+escapar(fechaCorta(p.repuesto_el))
      + escapar(subio) + ' La solicitud se cerró sola.</div>'
      + '<button class="btn claro" data-reabrir="'+escapar(p.id)+'">Volver a pendiente</button>';
  } else if(p.estado === "enviado"){
    acciones = '<div class="falta-dir" style="background:#E6F7EF;border-color:#A9D9C1;'
      + 'color:#13804F">Enviado el '+escapar(fechaCorta(p.enviado_el))+'.</div>'
      + '<button class="btn claro" data-reabrir="'+escapar(p.id)+'">Volver a pendiente</button>';
  } else {
    acciones = '<button class="btn claro" data-reabrir="'+escapar(p.id)
      + '">Volver a pendiente</button>';
  }

  return '<article class="pedido-ficha'+(falta && p.estado==="pendiente"?" listo-no":"")
    + (p.estado==="repuesto" ? " repuesto" : "")+'">'
    + '<div class="pedido-tope">'
    +   '<h3>'+escapar(p.sucursal)+' · '+escapar(p.ubicacion)+'</h3>'
    +   '<span class="foco '+escapar(p.estado_equipo || "AVISO")+'">'
    +     (ETIQUETA[p.estado_equipo] || p.estado_equipo || "Aviso")+'</span>'
    +   '<div class="etiq-colores">'+colores+'</div>'
    +   '<span class="prov-et'+(faltaNum ? ' sin-numero' : '')+'">'
    +     escapar(p.proveedor_nombre || "—")+'</span>'
    +   '<span class="cuando">armado '+escapar(fechaCorta(p.creado_el))+'</span>'
    + '</div>'
    + '<div class="pedido-cuerpo">'
    +   '<div class="globo">'+escapar(p.mensaje)+'</div>'
    +   '<div class="pedido-acciones">'+acciones+'</div>'
    + '</div></article>';
}

function pintarPedidos(){
  const caja = document.getElementById("cajaPedidos");
  const lista = todosLosPedidos.filter(p => p.estado === filtroPedidos);
  document.querySelectorAll("#pestanasPedidos .pestana").forEach(b =>
    b.setAttribute("aria-pressed", b.dataset.estped === filtroPedidos));

  if(!lista.length){
    const dicho = {pendiente:"No hay pedidos esperando. "
                     + "Cuando una impresora baje del umbral, aparece acá solo.",
                   enviado:"Todavía no mandaste ninguno.",
                   repuesto:"Todavía no se detectó ningún cambio de tóner. "
                     + "Cuando a una impresora con pedido le pongan uno nuevo, "
                     + "la solicitud se cierra sola y aparece acá.",
                   descartado:"No descartaste ninguno."}[filtroPedidos];
    caja.innerHTML = '<div class="vacio">'+dicho+'</div>';
    return;
  }
  caja.innerHTML = lista.map(fichaPedido).join("");
}

async function traerPedidos(){
  try{
    const res = await fetch("/api/pedidos", {cache:"no-store"});
    const d = await res.json();
    todosLosPedidos = d.pedidos || [];
    document.getElementById("cuentaPedidos").textContent =
      todosLosPedidos.filter(p => p.estado === "pendiente").length;
    pintarPedidos();
  }catch(e){ /* si falla, queda lo que habia */ }
}

document.getElementById("pestanasPedidos").addEventListener("click", ev => {
  const b = ev.target.closest("[data-estped]");
  if(!b) return;
  filtroPedidos = b.dataset.estped;
  pintarPedidos();
});

async function cambiarEstadoPedido(id, estado){
  try{
    const res = await fetch("/api/pedido-estado", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({id: id, estado: estado})
    });
    const d = await res.json();
    if(!d.ok) alert(d.mensaje);
    traerPedidos();
  }catch(e){ /* sin servidor no hay nada que hacer */ }
}

document.getElementById("cajaPedidos").addEventListener("click", async ev => {
  const ira = ev.target.closest("[data-ira]");
  if(ira){ ev.preventDefault(); return irA(ira.dataset.ira); }

  const enviar = ev.target.closest("[data-enviar]");
  if(enviar){
    const p = todosLosPedidos.find(x => x.id === enviar.dataset.enviar);
    if(!p) return;
    if(!p.proveedor_numero){
      alert("«" + (p.proveedor_nombre || "Ese proveedor") + "» todavía no tiene "
        + "número de WhatsApp cargado.");
      return;
    }
    const a = document.createElement("a");
    a.href = "https://web.whatsapp.com/send?phone=" + p.proveedor_numero
           + "&text=" + encodeURIComponent(p.mensaje);
    a.target = "_blank"; a.rel = "noopener noreferrer";
    document.body.appendChild(a); a.click(); a.remove();
    cambiarEstadoPedido(p.id, "enviado");
    return;
  }
  const copiar = ev.target.closest("[data-copiar]");
  if(copiar){
    const p = todosLosPedidos.find(x => x.id === copiar.dataset.copiar);
    if(!p) return;
    try{ await navigator.clipboard.writeText(p.mensaje);
         copiar.textContent = "Copiado"; setTimeout(() => {
           copiar.textContent = "Copiar el texto"; }, 1600);
    }catch(e){ alert("No pude copiar. Seleccioná el texto del mensaje."); }
    return;
  }
  const desc = ev.target.closest("[data-descartar]");
  if(desc) return cambiarEstadoPedido(desc.dataset.descartar, "descartado");
  const reab = ev.target.closest("[data-reabrir]");
  if(reab) return cambiarEstadoPedido(reab.dataset.reabrir, "pendiente");
});

/* ───────── direcciones de las sucursales ───────── */
async function traerSucursales(){
  try{
    const res = await fetch("/api/sucursales", {cache:"no-store"});
    const d = await res.json();
    const lista = d.sucursales || [];
    const cuerpo = document.querySelector("#tablaSucursales tbody");
    cuerpo.innerHTML = lista.map((s, i) =>
      '<tr'+((!s.direccion || !s.ciudad) ? ' class="incompleta"' : '')
      + ' data-fila="'+i+'">'
      + '<td class="sec">'+escapar(s.sucursal)+'</td>'
      + '<td class="ser">'+escapar(s.grupo || "")+'</td>'
      + '<td><input class="sucDir" value="'+escapar(s.direccion || "")
      +   '" placeholder="Calle y número, o enlace de Google Maps"></td>'
      + '<td><input class="sucCiu" value="'+escapar(s.ciudad || "")
      +   '" placeholder="Ciudad"></td>'
      + '</tr>').join("");
    const faltan = lista.filter(s => !s.direccion || !s.ciudad).length;
    document.getElementById("cuentaSucursales").textContent = faltan || lista.length;
    document.getElementById("pistaSuc").textContent = faltan
      ? ("Faltan " + faltan + " de " + lista.length
         + ". Las marcadas en amarillo no pueden mandar pedido todavía.")
      : ("Las " + lista.length + " sucursales están cargadas.");
  }catch(e){ /* nada */ }
}

document.getElementById("btnGuardarSuc").addEventListener("click", async () => {
  const boton = document.getElementById("btnGuardarSuc");
  const filas = Array.from(document.querySelectorAll("#tablaSucursales tbody tr"));
  const datosSuc = filas.map(tr => ({
    sucursal: tr.children[0].textContent,
    grupo: tr.children[1].textContent,
    direccion: tr.querySelector(".sucDir").value,
    ciudad: tr.querySelector(".sucCiu").value
  }));
  boton.disabled = true; boton.textContent = "Guardando…";
  const r = document.getElementById("recadoSuc");
  try{
    const res = await fetch("/api/sucursales", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({sucursales: datosSuc})
    });
    const d = await res.json();
    r.textContent = d.mensaje; r.className = "recado " + (d.ok ? "bien" : "mal");
    if(d.ok){ traerSucursales(); traerFichasSucursales(); traerPedidos(); }
  }catch(e){
    r.textContent = "No se pudo hablar con el servidor."; r.className = "recado mal";
  }
  boton.disabled = false; boton.textContent = "Guardar direcciones";
});

/* ───────── pedido de tóner por WhatsApp ───────── */
// El destinatario y los técnicos salen de config_pedido.json
// (ver más arriba: numeroProveedor y datosSolicitante).

function coloresElegidos(){
  return Array.from(
    document.querySelectorAll("#pColores input:checked")).map(c => c.value);
}

function armarMensaje(){
  const v = id => document.getElementById(id).value.trim();
  const lineas = [
    ["Serie de equipo", v("pSerie")],
    ["Modelo de equipo", v("pModelo")],
    ["Contador a la fecha", v("pContador")],
    ["Colores que se precisan", coloresElegidos().join(", ")],
    ["Dirección de asistencia", v("pDireccion")],
    ["Ciudad", v("pCiudad")]
  ].concat(datosSolicitante());
  return "Solicitud de Tóner:\n\n"
    + lineas.map(par => "* " + par[0] + ": " + par[1]).join("\n");
}

function pintarPrevia(){
  const g = document.getElementById("previaPedido");
  const vacios = ["pSerie","pModelo","pContador","pDireccion","pCiudad"]
    .filter(id => !document.getElementById(id).value.trim());
  if(vacios.length === 5){
    g.className = "globo vacio-previa";
    g.textContent = "Completá los campos de arriba y el mensaje se va armando acá.";
    return;
  }
  g.className = "globo";
  g.textContent = armarMensaje();
}

/* La direccion y la ciudad salen de sucursales.json, que es lo que se carga
   en la pantalla Sucursales. Antes esto miraba el almacenamiento del navegador
   y por eso no veia lo que se guardaba ahi. */
let fichasSucursales = {};

async function traerFichasSucursales(){
  try{
    const res = await fetch("/api/sucursales", {cache:"no-store"});
    const d = await res.json();
    fichasSucursales = {};
    (d.sucursales || []).forEach(s => { fichasSucursales[s.sucursal] = s; });
  }catch(e){ /* si falla, los campos quedan para escribir a mano */ }
}

function traerDireccion(sucursal){
  const f = fichasSucursales[sucursal];
  return (f && (f.direccion || f.ciudad)) ? f : null;
}

let sucursalDelPedido = "";

function cargarEnPedido(ip){
  if(!datos) return;
  const p = datos.impresoras.find(x => x.ip === ip);
  if(!p) return;
  sucursalDelPedido = p.sucursal || "";
  provElegido = "";                 // que lo decida la marca del equipo
  document.getElementById("pElegir").value = ip;
  document.getElementById("pSerie").value = p.serie || "";
  document.getElementById("pModelo").value =
    [p.marca, p.modelo].filter(x => x && x !== "Desconocido").join(" ");
  document.getElementById("pContador").value =
    (p.paginas === null || p.paginas === undefined) ? "" : p.paginas;

  const ficha = traerDireccion(sucursalDelPedido);
  document.getElementById("pDireccion").value = ficha ? (ficha.direccion || "") : "";
  document.getElementById("pCiudad").value = ficha ? (ficha.ciudad || "") : "";
  if(!ficha || !ficha.direccion || !ficha.ciudad){
    recadoPedido("«" + sucursalDelPedido + "» todavía no tiene dirección cargada. "
      + "Escribila acá, o cargala en Sucursales para que venga sola la próxima vez.",
      false);
  } else {
    document.getElementById("recadoPedido").className = "recado";
  }

  // El parque es monocromatico: siempre se pide negro.
  document.querySelectorAll("#pColores input").forEach(c => { c.checked = true; });
  document.getElementById("pProveedor").value = "";
  pintarDestino();
  pintarPrevia();
}

function llenarElegir(){
  if(!datos) return;
  const sel = document.getElementById("pElegir");
  const antes = sel.value;
  const lista = datos.impresoras.slice().sort((a,b) =>
    texto(a.sucursal).localeCompare(texto(b.sucursal)) ||
    texto(a.ubicacion).localeCompare(texto(b.ubicacion)));
  sel.innerHTML = '<option value="">— cargar a mano —</option>'
    + lista.map(p => '<option value="'+escapar(p.ip)+'">'
        + escapar(texto(p.sucursal) + " · " + texto(p.ubicacion || p.nombre))
        + ' (' + escapar(p.ip) + ')</option>').join("");
  if(antes) sel.value = antes;
}

document.getElementById("pElegir").addEventListener("change", ev => {
  if(ev.target.value) cargarEnPedido(ev.target.value);
  else sucursalDelPedido = "";
});

["pSerie","pModelo","pContador","pDireccion","pCiudad"].forEach(id =>
  document.getElementById(id).addEventListener("input", pintarPrevia));
document.getElementById("pColores").addEventListener("change", pintarPrevia);

function recadoPedido(txt, bien){
  const r = document.getElementById("recadoPedido");
  r.textContent = txt;
  r.className = "recado " + (bien ? "bien" : "mal");
}

document.getElementById("formPedido").addEventListener("submit", ev => {
  ev.preventDefault();
  if(!coloresElegidos().length){
    return recadoPedido("Elegí al menos un color.", false);
  }
  const prDest = proveedorDelFormulario();
  if(!prDest.numero){
    return recadoPedido("«" + prDest.nombre + "» todavía no tiene número de "
      + "WhatsApp cargado. Cargalo abajo, en «Quién firma y a quién le llega».",
      false);
  }
  const url = "https://web.whatsapp.com/send?phone=" + numeroProveedor() + "&text="
            + encodeURIComponent(armarMensaje());
  // Un enlace de verdad en vez de window.open: con "noopener" window.open
  // devuelve null aunque haya funcionado, y no se puede saber si abrió.
  const a = document.createElement("a");
  a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer";
  document.body.appendChild(a); a.click(); a.remove();

  // Queda anotado en la bandeja, igual que los automáticos: si no, los pedidos
  // hechos a mano no se veían en ningún lado.
  const ipElegida = document.getElementById("pElegir").value;
  fetch("/api/pedido-manual", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({
      ip: ipElegida,
      sucursal: sucursalDelPedido,
      serie:     document.getElementById("pSerie").value,
      modelo:    document.getElementById("pModelo").value,
      contador:  document.getElementById("pContador").value,
      colores:   coloresElegidos(),
      direccion: document.getElementById("pDireccion").value,
      ciudad:    document.getElementById("pCiudad").value,
      proveedor: prDest.id,
      tecnico:   configPedido.tecnico_actual
    })
  }).then(() => traerPedidos()).catch(() => {});

  recadoPedido("Se abrió WhatsApp con el pedido escrito. Revisalo y apretá enviar allá. "
    + "Quedó anotado en Pedidos → Enviados.", true);
});

document.getElementById("btnCopiar").addEventListener("click", async () => {
  const txt = armarMensaje();
  try{
    await navigator.clipboard.writeText(txt);
    recadoPedido("Texto copiado. Pegalo en el chat del proveedor.", true);
  }catch(e){
    const a = document.createElement("textarea");
    a.value = txt; document.body.appendChild(a); a.select();
    try{ document.execCommand("copy"); recadoPedido("Texto copiado.", true); }
    catch(e2){ recadoPedido("No pude copiar. Seleccioná el texto de la vista previa.", false); }
    a.remove();
  }
});

document.getElementById("btnLimpiar").addEventListener("click", () => {
  ["pSerie","pModelo","pContador","pDireccion","pCiudad"].forEach(id =>
    document.getElementById(id).value = "");
  document.getElementById("pElegir").value = "";
  document.querySelectorAll("#pColores input").forEach(c =>
    c.checked = c.value === "Negro");
  sucursalDelPedido = "";
  document.getElementById("recadoPedido").className = "recado";
  pintarPrevia();
});

/* ───────── sin acceso ───────── */
async function traerApartadas(){
  const caja = document.getElementById("cajaApartadas");
  try{
    const res = await fetch("/api/apartadas", {cache:"no-store"});
    const d = await res.json();
    const eq = (d && d.impresoras) || [];
    document.getElementById("cuentaApartadas").textContent = eq.length;
    if(!eq.length){
      caja.innerHTML = '<div class="vacio">No hay ninguna apartada. '
        + 'Todas las impresoras del monitor están respondiendo.</div>';
      return;
    }

    const esCanon = e => /canon/i.test(e.motivo || "") || /canon/i.test(e.nombre || "");
    const canon = eq.filter(esCanon);

    const filas = eq.map(e =>
      '<tr>'
      + '<td class="sec">'+escapar(e.sucursal || "")+'</td>'
      + '<td>'+escapar(e.ubicacion || "")+'</td>'
      + '<td class="ser">'+escapar(e.ip || "")+'</td>'
      + '<td>'+(esCanon(e) ? '<span class="marca-et">Canon</span>' : '')
            + escapar(e.motivo || "")+'</td>'
      + '<td class="ser">'+escapar(e.apartada_el || "")+'</td>'
      + '<td><button class="volver" data-ip="'+escapar(e.ip)+'">Volver al monitor</button></td>'
      + '</tr>').join("");

    const nota = canon.length
      ? '<div class="aviso-canon"><b>'+canon.length+' Canon:</b> no es la red. '
        + 'Las Canon iR vienen con SNMP v1/v2c apagado de fábrica. '
        + 'Entrá por el navegador a la IP de la impresora → Configuración → Red → '
        + 'SNMP → activá <b>SNMP v1</b> con comunidad <b>public</b>, y después '
        + 'tocá «Volver al monitor» en esa fila.</div>'
      : '';

    caja.innerHTML = nota
      + '<div class="card pegada"><div class="tablita-scroll"><table><thead><tr>'
      + '<th>Sucursal</th><th>Sector</th><th>IP</th>'
      + '<th>Por qué</th><th>Desde</th><th></th>'
      + '</tr></thead><tbody>'+filas+'</tbody></table></div></div>';
  }catch(e){ /* si falla, queda vacío */ }
}

document.getElementById("cajaApartadas").addEventListener("click", async ev => {
  const b = ev.target.closest(".volver");
  if(!b) return;
  b.disabled = true; b.textContent = "Volviendo…";
  try{
    const res = await fetch("/api/restaurar", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({ip: b.dataset.ip})
    });
    const d = await res.json();
    if(d.ok){ traerApartadas(); traerListas(); setTimeout(traer, 1200); }
    else { b.disabled = false; b.textContent = "Volver al monitor"; alert(d.mensaje); }
  }catch(e){ b.disabled = false; b.textContent = "Volver al monitor"; }
});

/* ───────── guardadas ───────── */
async function traerGuardadas(){
  const caja = document.getElementById("cajaGuardadas");
  try{
    const res = await fetch("/api/guardadas", {cache:"no-store"});
    const g = await res.json();
    const eq = (g && g.equipos) || [];
    document.getElementById("cuentaGuardadas").textContent = eq.length;
    if(!eq.length){
      caja.innerHTML = '<div class="vacio">No hay equipos guardados.</div>';
      return;
    }
    const filas = eq.map(e =>
      '<tr>'
      + '<td class="sec">'+escapar(e.sucursal)+'</td>'
      + '<td>'+escapar(e.ubicacion_anterior)+'</td>'
      + '<td>'+escapar(e.marca)+' '+escapar(e.modelo)+'</td>'
      + '<td class="ser">'+escapar(e.numero_serie)+'</td>'
      + '<td>'+escapar(e.toner)+'</td>'
      + '<td class="ser">'+escapar(e.ip_anterior)+'</td>'
      + '<td>'+escapar(e.motivo)+'</td>'
      + '</tr>').join("");
    caja.innerHTML =
      '<div class="card pegada"><div class="tablita-scroll"><table><thead><tr>'
      + '<th>Sucursal</th><th>Sector anterior</th><th>Equipo</th>'
      + '<th>Serie</th><th>Tóner</th><th>IP anterior</th><th>Motivo</th>'
      + '</tr></thead><tbody>'+filas+'</tbody></table></div></div>';
  }catch(e){ /* si falla, queda vacío */ }
}

/* ───────── alta ───────── */
function opciones(id, valores){
  document.getElementById(id).innerHTML =
    valores.map(v => '<option value="'+escapar(v)+'"></option>').join("");
}
let sucursalesPorGrupo = {};

async function traerListas(){
  try{
    const res = await fetch("/api/grupos", {cache:"no-store"});
    const d = await res.json();
    sucursalesPorGrupo = d.sucursales || {};
    opciones("listaGrupos", d.grupos || []);
    const todas = [];
    Object.values(sucursalesPorGrupo).forEach(a =>
      a.forEach(s => { if(!todas.includes(s)) todas.push(s); }));
    opciones("listaSucursales", todas.sort());
  }catch(e){ /* igual se puede escribir a mano */ }
}

document.getElementById("fSucursal").addEventListener("change", () => {
  const s = document.getElementById("fSucursal").value.trim().toUpperCase();
  const campoGrupo = document.getElementById("fGrupo");
  if(campoGrupo.value.trim()) return;
  for(const g in sucursalesPorGrupo){
    if(sucursalesPorGrupo[g].some(x => x.toUpperCase() === s)){
      campoGrupo.value = g; return;
    }
  }
});

function recado(texto, bien){
  const r = document.getElementById("recadoAlta");
  r.textContent = texto;
  r.className = "recado " + (bien ? "bien" : "mal");
}

document.getElementById("formAlta").addEventListener("submit", async ev => {
  ev.preventDefault();
  const boton = document.getElementById("btnAlta");
  const cuerpo = {
    sucursal:  document.getElementById("fSucursal").value,
    ubicacion: document.getElementById("fUbicacion").value,
    ip:        document.getElementById("fIp").value,
    grupo:     document.getElementById("fGrupo").value,
    marca:     document.getElementById("fMarca").value,
    umbral_aviso: document.getElementById("fUmbral").value
  };
  boton.disabled = true; boton.textContent = "Guardando…";
  try{
    const res = await fetch("/api/agregar", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify(cuerpo)
    });
    const d = await res.json();
    recado(d.mensaje, d.ok);
    if(d.ok){
      document.getElementById("fUbicacion").value = "";
      document.getElementById("fIp").value = "";
      document.getElementById("fIp").focus();
      traerListas();
      setTimeout(traer, 1200);
    }
  }catch(e){
    recado("No se pudo hablar con el servidor. ¿Sigue abierta la ventana negra?", false);
  }
  boton.disabled = false; boton.textContent = "Agregar y leer ahora";
});

/* ───────── interacciones del panel ───────── */
document.getElementById("hoja").addEventListener("click", ev => {
  const b = ev.target.closest("[data-pedir]");
  if(!b) return;
  irA("pedido");
  cargarEnPedido(b.dataset.pedir);
});
document.getElementById("marcadores").addEventListener("click", ev => {
  const b = ev.target.closest("[data-filtro]");
  if(!b) return;
  filtro = (filtro === b.dataset.filtro) ? null : b.dataset.filtro;
  pintar();
});
document.getElementById("pestanas").addEventListener("click", ev => {
  const b = ev.target.closest("[data-grupo]");
  if(!b) return;
  grupo = (grupo === b.dataset.grupo) ? null : b.dataset.grupo;
  pintar();
});
document.getElementById("btnTodas").addEventListener("click", () => {
  filtro = null; grupo = null; busqueda = "";
  document.getElementById("buscador").value = "";
  pintar();
});
document.getElementById("buscador").addEventListener("input", ev => {
  busqueda = ev.target.value.trim().toLowerCase();
  pintar();
});
document.getElementById("btnActualizar").addEventListener("click", async () => {
  document.getElementById("btnActualizar").disabled = true;
  await fetch("/api/refrescar");
  setTimeout(traer, 700);
});

document.getElementById("fechaHoy").textContent =
  new Date().toLocaleDateString("es-PY",
    {weekday:"long", day:"numeric", month:"long"});

traerFichasSucursales();
traerConfigPedido();
pintarPrevia();
traer();
traerPedidos();
traerSucursales();
traerGuardadas();
traerApartadas();
traerListas();
setInterval(traer, 15000);
setInterval(traerPedidos, 60000);
</script>
</body>
</html>
"""


# ==============================================================================
#  Arranque
# ==============================================================================

def ip_local():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def main():
    global CFG, RUTA_CONFIG
    ap = argparse.ArgumentParser(description="Servidor del monitor de toner")
    ap.add_argument("-c", "--config", default="impresoras.json")
    ap.add_argument("--puerto", type=int, help="puerto web (por defecto 8080)")
    ap.add_argument("--intervalo", type=int, help="minutos entre lecturas")
    args = ap.parse_args()

    if not os.path.exists(args.config):
        sys.exit("No encuentro '%s'. Ejecutalo desde la carpeta donde esta el archivo."
                 % args.config)
    RUTA_CONFIG = args.config
    with open(args.config, encoding="utf-8") as f:
        CFG = json.load(f)

    servidor = CFG.setdefault("servidor", {})
    puerto = args.puerto or int(servidor.get("puerto", 8080))
    if args.intervalo:
        servidor["intervalo_minutos"] = args.intervalo
    intervalo = int(servidor.get("intervalo_minutos", 10))
    direccion = "127.0.0.1" if servidor.get("solo_local") else "0.0.0.0"

    global PAGINA
    PAGINA = PAGINA.replace('id="intervalo">—<', 'id="intervalo">%d min<' % intervalo)

    threading.Thread(target=hilo_lector, daemon=True).start()

    try:
        httpd = ThreadingHTTPServer((direccion, puerto), Manejador)
    except OSError as e:
        sys.exit("No se pudo abrir el puerto %d: %s\n"
                 "Probá con otro puerto:  python servidor_toner.py --puerto 8090"
                 % (puerto, e))

    print("=" * 66)
    print(" MONITOR DE TONER - servidor %s" % __version__)
    print("=" * 66)
    print("  Impresoras configuradas : %d" % len(CFG.get("impresoras", [])))
    print("  Lectura automatica cada : %d minutos" % intervalo)
    print("  Correo de aviso         : %s"
          % ("activado" if CFG.get("correo", {}).get("activo") else "desactivado"))
    print()
    print("  Panel en este equipo    : http://localhost:%d" % puerto)
    if direccion == "0.0.0.0":
        print("  Desde la red            : http://%s:%d" % (ip_local(), puerto))
    print()
    print("  Dejar esta ventana abierta. Ctrl+C para detener.")
    print("=" * 66)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
