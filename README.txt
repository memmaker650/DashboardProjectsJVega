==============================================================================
  DASHBOARD DE PROYECTOS GITHUB
==============================================================================

Dashboard local con todos tus repositorios de GitHub: último tag, última
release y último paquete generado de cada proyecto.

Solo usa Python 3 (librería estándar) y SQLite (sqlite3). No hay que instalar
ninguna dependencia.


------------------------------------------------------------------------------
1. PUESTA EN MARCHA
------------------------------------------------------------------------------

1) Edita el fichero config.env y pon tu GITHUB_TOKEN.

   - Créalo en https://github.com/settings/tokens
   - Tiene que ser un token CLÁSICO con los scopes:
       * repo           -> para ver también los repositorios privados
       * read:packages  -> para leer GitHub Packages
   - Si no quieres usar token, basta con poner GITHUB_USER, pero entonces:
       * solo verás tus repositorios públicos
       * GitHub limita a unas 60 peticiones por hora (unos 30 repos)
       * no se leen los GitHub Packages
       * el último tag no se ordena por fecha (se toma el primero que
         devuelve la API)

   Si config.env no existe, ./start.sh lo crea a partir de
   config.env.example y te pide que lo rellenes.

2) Arranca el servidor:

       ./start.sh

3) Abre en el navegador:

       http://127.0.0.1:8765

   La primera sincronización con GitHub empieza sola al arrancar. Después se
   repite cada 60 minutos (configurable). También puedes forzarla con el botón
   "Sincronizar ahora".

4) Para pararlo:

       ./stop.sh


------------------------------------------------------------------------------
2. CONFIGURACIÓN (config.env)
------------------------------------------------------------------------------

  GITHUB_TOKEN           Token personal de GitHub (recomendado).
  GITHUB_USER            Tu usuario. Solo obligatorio si no hay token.
  GITHUB_AFFILIATIONS    Qué repos incluir con token, separados por comas:
                           OWNER                -> los tuyos (por defecto)
                           COLLABORATOR         -> donde eres colaborador
                           ORGANIZATION_MEMBER  -> de tus organizaciones
  HOST                   Dirección donde escucha (por defecto 127.0.0.1,
                         solo accesible desde este ordenador).
  PORT                   Puerto (por defecto 8765).
  SYNC_INTERVAL_MINUTES  Cada cuántos minutos se sincroniza (por defecto 60;
                         0 = solo manual con el botón).
  DB_PATH                Ruta de la base de datos (por defecto
                         data/dashboard.db).
  PYTHON                 Intérprete a usar (por defecto python3).

config.env tiene permisos 600 (solo tu usuario puede leerlo) y está en
.gitignore para que el token no acabe en un repositorio.

Tras cambiar config.env hay que reiniciar: ./stop.sh && ./start.sh


------------------------------------------------------------------------------
3. QUÉ MUESTRA EL DASHBOARD
------------------------------------------------------------------------------

Contadores superiores:
  - Repositorios totales
  - Repos activos (no forks ni archivados) con tag, con release y con paquete

Tabla de proyectos, una fila por repositorio:
  - Proyecto        Nombre (enlace a GitHub), descripción y etiquetas
                    privado / fork / archivado.
  - Lenguaje        Lenguaje principal.
  - Último tag      El tag cuyo commit es más reciente, con su fecha. Si solo
                    está en tu Mac (en un proyecto que vigila el demonio)
                    aparece con "💻 sin subir a GitHub". Tras subirlo, el
                    aviso desaparece en la siguiente sincronización.
  - Última release  La release marcada como "latest" en GitHub, con fecha.
  - Último paquete  El elemento más reciente entre:
                      * los ficheros adjuntos a la última release
                        (nombre, tamaño, nº de descargas)
                      * las versiones publicadas en GitHub Packages
                        (ghcr.io/container, npm, Maven, NuGet, RubyGems)
  - Último push     Fecha del último push.

  Columnas de la compilación local (las rellena el demonio, sección 9):
  - Compilación     🟢 si el paquete (y el .dmg, si toca) se generó bien,
                    🔴 si falló. Debajo, qué se compiló (rama @ commit o tag).
                    Pasa el ratón por encima para ver el motivo del fallo.
  - Tests           Tests pasados / totales y 🟢 si pasan todos o 🔴 si
                    falla alguno (p. ej. "936/946 🔴"). Clic en el número
                    para abrir el informe HTML de pytest. "—" = el proyecto
                    no tiene tests.
  - Fecha compilación  Fecha y hora en que terminó esa compilación.
  Mientras el demonio compila un proyecto aparece "⏳ compilando…" y la
  página se refresca sola cada 10 segundos hasta que acaba.

