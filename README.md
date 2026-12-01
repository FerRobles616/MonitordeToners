# Monitor de tóner — Impresoras de red

> **Nota:** este repositorio no incluye datos reales. Para probarlo, copiá `impresoras.ejemplo.json`, `config_pedido.ejemplo.json` y `sucursales.ejemplo.json` sin el `.ejemplo` y editá las IPs de tus impresoras.

Lee el nivel de tóner de las impresoras de la red y avisa cuándo hay que reponer.
Funciona con **Ricoh, Brother, Kyocera, HP, Canon, Epson, Lexmark, Xerox** y
cualquier otra que implemente el estándar Printer-MIB (prácticamente todas las
impresoras de red con puerto Ethernet).
No requiere instalar nada con `pip`: usa solo la librería estándar de Python 3.6+.

---

## 1. Instalación

1. Copiar `monitor_toner.py`, `impresoras.json` y `revisar_toner.bat` a una carpeta,
   por ejemplo `C:\Herramientas\toner\`.
2. Verificar que hay Python instalado. En CMD:
   ```
   python --version
   ```
   Si no lo tenés, bajarlo de python.org y marcar **"Add Python to PATH"** durante la instalación.

---

## 2. Configuración

Editar `impresoras.json` con las IP reales. Lo mínimo que hay que cambiar es la
lista `impresoras`:

```json
{ "nombre": "Ricoh Recepcion", "ip": "192.168.1.50", "ubicacion": "Planta baja" }
```

Si no sabés las IP, dejá que el programa las busque:

```
python monitor_toner.py --descubrir 192.168.1.0/24
```

Recorre la red, detecta qué equipos son impresoras, **identifica la marca de cada
una** y te imprime el bloque JSON ya armado para pegar en el archivo de
configuración:

```
  IP               MARCA           NOMBRE / MODELO
  --------------------------------------------------------------------------
  192.168.1.50     Ricoh           RICOH MP C3004ex
  192.168.1.60     Brother         HL-L2360DN
  192.168.1.61     Kyocera         ECOSYS M2040dn
