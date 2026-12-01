#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
 LIMPIAR IMPRESORAS
================================================================================
 Consulta todas las impresoras y aparta las que no se pueden leer.

 No las borra: las mueve a 'impresoras_sin_acceso.json'. Asi el panel queda
 limpio pero el inventario no se pierde, y cuando arregles la red podes volver
 a sumarlas con:   python limpiar_impresoras.py --restaurar

 Uso:
     python limpiar_impresoras.py              revisa y pregunta antes de tocar nada
     python limpiar_impresoras.py --si         sin preguntar
     python limpiar_impresoras.py --ver        solo informa, no modifica
     python limpiar_impresoras.py --restaurar  devuelve las apartadas al archivo
================================================================================
"""

import argparse
import json
import os
import shutil
import sys
from datetime import datetime

try:
    import monitor_toner as mt
except ImportError:
    sys.exit("Falta monitor_toner.py: tiene que estar en la misma carpeta.")

CARPETA = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(CARPETA, "impresoras.json")
APARTADAS = os.path.join(CARPETA, "impresoras_sin_acceso.json")


def cargar(ruta):
    with open(ruta, encoding="utf-8") as f:
        return json.load(f)


def guardar(ruta, datos):
    with open(ruta, "w", encoding="utf-8") as f:
        json.dump(datos, f, indent=2, ensure_ascii=False)


def respaldar():
    copia = os.path.join(
        CARPETA, "impresoras_respaldo_%s.json" % datetime.now().strftime("%Y%m%d_%H%M"))
    shutil.copy2(CONFIG, copia)
    return copia


def restaurar():
    if not os.path.exists(APARTADAS):
        print("\n  No hay ninguna impresora apartada.\n")
        return 0
    cfg = cargar(CONFIG)
    guardadas = cargar(APARTADAS).get("impresoras", [])
    if not guardadas:
        print("\n  El archivo de apartadas esta vacio.\n")
        return 0

    respaldo = respaldar()
    ips = {i["ip"] for i in cfg["impresoras"]}
    sumadas = [i for i in guardadas if i["ip"] not in ips]
    cfg["impresoras"].extend(sumadas)
    cfg["impresoras"].sort(key=lambda x: (x.get("grupo", ""), x.get("sucursal", ""),
                                          x.get("ubicacion", "")))
    guardar(CONFIG, cfg)
    guardar(APARTADAS, {"impresoras": []})
    print("\n  Se devolvieron %d impresoras al archivo principal." % len(sumadas))
    print("  Respaldo del archivo anterior: %s\n" % os.path.basename(respaldo))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Aparta las impresoras que no responden")
    ap.add_argument("--si", action="store_true", help="no preguntar, aplicar directo")
    ap.add_argument("--ver", action="store_true", help="solo informar, no modificar")
    ap.add_argument("--restaurar", action="store_true",
                    help="devolver las apartadas al archivo principal")
    args = ap.parse_args()

    if not os.path.exists(CONFIG):
        sys.exit("No encuentro impresoras.json en %s" % CARPETA)
    if args.restaurar:
        return restaurar()

    cfg = cargar(CONFIG)
    total = len(cfg.get("impresoras", []))
    print()
    print("  Revisando %d impresoras. Esto puede tardar un rato..." % total)
    print()

    resultados = mt.consultar_todas(cfg, hilos=int(cfg.get("hilos", 12)))
    por_ip = {r["ip"]: r for r in resultados}

    buenas, malas = [], []
    for imp in cfg["impresoras"]:
        r = por_ip.get(imp["ip"])
        if r is None:
            malas.append((imp, "no se pudo consultar"))
        elif r["estado"] == mt.ERROR:
            malas.append((imp, (r["error"] or "sin respuesta").split(".")[0]))
        elif not r["suministros"]:
            malas.append((imp, "responde pero no informa consumibles"))
        else:
            buenas.append(imp)

    print("  ------------------------------------------------------------")
    print("   RESPONDEN BIEN : %d" % len(buenas))
    print("   SIN ACCESO     : %d" % len(malas))
    print("  ------------------------------------------------------------")

    if malas:
        print()
        print("  Sin acceso, agrupadas por sucursal:")
        por_suc = {}
        for imp, motivo in malas:
            por_suc.setdefault(imp.get("sucursal", "?"), []).append((imp, motivo))
        for suc in sorted(por_suc):
            lista = por_suc[suc]
            print()
            print("    %s  (%d)" % (suc, len(lista)))
            for imp, motivo in lista:
                print("      %-16s %-26s %s"
                      % (imp["ip"], imp.get("ubicacion", "")[:26], motivo[:40]))

        # Si una sucursal entera falla, casi siempre es la red y no las impresoras.
        completas = [s for s, l in por_suc.items()
                     if len(l) == sum(1 for i in cfg["impresoras"]
                                      if i.get("sucursal") == s)]
        if completas:
            print()
            print("  OJO: estas sucursales fallan ENTERAS, lo que apunta a un tema")
            print("  de red o firewall y no a las impresoras:")
            for s in sorted(completas):
                print("      - %s" % s)
            print("  Si es asi, conviene arreglar el acceso antes de apartarlas.")

    if not malas:
        print()
        print("  Todas responden. No hay nada que apartar.")
        print()
        return 0

    if args.ver:
        print()
        print("  (modo --ver: no se modifico nada)")
        print()
        return 0

    if not args.si:
        print()
        respuesta = input("  Apartar esas %d impresoras? (s/N): " % len(malas))
        if not respuesta.strip().lower().startswith("s"):
            print("\n  No se modifico nada.\n")
            return 0

    respaldo = respaldar()
    previas = cargar(APARTADAS).get("impresoras", []) if os.path.exists(APARTADAS) else []
    ya = {i["ip"] for i in previas}
    for imp, motivo in malas:
        if imp["ip"] not in ya:
            copia = dict(imp)
            copia["motivo_apartada"] = motivo
            copia["fecha_apartada"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            previas.append(copia)

    cfg["impresoras"] = buenas
    guardar(CONFIG, cfg)
    guardar(APARTADAS, {"impresoras": previas})

    print()
    print("  Listo.")
    print("    Quedan activas    : %d" % len(buenas))
    print("    Apartadas         : %s" % os.path.basename(APARTADAS))
    print("    Respaldo anterior : %s" % os.path.basename(respaldo))
    print()
    print("  Reinicia el servicio para que tome los cambios")
    print("  (ejecuta reiniciar_servicio.bat).")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