Uso:
  - Haz clic en la cabecera de una columna para ordenar (otro clic invierte).
  - Buscador: filtra por nombre, descripción, lenguaje, tag o paquete.
  - Desplegable: Todos / Con tag / Sin tag / Con release / Con paquete.
  - Casillas "Forks" y "Archivados": por defecto están ocultos.
  - Haz clic en una fila para ver todos los ficheros de la última release y
    todos los paquetes de ese proyecto.
  - Las fechas se muestran en relativo ("hace 3 días"); pasa el ratón por
    encima para ver la fecha exacta.
  - Si la última sincronización falla, aparece un aviso rojo con el motivo.
    Si el token no tiene permiso para leer paquetes, aparece un aviso amarillo.


------------------------------------------------------------------------------
4. CÓMO FUNCIONA
------------------------------------------------------------------------------

  GitHub API  --->  github_sync.py  --->  SQLite (data/dashboard.db)
                                                 |
  Navegador   <---  static/index.html  <---  server.py (API JSON)

- server.py arranca un servidor HTTP (librería estándar) y un hilo que
  sincroniza con GitHub al inicio y cada SYNC_INTERVAL_MINUTES.
- github_sync.py descarga los datos:
    * Con token: una consulta GraphQL (50 repos por página) trae repos,
      último tag, última release y sus ficheros; después la API REST de
      GitHub Packages trae los paquetes y su última versión.
    * Sin token: API REST pública (2 peticiones por repo).
- Cada sincronización sustituye todos los datos en una única transacción,
  así el dashboard nunca muestra datos a medias. El histórico de
  sincronizaciones queda en la tabla sync_runs.
- La página consulta la API del servidor y, mientras hay una sincronización
  en curso, comprueba el estado cada 2 segundos. Cada 5 minutos recarga los
  datos sola.

Endpoints del servidor:
  GET  /             La página del dashboard
  GET  /api/repos    Todos los repos con sus ficheros y paquetes (JSON)
  GET  /api/status   Estado de la sincronización (JSON)
  POST /api/sync     Lanza una sincronización en segundo plano
  GET  /healthz      Comprobación de que el servidor responde

Tablas SQLite:
  repos           Un registro por repositorio (tag, release, fechas...)
  release_assets  Ficheros adjuntos a la última release de cada repo
  packages        Paquetes de GitHub Packages y su última versión
  sync_runs       Histórico de sincronizaciones (inicio, fin, estado, error)

Puedes consultarla directamente, por ejemplo:

  sqlite3 data/dashboard.db "SELECT name, latest_tag, latest_release_tag FROM repos;"


------------------------------------------------------------------------------
5. SCRIPTS
------------------------------------------------------------------------------

start.sh
  - Crea config.env si no existe y lo carga.
  - Si el servidor ya está en marcha, lo indica y no arranca otro.
  - Comprueba que python3 existe y que el puerto está libre.
  - Lanza server.py en segundo plano, guarda el PID en run/server.pid y
    espera hasta 10 segundos a que responda en /healthz.
  - Si falla, muestra las últimas líneas del log.