```

### Parámetros principales

| Clave | Significado |
|---|---|
| `umbrales.aviso` | Porcentaje que dispara AVISO (por defecto 20) |
| `umbrales.critico` | Porcentaje que dispara CRÍTICO (por defecto 10) |
| `snmp.comunidad` | Comunidad SNMP de lectura. En Ricoh suele ser `public` |
| `solo_toner` | `true` = ignora fusor, tambor y otras piezas |
| `horas_entre_avisos` | Cada cuánto repetir el correo de un problema que sigue igual |
| `respaldo_web` | `true` = si SNMP falla, intenta leer la interfaz web |

Se puede poner un umbral distinto por impresora agregándole
`"umbral_aviso": 30` a esa impresora en particular.

---

## 3. Uso

```
python monitor_toner.py --config impresoras.json      Revisión completa
python monitor_toner.py --ip 192.168.1.50             Probar una sola impresora
python monitor_toner.py --descubrir 192.168.1.0/24    Buscar impresoras en la red
python monitor_toner.py --diagnostico 192.168.1.60    Ver los datos crudos de una
python monitor_toner.py --demonio --intervalo 60      Queda corriendo, revisa cada hora
python monitor_toner.py -c impresoras.json --silencioso   Sin salida en pantalla
```

### Qué genera cada corrida

| Archivo | Contenido |
|---|---|
| `reporte_toner.html` | Reporte visual, se abre en cualquier navegador |
| `historial_toner.csv` | Histórico acumulado, se abre directo en Excel |
| `estado_toner.json` | Control interno para no repetir avisos |

El CSV usa punto y coma y coma decimal, así que Excel en español lo abre en
columnas sin tener que importarlo.

---

## 4. Mostrar solo el tóner negro

Si en la empresa solo se usa tóner negro (parque monocromático), conviene dejar
activada esta opción en `impresoras.json`:

```json
"solo_negro": true,
"incluir_residual": false
```

Con eso el panel muestra **una sola barra por impresora** y deja fuera cian,
magenta, amarillo, tambor, revelador y fusor. Menos ruido y menos falsos
críticos: una multifunción a color puede figurar en rojo por el magenta agotado
aunque el negro esté al 62%.

Funciona también en las impresoras que informan un único tóner sin declarar
color, que es lo habitual en las monocromáticas. Si un equipo informara varios
tóneres y ninguno dijera de qué color es, el programa los muestra todos: es
preferible mostrar de más antes que ocultar el negro por equivocación.

### Qué es el tóner residual

Es el sobrante del proceso de impresión. El tambor se carga con más tóner del
que termina en el papel, y lo que no se transfiere lo raspa una cuchilla y va a
un depósito. Ese depósito **se llena** en vez de vaciarse, por eso el porcentaje
va al revés: `93% lleno` significa casi al límite.

Importa porque **cuando se llena, la impresora deja de imprimir**, aunque tenga
tóner de sobra. En las monocromáticas suele venir integrado al cartucho o al
tambor, así que se resuelve solo al cambiarlos; en las de color generalmente es
un frasco aparte que hay que reemplazar.

Si tenés alguna a color y querés vigilarlo, poné `"incluir_residual": true` sin
tocar el resto.

---

## 5. Diferencias entre marcas (importante)

No todas las impresoras informan lo mismo, y el programa lo contempla leyendo
**dos fuentes a la vez**: el porcentaje de tóner y la tabla de alertas que
publica el equipo. Se queda con la peor de las dos.

### Ricoh
Suele informar porcentaje real de cada color y del frasco de tóner residual.
Muchos modelos lo dan **en saltos de 10%**, no continuo.

### Brother
Acá está la diferencia grande: **muchas Brother láser no miden el tóner en
porcentaje**. Usan un sensor óptico que solo distingue "hay / está bajo /
vacío", así que devuelven el valor `-3` del estándar.

No es una limitación del programa ni de SNMP: la impresora físicamente no
conoce el porcentaje. Por eso el monitor lee además la tabla de alertas, que es
donde Brother sí publica el aviso. En pantalla vas a ver:

```
   TN-660 Black Toner (Negro)       [????????????????????] Toner Low  AVISO
   DR-630 Drum Unit                 [########............]  41.0%     OK
```

El tóner no tiene barra porque no hay porcentaje que mostrar, pero el estado es
AVISO igual, que es lo que importa. El tambor sí se mide, porque se calcula por
páginas impresas.

Las Brother con tóner de alto rendimiento (TN-xx0XL) y las inkjet de tinta
continua suelen sí informar porcentaje.

### Otras marcas
Kyocera, HP y Lexmark generalmente informan porcentaje. Canon y Epson varían
bastante según la línea.

**Si dudás de lo que hace un modelo**, usá el diagnóstico:

```
python monitor_toner.py --diagnostico 192.168.1.60
```

Te muestra todo lo que publica el equipo: marca detectada, tabla de suministros
con sus valores crudos y alertas activas. Con eso se ve enseguida si el problema
es de configuración o si el modelo simplemente no informa ese dato.

---

## 6. Habilitar SNMP

Si el programa dice *"Sin respuesta"*, casi siempre es que SNMP está apagado en la
impresora.

### En Ricoh

1. Entrar por navegador a la IP de la impresora (Web Image Monitor).
2. Iniciar sesión como administrador.
3. Ir a **Configuración → Red → SNMP** (según modelo puede estar en
   *Device Management → Configuration → SNMP*).
4. Poner **SNMP: Activo**, protocolo **v1/v2c**.
5. Verificar que la comunidad de lectura (`Read Community`) sea la misma que
   pusiste en `impresoras.json`. Por defecto Ricoh usa `public`.
6. Aplicar y reiniciar la impresora si lo pide.

### En Brother

Brother trae SNMP **activado de fábrica**, así que casi nunca hay que tocar nada.
Si aun así no responde:

1. Entrar por navegador a la IP (Administración basada en Web).
2. Iniciar sesión (contraseña por defecto suele ser `initpass` o la que figura
   en la etiqueta del equipo).
3. Ir a **Red → Protocolo → SNMP**.
4. Elegir el modo **"Acceso de lectura-escritura v1/v2c"** o, si preferís algo
   más restrictivo, el modo de solo lectura. Lo que **no** funciona es el modo
   *"SNMPv3 read-write access"* solo, porque este programa usa v1/v2c.
5. Aplicar.

### Probar una impresora puntual

```
python monitor_toner.py --ip 192.168.1.50 --comunidad public
python monitor_toner.py --ip 192.168.1.50 --snmp-version 1     (equipos viejos)
```

---

## 7. Programar la revisión automática

### Windows — Programador de tareas

1. Abrir **Programador de tareas** → *Crear tarea básica*.
2. Nombre: `Revision de toner Ricoh`.
3. Desencadenador: **Diariamente**, hora sugerida 07:30.
4. Acción: **Iniciar un programa** → seleccionar `revisar_toner.bat`.
5. En *Iniciar en (opcional)* poner la carpeta donde está el `.bat`
   (importante, si no, no encuentra el archivo de configuración).
6. Marcar *Ejecutar tanto si el usuario inició sesión como si no*.

El `.bat` va guardando todo en `registro_toner.log`.

### Linux — cron

```
30 7 * * * cd /opt/toner && /usr/bin/python3 monitor_toner.py -c impresoras.json --silencioso
```

---

## 8. Avisos por correo

En `impresoras.json`, sección `correo`, poner `"activo": true` y completar el
servidor SMTP y los destinatarios.

**Sobre la clave:** conviene no escribirla en el archivo. El programa la lee de
una variable de entorno cuyo nombre indicás en `clave_env`:

```
setx TONER_SMTP_CLAVE "la_clave"        (Windows, una sola vez)
export TONER_SMTP_CLAVE="la_clave"      (Linux)
```

Si preferís, también acepta `"clave": "..."` directamente en el JSON, pero en ese
caso restringí los permisos del archivo, porque queda en texto plano.

El programa **no manda un correo por cada corrida**. Solo escribe cuando:

- un consumible empeora de estado (pasa de OK a AVISO, o de AVISO a CRÍTICO), o
- el problema sigue sin resolverse y ya pasaron las `horas_entre_avisos`.

Cuando reponés el tóner, el estado se limpia solo.

---

## 9. Cómo interpretar los resultados

El estándar Printer-MIB tiene valores especiales que el programa traduce:

| Lo que muestra | Qué significa |
|---|---|
| `62.0%` | Nivel real medido |
| `queda tóner (sin porcentaje)` | La impresora confirma que hay tóner pero no mide cuánto (valor `-3`). Normal en Brother láser y en varios Ricoh con cartuchos genéricos |
| `Toner Low` u otro texto | Lo que informa la propia impresora en su tabla de alertas. Aparece cuando no hay porcentaje disponible |
| `desconocido` / `no medible` | La impresora no informa ese dato |
| `93% lleno` | Es el **frasco de tóner residual**: acá el porcentaje sube en vez de bajar. Al llegar a 100 hay que cambiarlo |

Ojo con dos cosas propias de Ricoh:

- Muchos modelos informan el nivel **en saltos de 10%**, no continuo. No es un
  error del programa: la impresora entrega ese dato así.
- Con tóner alternativo o rellenado, el chip suele reportar `-3` o quedarse
  clavado en un valor. En esos casos conviene guiarse por el contador de páginas,
  que el programa también registra en el CSV.

---

## 10. Ajustar el lector web (solo si SNMP no es viable)

El respaldo por HTTP es "mejor esfuerzo": el HTML de Web Image Monitor cambia
entre modelos y versiones de firmware. Si en tu modelo no funciona:

1. Entrar por navegador a la página de estado de la impresora.
2. Ver el código fuente (Ctrl+U) y ubicar dónde aparece el nivel de tóner.
3. En `monitor_toner.py`, agregar esa ruta a la lista `RUTAS_WIM` y, si hace
   falta, un patrón nuevo en la función `_parsear_html_toner`.

De todas formas, **SNMP es el camino recomendado**: es un estándar formal
(RFC 3805), no se rompe cuando actualizás el firmware, y da datos que la web ni
muestra, como el número de serie y el contador de páginas.

---

## 11. Problemas frecuentes

| Síntoma | Causa probable |
|---|---|
| `Sin respuesta` en todas | SNMP deshabilitado, o el firewall bloquea UDP 161 |
| `Sin respuesta` en una sola | Impresora apagada, IP cambiada por DHCP |
| `respondio pero no expone la tabla de suministros` | El equipo no es impresora, o la comunidad tiene permisos recortados |
| Niveles que saltan de a 10 | Comportamiento normal del firmware Ricoh |
| Una Brother nunca muestra % | El modelo no lo mide. Guiarse por el aviso `Toner Low` y el contador de páginas |
| Marca sale como "Desconocido" | El equipo no publica un identificador reconocido. No afecta la lectura del tóner |
| El correo no sale | Office 365 exige contraseña de aplicación si hay MFA activo |

**Recomendación:** dejá las impresoras con IP fija o reserva DHCP. Si cambian de
IP, el monitor las va a reportar como caídas.

---

## 12. Códigos de salida

Útiles si algún día lo integrás a Zabbix, Nagios o PRTG:

| Código | Significado |
|---|---|
| 0 | Todo OK |
| 1 | Hay al menos un AVISO |
| 2 | Hay al menos un CRÍTICO |
| 3 | Error de comunicación con alguna impresora |

---

## 13. Servicio 24/7 con panel web

Además del modo por consola, hay un servidor que queda corriendo todo el tiempo
y publica un panel en el navegador.

```
python servidor_toner.py
```

Al arrancar te muestra las direcciones:

```
  Panel en este equipo    : http://localhost:8080
  Desde la red            : http://192.168.30.20:8080
```

La segunda es la que compartís: desde ahí lo abre cualquiera en la red, incluido
el celular.

### Cómo funciona

- Un hilo en segundo plano relee **todas** las impresoras cada 10 minutos
  (configurable en `servidor.intervalo_minutos`).
- El navegador refresca la vista cada 15 segundos, pero **no** consulta las
  impresoras: muestra la última lectura guardada. Así podés tener el panel
  abierto todo el día sin generar tráfico SNMP.
- El botón **Actualizar ahora** sí fuerza una lectura inmediata.
- El historial en CSV y los avisos por correo siguen funcionando igual.

### Cómo leer el panel

- Las impresoras se agrupan por **sucursal**, y las sucursales se ordenan
  poniendo primero las que tienen algo crítico.
- Los contadores de arriba (Crítico / Aviso / En regla / Sin respuesta)
  son **botones**: tocá uno para filtrar.
- El buscador filtra por sucursal, sector, IP, marca o modelo.
- Las barras están divididas en **10 bloques** a propósito: las Ricoh informan
  el nivel de a 10%, así que una barra continua fingiría una precisión que el
  dato no tiene. El porcentaje exacto va al lado.
- El cuadradito de color indica de qué tóner se trata (negro, cian, magenta,
  amarillo). El rayado es el recipiente de residuos.
- Cuando una impresora no informa porcentaje (típico en Brother), la barra
  aparece rayada y en su lugar se muestra el aviso del equipo, por ejemplo
  `Toner Low`.

### Configuración del servidor

En `impresoras.json`:

```json
"servidor": {
  "puerto": 8080,
  "intervalo_minutos": 10,
  "solo_local": false
}
```

`solo_local: true` hace que el panel se vea únicamente desde el mismo equipo.
Dejalo en `false` si querés entrar desde la red.

**Sobre el acceso:** el panel no pide usuario ni contraseña. Es para red interna.
No lo publiques a internet ni le abras puerto en el firewall de borde.

### Que arranque solo con Windows

La forma más simple, sin instalar nada:

1. Abrir **Programador de tareas** → *Crear tarea* (no "básica").
2. Pestaña **General**: marcar *Ejecutar tanto si el usuario inició sesión como
   si no* y *Ejecutar con los privilegios más altos*.
3. Pestaña **Desencadenadores** → Nuevo → *Al iniciar el equipo*.
4. Pestaña **Acciones** → Nuevo → Programa: `iniciar_servidor.bat`,
   y en *Iniciar en* la carpeta donde está el archivo.
5. Pestaña **Configuración**: destildar *Detener la tarea si se ejecuta más de…*
   (si no, Windows lo mata a los 3 días).

El `.bat` ya se reinicia solo si el proceso se cae.

Si preferís un servicio de Windows de verdad (aparece en `services.msc`,
arranca antes del login), la herramienta gratuita **NSSM** lo hace en un paso:

```
nssm install MonitorToner "C:\Python\python.exe" "C:\Herramientas\toner\servidor_toner.py"
nssm set MonitorToner AppDirectory C:\Herramientas\toner
nssm start MonitorToner
```

### En Linux (systemd)

```ini
[Unit]
Description=Monitor de toner
After=network.target

[Service]
WorkingDirectory=/opt/toner
ExecStart=/usr/bin/python3 /opt/toner/servidor_toner.py
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
```

### Direcciones disponibles

| Dirección | Para qué |
|---|---|
| `/` | El panel |
| `/api/estado` | La última lectura en JSON, por si querés integrarlo con otra cosa |
| `/api/historial` | Descarga el CSV acumulado |
| `/salud` | Devuelve 200 si el servicio ya hizo al menos una lectura |


---

## 14. Accesos directos en el escritorio

Hacé doble clic en **`crear_accesos_directos.bat`** una sola vez. Te deja dos
accesos en el escritorio:

| Acceso | Para qué |
|---|---|
| **Monitor de Tóner** | Enciende el servicio. Arranca minimizado, no molesta. |
| **Panel de Tóner** | Abre el panel en el navegador. |

El orden de uso es ese: primero encendés el servicio, después abrís el panel.
Si el servicio ya está corriendo (como tarea programada o servicio de Windows),
con el segundo acceso te alcanza.

El instalador también te pregunta si querés que el servicio **arranque solo al
prender la PC**. Si decís que sí, agrega el acceso a la carpeta de inicio de
Windows. Podés volver a ejecutarlo cuando quieras para cambiar esa decisión.

El puerto del panel lo lee del propio `impresoras.json`, así que si lo cambiás
en la configuración, volvé a ejecutar el instalador para que el acceso apunte
al puerto nuevo.

### Si Windows bloquea el script

Algunas políticas de seguridad impiden ejecutar PowerShell. En ese caso:
hacé clic derecho sobre `crear_accesos.ps1` y elegí **Ejecutar con PowerShell**.

### Crear el acceso a mano

También podés hacerlo sin el instalador: clic derecho en el escritorio →
*Nuevo* → *Acceso directo* → apuntalo a `iniciar_servidor.bat`. Después, clic
derecho en el acceso → *Propiedades* → *Cambiar icono* → *Examinar* →
seleccioná `monitor_toner.ico`.

### Sobre los iconos

Son dos archivos `.ico` con siete tamaños cada uno (de 16 a 256 píxeles),
dibujados por separado para cada tamaño: a 16 píxeles los detalles finos se
convierten en manchas, así que en los chicos el dibujo se simplifica solo.


---

## 15. Grupos: dos niveles de agrupación

Cada impresora tiene un campo `grupo` además de `sucursal`, así el panel las
ordena en dos niveles: primero el grupo, adentro las sucursales.

```json
{
  "nombre": "SUCURSAL CENTRO Kyocera TESORERÍA",
  "grupo": "EMPRESA DEMO",
  "sucursal": "SUCURSAL CENTRO",
  "ubicacion": "TESORERÍA",
  "ip": "192.168.20.19",
  "umbral_aviso": 30
}
```

Ejemplo de grupos:

| Grupo | Sucursales |
|---|---|
| EMPRESA DEMO | SUCURSAL CENTRO, SUCURSAL NORTE |
| GRUPO B | SUCURSAL OESTE |

En el panel aparecen unas pestañas arriba, una por grupo: tocás una y ves solo
ese grupo. El nombre del grupo es texto libre — si querés renombrar
"OTRAS SUCURSALES" o mover una sucursal de grupo, cambiás el campo `grupo` en
`impresoras.json` y listo, no hay que tocar el programa.

Si una impresora no tiene `grupo`, se muestra bajo "SIN GRUPO".


---

## 16. Reiniciar el servicio (importante)

**Cada vez que cambies `impresoras.json` o actualices los archivos del programa,
hay que reiniciar el servicio.** El que está corriendo tiene la versión vieja
cargada en memoria y no se entera de los cambios: `abrir_panel.bat` ve el puerto
ocupado, asume que todo está bien y solo abre el navegador.

Si hiciste un cambio y el panel sigue igual, es esto.

```
reiniciar_servicio.bat
```

Detiene solo los procesos de Python que están corriendo `servidor_toner.py`
(no toca ningún otro Python que tengas abierto), espera dos segundos y arranca
de nuevo.

---

## 17. Apartar las impresoras sin acceso

Si hay impresoras que no se pueden leer y ensucian el panel:

```
limpiar_impresoras.bat
```

Las consulta todas, te muestra cuáles fallan y por qué, y te pregunta antes de
tocar nada.

**No las borra.** Las mueve a `impresoras_sin_acceso.json` con el motivo y la
fecha, y deja un respaldo del archivo anterior. Cuando arregles la red las
volvés a sumar con:

```
python limpiar_impresoras.py --restaurar
```

Otras formas de usarlo:

| Comando | Qué hace |
|---|---|
| `python limpiar_impresoras.py --ver` | Solo informa, no modifica nada |
| `python limpiar_impresoras.py --si` | Aparta sin preguntar |
| `python limpiar_impresoras.py --restaurar` | Devuelve las apartadas |

### Antes de apartar, mirá el aviso

Si una sucursal falla **entera**, la herramienta te lo señala. Eso casi nunca
significa que se rompieron todas las impresoras a la vez: significa que no hay
ruta hasta esa red, o que un firewall bloquea el puerto UDP 161. En ese caso
conviene arreglar el acceso en vez de apartarlas, porque si no vas a terminar
sin monitorear una sucursal completa.

---

## 18. Número de serie y contador de páginas

El panel muestra debajo de cada impresora su número de serie y el total de
páginas impresas:

```
CONTABILIDAD
192.168.6.23  ·  Kyocera  ·  ECOSYS M3655idn
S/N SERIE-DEMO-0001  ·  214.870 pág.
```

El número de serie sirve para pedir el repuesto sin ir hasta el equipo, y el
buscador también busca por serie.

El contador de páginas es el dato más útil a mediano plazo: queda registrado en
`historial_toner.csv` en cada lectura, así que con algunas semanas de historial
se puede calcular cuántas páginas por día imprime cada equipo y estimar cuándo
va a hacer falta el próximo tóner.

Las impresoras que no responden no muestran esta línea, y las que no publican el
dato por SNMP muestran solo lo que sí informan.
