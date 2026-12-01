#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Abre el panel de toner.

Se encarga de todo en un solo paso:
  1. Mira si el servicio ya esta respondiendo.
  2. Si no lo esta, lo enciende.
  3. Espera a que este listo.
  4. Abre el navegador.

Asi no importa el orden ni hay que acordarse de encender nada primero.
"""

import json
import os
import socket
import subprocess
import sys
import time
import webbrowser

CARPETA = os.path.dirname(os.path.abspath(__file__))
ESPERA_MAXIMA = 40          # segundos


def leer_puerto():
    ruta = os.path.join(CARPETA, "impresoras.json")
    try:
        with open(ruta, encoding="utf-8") as f:
            return int(json.load(f).get("servidor", {}).get("puerto", 8080))
    except Exception:  # noqa: BLE001 - si el archivo falla, seguimos con 8080
        return 8080


def responde(puerto, timeout=1.0):
    try:
        with socket.create_connection(("127.0.0.1", puerto), timeout=timeout):
            return True
    except OSError:
        return False


def encender():
    """Lanza el servidor en segundo plano, sin bloquear este proceso.

    La salida se manda a un archivo de registro: si se dejara heredar la
    consola del padre, esta ventana no podria cerrarse hasta que el servicio
    terminara, y ademas quedaria sin rastro de los errores de arranque.
    """
    script = os.path.join(CARPETA, "servidor_toner.py")
    if not os.path.exists(script):
        return False, "No encuentro servidor_toner.py en %s" % CARPETA

    registro = open(os.path.join(CARPETA, "registro_servidor.log"),
                    "a", encoding="utf-8")
    registro.write("\n===== arranque %s =====\n"
                   % time.strftime("%d/%m/%Y %H:%M:%S"))
    registro.flush()

    try:
        if os.name == "nt":
            # pythonw evita la ventana negra; si no esta, usamos python normal.
            ejecutable = sys.executable
            sin_consola = ejecutable.replace("python.exe", "pythonw.exe")
            if os.path.exists(sin_consola):
                ejecutable = sin_consola
                bandera = getattr(subprocess, "DETACHED_PROCESS", 0)
            else:
                bandera = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            subprocess.Popen([ejecutable, script], cwd=CARPETA,
                             creationflags=bandera,
                             stdout=registro, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL)
        else:
            subprocess.Popen([sys.executable, script], cwd=CARPETA,
                             start_new_session=True,
                             stdout=registro, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001
        return False, "No se pudo iniciar el servicio: %s" % e
    return True, ""


def main():
    puerto = leer_puerto()
    url = "http://localhost:%d" % puerto

    if responde(puerto):
        webbrowser.open(url)
        return 0

    print()
    print("  El servicio no estaba encendido. Iniciandolo...")
    ok, error = encender()
    if not ok:
        print()
        print("  ERROR: %s" % error)
        print()
        print("  Revisa que todos los archivos esten en la misma carpeta.")
        input("  Presiona Enter para cerrar...")
        return 1

    inicio = time.time()
    while time.time() - inicio < ESPERA_MAXIMA:
        if responde(puerto):
            print("  Listo. Abriendo el panel...")
            time.sleep(0.6)
            webbrowser.open(url)
            return 0
        time.sleep(0.7)
        print("  .", end="", flush=True)

    print()
    print()
    print("  El servicio no respondio despues de %d segundos." % ESPERA_MAXIMA)
    print()
    print("  Para ver que esta fallando, abri una ventana de comandos en esta")
    print("  carpeta y ejecuta:")
    print()
    print("      python servidor_toner.py")
    print()
    print("  El mensaje de error que aparezca ahi dice cual es el problema.")
    print()
    input("  Presiona Enter para cerrar...")
    return 1


if __name__ == "__main__":
    sys.exit(main())