stop.sh
  - Lee el PID de run/server.pid y comprueba que corresponde a server.py
    (por si el PID lo ha reutilizado otro proceso).
  - Envía SIGTERM y espera hasta 10 segundos; si no se detiene, SIGKILL.
  - Borra el fichero PID.

build.sh
  - Genera el paquete versionado en dist/ (ver sección 8).


------------------------------------------------------------------------------
6. FICHEROS
------------------------------------------------------------------------------

  start.sh             Arranca el servidor
  stop.sh              Para el servidor
  config.env           Tu configuración (token, puerto...). No compartir.
  config.env.example   Plantilla de configuración
  server.py            Servidor HTTP y sincronización periódica
  github_sync.py       Consultas a la API de GitHub
  db.py                Esquema y acceso a SQLite
  static/index.html    La interfaz del dashboard
  static/favicon*      Icono de la pestaña del navegador (D naranja)
  data/dashboard.db    Base de datos: datos de GitHub y también el historial
                       de compilaciones del demonio (tablas builds,
                       daemon_repos y daemon_refs)
  logs/server.log      Log del servidor
  run/server.pid       PID del servidor en marcha
  build.sh             Genera el paquete versionado
  dist/                Paquetes generados por build.sh (no se suben a Git)
  .github/workflows/   Integración continua y releases (GitHub Actions)
  daemon/              Demonio de compilación local (ver sección 9)


------------------------------------------------------------------------------
7. PROBLEMAS FRECUENTES
------------------------------------------------------------------------------

"Token de GitHub inválido o caducado (401)"
  Revisa GITHUB_TOKEN en config.env o genera uno nuevo.

"Límite de peticiones de GitHub agotado"
  Pasa sin token. Pon un GITHUB_TOKEN o espera a la hora indicada.

"No se pudieron leer los GitHub Packages"
  El token necesita el scope read:packages y ser un token clásico (los
  tokens "fine-grained" no pueden leer GitHub Packages). El resto del
  dashboard funciona igualmente.

"El puerto 8765 ya está ocupado"
  Cambia PORT en config.env.

El servidor no arranca
  Mira logs/server.log.

Errores de certificados SSL
  El Python de python.org en macOS puede no traer certificados. El programa
  usa los del sistema (/etc/ssl/cert.pem); si aun así falla, ejecuta
  "Install Certificates.command" en la carpeta de Python dentro de
  /Applications.


------------------------------------------------------------------------------
8. INTEGRACIÓN CONTINUA Y PAQUETES VERSIONADOS (GitHub Actions)
------------------------------------------------------------------------------

Guía paso a paso (configuración inicial, publicar versiones, arreglar
errores): .github/GUÍA.txt

Generar el paquete a mano (en local):

    ./build.sh v1.2.0

  Crea en dist/:
    dashboard-projects-1.2.0.tar.gz
    dashboard-projects-1.2.0.zip
    dashboard-projects-1.2.0.sha256   (sumas de verificación)

  Sin argumento, la versión sale de git (git describe), por ejemplo
  1.2.0-3-gabc1234 si llevas 3 commits desde el tag v1.2.0.
  Dentro del paquete va un fichero VERSION con la versión.

Workflows (carpeta .github/workflows/). Funcionan cuando el repositorio
está subido a GitHub; no hay que instalar nada.

  ci.yml
    En cada push a main y en cada pull request ejecuta build.sh.
    Si algo no compila, la ejecución sale en rojo en la pestaña Actions.
    El paquete generado se puede descargar desde esa ejecución (14 días).

  release.yml
    Publica una versión. Hay dos formas de lanzarlo:

    a) Con un tag:
         git tag v1.2.0
         git push origin v1.2.0

    b) A mano: en GitHub, pestaña Actions > Release > Run workflow,
       escribiendo la versión (si el tag no existe, se crea).

    Construye el paquete con build.sh y crea la release v1.2.0 con los
    ficheros de dist/ adjuntos y unas notas generadas a partir de los
    commits. Los tags con guion (v1.3.0-beta.1) se publican como
    pre-release.

