# Job Hunter

Buscador de ofertas de desarrollo que las ordena de mas a menos adecuadas para mi perfil
(JavaScript/TypeScript, Node.js, PostgreSQL e IA engineering), con filtros de seniority,
experiencia pedida, ingles, modalidad y fuente.

- **App de escritorio (Windows):** `JobHunter.exe`, interfaz con tabla, filtros y seguimiento.
- **App para iPhone:** pagina web instalable en `https://joel-404.github.io/job-hunter/`.
  GitHub Actions busca 4 veces al dia y publica los resultados en `docs/jobs.json`.

## Fuentes

| Fuente | Metodo |
|---|---|
| Get on Board | API publica |
| Computrabajo | Listado + pagina de cada oferta (descripcion, salario, modalidad real) |
| LinkedIn, Indeed | Libreria `python-jobspy` (LinkedIn puede bloquear con HTTP 429) |
| Remotive, Remote OK, Jobicy, Himalayas, Working Nomads, We Work Remotely | API o RSS publicos |

Las bolsas remotas se filtran para dejar solo ofertas abiertas a Colombia o LatAm: se descartan
las "US only", "UK only", etc. Todas piden citar la fuente y enlazar a la oferta original; la app
lo hace en cada oferta. Remotive pide maximo 4 consultas diarias, por eso el horario de Actions.

## Archivos

| Archivo | Que hace |
|---|---|
| `hunter.py` | Motor: fuentes principales, deteccion de seniority/anos/ingles, puntaje |
| `boards.py` | Bolsas de empleo remoto |
| `gui.py` | App de escritorio (Tkinter); `build_exe.bat` genera `JobHunter.exe` |
| `cloud.py` | Busqueda sin ventana para GitHub Actions; escribe `docs/jobs.json` |
| `docs/` | App web para el iPhone (PWA) |
| `config.yaml` | Perfil: terminos, pesos del stack, nivel de ingles, ciudades, fuentes |

## iPhone: instalar la app

1. Abre `https://joel-404.github.io/job-hunter/` en **Safari**.
2. Boton Compartir, luego **Agregar a pantalla de inicio**.

Los estados (aplicada, entrevista, descartada) se guardan en el telefono.

## Buscar a mano desde GitHub

Pestana **Actions**, flujo **Buscar ofertas**, boton **Run workflow**.

## Alertas de Telegram (opcional)

Settings, Secrets and variables, Actions: crea `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`.