Después de publicar, el dashboard muestra la nueva versión en las columnas
"Último tag", "Última release" y "Último paquete" en la siguiente
sincronización (o al pulsar "Sincronizar ahora").

Para usar esto en otros proyectos: copia .github/workflows/ y build.sh y
cambia en build.sh el nombre (NAME), la lista de ficheros (FILES) y, si hace
falta, cómo se compila.


------------------------------------------------------------------------------
9. DEMONIO DE COMPILACIÓN LOCAL (daemon/)
------------------------------------------------------------------------------

Un proceso que corre siempre en segundo plano en este Mac y vigila tus
proyectos. No depende de GitHub: compila en local, en cuanto detecta:

  Un commit nuevo en cualquier rama (también los que llegan con git pull)
    -> ejecuta build.sh y deja un paquete de prueba en
       <proyecto>/dist/dev/<Proyecto>-<versión>.tar.gz/.zip/.sha256
       (la versión sale de git describe, p. ej. 1.2.0-3-gabc1234).
       Se conservan los 5 últimos.

  Un tag nuevo que empiece por "v" (p. ej. v1.2.0)
    -> ejecuta build.sh con esa versión:
       <proyecto>/dist/<Proyecto>-1.2.0.tar.gz/.zip/.sha256
    -> en las apps Briefcase (BikeCompFollowUp, BolsaPy, OrbesApp,
       RuneQuest) genera además <proyecto>/dist/<App>-1.2.0.dmg

  Proyectos con build_dmg.sh en vez de build.sh (GeneticAlgo_v1, PyANN)
    -> ejecuta ese script pasándole la versión, sobre una copia del commit
       o del tag, y copia el .dmg que deja en su dist/:
         tag     <proyecto>/dist/<App>-v1.2.0.dmg
         commit  <proyecto>/dist/dev/<App>-<versión>.dmg  (los 5 últimos)

  myGPXlab: build.sh en cada commit y, en los tags, su scripts/release.sh
    -> <proyecto>/dist/myGPXlab-1.2.0.dmg (se indica con "dmg_script")

En todas las compilaciones (commit, tag o a mano) pasa además los tests
con pytest y genera un informe HTML:
    daemon/informes/<proyecto>/<proyecto>_<id>.html  (se guardan 30)
El resultado (compilación 🟢/🔴, tests 45/50 🟢/🔴, fecha y hora) se guarda
en data/dashboard.db y sale en las columnas Compilación, Tests y Fecha
compilación del dashboard.

  - Los tests corren en un entorno Python propio de cada proyecto (3.11,
    salvo que se indique otro con "python" en config.json)
    (daemon/envs/<proyecto>), que el demonio crea solo con las dependencias
    del requirements.txt del proyecto o, en las apps Briefcase, del
    pyproject.toml (requires + test_requires + macOS). Solo se reconstruye
    cuando cambian esas dependencias (la primera vez tarda un poco más).
  - Busca los tests en la carpeta tests/ (o ficheros test_*.py) de la raíz
    o de la carpeta de la app Briefcase. Si no hay, la columna Tests sale
    como "—" (GeneticV2, PyiOS y el propio dashboard, de momento).
  - Si la compilación va bien pero fallan tests, el estado queda como
    "tests fallidos".

Al terminar cada compilación sale una notificación de macOS (🟢 / 🔴) con
el resultado de los tests.

Solo vigila los repos de ~/PycharmProjects (y un nivel más abajo) que
tengan un build.sh como los de estos proyectos (con GIT_REF y OUT_DIR) o un
build_dmg.sh. Si añades uno a un proyecto nuevo, lo detecta solo.
La primera vez que ve un proyecto solo "toma nota" de sus commits y tags:
compila a partir de los cambios siguientes. Para generar un tag que ya
existía: ./compilar.sh Proyecto@v1.0

Compila el código guardado en git (el commit o el tag), no lo que tengas
sin commitear. No modifica tus repositorios.

Si haces varios commits seguidos antes de que empiece a compilar, solo
compila el último. Si el Mac estaba apagado o el demonio parado, al
arrancar compila lo que haya cambiado mientras tanto.

Comandos (en la carpeta daemon/):

    ./instalar.sh      Lo instala y arranca. Se inicia solo en cada inicio
                       de sesión y se reinicia si se cae. Crea daemon/.venv
                       con Briefcase (para los .dmg). Repetirlo lo reinstala.
    ./estado.sh        ¿Está en marcha? Proyectos vigilados y últimas
                       compilaciones (./estado.sh 30 para ver 30).
    ./compilar.sh      Compila ya (paquete + tests + informe) el commit
                       actual de todos los proyectos, sin esperar a un
                       commit nuevo. ./compilar.sh BolsaPy RuneQuest para
                       solo esos. Útil para rellenar el dashboard.
                       ./compilar.sh GeneticAlgo_v1@v0.1 genera la versión
                       de un tag que ya existe.
    ./desinstalar.sh   Lo para y quita el arranque automático. No borra
                       paquetes, historial ni logs.

Logs:
    daemon/logs/compilador.log                 qué detecta y qué compila
    daemon/logs/builds/<proyecto>/*.log        salida completa de cada
                                               compilación (se guardan 30)

Configuración: daemon/config.json (se relee en cada vuelta, no hace falta
reiniciar):

    carpeta_proyectos            dónde buscar repos (~/PycharmProjects)
    intervalo_segundos           cada cuánto mira si hay cambios (15)
    patron_tags                  qué tags generan versión ("v*")
    paquetes_commit_a_conservar  paquetes de prueba en dist/dev (5)
    logs_por_proyecto_a_conservar  logs e informes de tests     (30)
    python_tests                 Python de los entornos de tests ("python3.11")
    notificaciones               true / false
    excluir                      ["Proyecto", ...] para no vigilarlos
    repos_extra                  ["/ruta/a/otro/repo", ...] fuera de la
                                 carpeta de proyectos
    proyectos                    ajustes por proyecto:
        "dmg": "carpeta"         carpeta con el pyproject.toml de Briefcase
                                 ("." si está en la raíz). Ahí se buscan
                                 también los tests.
        "dmg_script": "script {tag} opciones"
                                 script propio que genera el .dmg de un tag
                                 en dist/. Se ejecuta en un clon temporal del
                                 repo, así que debe estar en un commit de la
                                 rama actual.
        "python": "python3.14"   Python para los tests (y "dmg_script")
        "pythonpath": "src"      carpeta con el código, si los tests la
                                 necesitan en PYTHONPATH
        "tests": false           no pasar los tests de ese proyecto
        "tests_dir": "carpeta"   dónde ejecutar pytest, si no es la raíz
                                 ni la carpeta "dmg"
        "dependencias_extra": [] paquetes pip que añadir al entorno de tests
        "sin_dependencias": []   paquetes que quitar (p. ej. uno que no
                                 instala en este Mac)

    Ejemplo:
        "BolsaPy": { "dmg": "bolsapy", "dependencias_extra": ["pytest-mock"] }

Relación con GitHub: son independientes. Al subir un tag, GitHub genera
la release (lo que muestra el dashboard) y el demonio genera la misma
versión en tu Mac, en dist/. El historial local queda en
data/dashboard.db (tabla builds).

Problemas:
  - No sale ninguna notificación: Ajustes del Sistema > Notificaciones >
    "Script Editor" (o "osascript") > Permitir.
  - Falla un .dmg o los tests no arrancan (🔴 con 0/0): mira el log en
    daemon/logs/builds/<proyecto>/. Si no se instala una dependencia,
    quítala con "sin_dependencias" o borra daemon/envs/<proyecto> para
    que se vuelva a crear.
  - Tras mover la carpeta del dashboard: ejecuta otra vez ./instalar.sh.
