#!/usr/bin/env python3
"""
Job Hunter: busca ofertas de desarrollo que hagan match con tu perfil,
las puntua, elimina duplicados y te avisa por Telegram.

Fuentes:
  - GetOnBoard  -> API publica JSON (estable)
  - Computrabajo -> scraping HTML del listado (fragil si cambian el HTML)
  - LinkedIn / Indeed -> libreria JobSpy (scraping, puede bloquearse)

Uso:
  python hunter.py                 # una pasada
  python hunter.py --loop          # repite cada interval_minutes
  python hunter.py --dry-run       # no envia Telegram ni guarda en BD
  python hunter.py --test-telegram # envia un mensaje de prueba
"""
from __future__ import annotations

import argparse
import csv
import html
import logging
import os
import random
import re
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import requests
import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# Con PyInstaller, __file__ apunta a una carpeta temporal; usamos la del .exe
BASE_DIR = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent)
DB_PATH = BASE_DIR / "jobs.db"
CSV_PATH = BASE_DIR / "ofertas.csv"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

log = logging.getLogger("hunter")


# ------------------------------------------------------------------ modelo
@dataclass
class Job:
    source: str
    id: str
    title: str
    company: str
    location: str
    url: str
    description: str = ""
    modality: str = "unknown"  # remote | hybrid | onsite | unknown
    posted: str = ""
    salary: str = ""
    score: int = 0
    matched: list[str] = field(default_factory=list)
    seniority: str = ""          # Junior | Mid | Senior | "" (sin dato)
    years: int | None = None     # anos de experiencia minimos pedidos
    english: str = ""            # No piden | Basico | Intermedio | Avanzado | "" (sin dato)
    english_inferred: bool = False  # True si se deduce porque la oferta esta en ingles
    cv: str = ""                 # version de hoja de vida sugerida, p. ej. "JavaScript ES"
    startup: bool = False        # empresa tipo startup (fuente de startups o lo dice la oferta)

    @property
    def uid(self) -> str:
        return f"{self.source}:{self.id}"

    @property
    def fingerprint(self) -> str:
        """Detecta la misma oferta publicada en varias plataformas."""
        return norm(f"{self.title}|{self.company}")


# ---------------------------------------------------------------- utilidades
def norm(text: str) -> str:
    """minusculas y sin tildes, para comparar."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text.lower()).strip()


def has_kw(text: str, kw: str) -> bool:
    """Coincidencia por palabra completa: 'java' no coincide con 'javascript'."""
    kw = re.escape(norm(kw))
    return re.search(rf"(?<![a-z0-9]){kw}(?![a-z0-9])", text) is not None


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    return BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)


def detect_modality(text: str) -> str:
    t = norm(text)
    if re.search(r"\bhibrid|\bhybrid", t):
        return "hybrid"
    if re.search(r"remot|teletrabajo|home office|trabajo desde casa|work from home|anywhere", t):
        return "remote"
    if re.search(r"presencial|on-?site", t):
        return "onsite"
    return "unknown"


def http_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "es-CO,es;q=0.9,en;q=0.8"})
    return s


# ------------------------------------------------------------------ fuentes
def _gob_names(rel: dict | None) -> list[str]:
    """Nombres de una relacion expandida de GetOnBoard (paises, regiones)."""
    out = []
    for x in (rel or {}).get("data", []) or []:
        name = (x.get("attributes") or {}).get("name") or x.get("id")
        if name:
            out.append(str(name))
    return out


def gob_modality(a: dict, cfg: dict) -> tuple[str, str]:
    """Devuelve (modalidad, ubicacion) usando los campos reales de GetOnBoard.

    remote_modality:
      fully_remote -> remoto desde cualquier pais
      remote_local -> remoto, pero solo para residentes de ciertos paises/regiones
      hybrid / no_remote -> oficina (casi siempre en Chile)
    """
    countries = _gob_names(a.get("location_tenants"))
    regions = _gob_names(a.get("location_regions"))
    mod = a.get("remote_modality") or ""
    allowed = [norm(c) for c in cfg.get("remote_countries_ok", ["colombia"])]
    allowed_regions = [norm(r) for r in cfg.get("remote_regions_ok",
                                                 ["latam", "latin america", "america latina",
                                                  "americas", "south america", "sudamerica"])]
    if mod == "fully_remote":
        return "remote", "Remoto (cualquier pais)"
    if mod == "remote_local":
        where = countries + regions
        label = "Remoto solo desde: " + (", ".join(where) or "no especificado")
        ok = any(norm(c) in allowed for c in countries) or any(
            any(r in norm(g) for r in allowed_regions) for g in regions)
        return ("remote" if ok else "remote_restricted"), label
    place = ", ".join(a.get("countries") or countries) or "N/D"
    return ("hybrid" if mod == "hybrid" else "onsite"), place


GOB_URL = "https://www.getonbrd.com/api/v0/search/jobs"
GOB_PER_PAGE = 50


def _gob_job(item: dict, cfg: dict) -> Job:
    a = item.get("attributes", {})
    company = a.get("company", {}).get("data", {}).get("attributes", {}).get("name") or "N/D"
    modality, location = gob_modality(a, cfg)
    sen_key = (((a.get("seniority") or {}).get("data") or {}).get("attributes") or {}).get("locale_key", "")
    published = a.get("published_at")
    posted = (datetime.fromtimestamp(published).strftime("%Y-%m-%d")
              if isinstance(published, (int, float)) else "")
    salary = ""
    if a.get("min_salary") or a.get("max_salary"):
        salary = f"USD {a.get('min_salary') or '?'} - {a.get('max_salary') or '?'}"
    desc = " ".join(strip_html(a.get(k, "")) for k in ("description", "functions", "desirable"))
    return Job(source="getonboard", id=str(item.get("id")), title=a.get("title", ""),
               company=company, location=location,
               url=item.get("links", {}).get("public_url", ""), description=desc,
               modality=modality, posted=posted, salary=salary,
               seniority=GOB_SENIORITY.get(sen_key, ""))


def fetch_getonboard(cfg: dict, sess: requests.Session) -> list[Job]:
    """API publica: GET https://www.getonbrd.com/api/v0/search/jobs (varias paginas por termino)."""
    jobs: list[Job] = []
    pages = int(cfg.get("gob_pages", 2))
    for term in cfg["search_terms"]:
        for page in range(1, pages + 1):
            try:
                r = sess.get(GOB_URL, params={
                    "query": term, "per_page": GOB_PER_PAGE, "page": page,
                    "expand": '["company","location_tenants","location_regions","seniority"]'},
                    timeout=20)
                r.raise_for_status()
                data = r.json().get("data", [])
            except Exception as e:  # noqa: BLE001
                log.warning("GetOnBoard '%s' p%d fallo: %s", term, page, e)
                break
            jobs.extend(_gob_job(item, cfg) for item in data)
            time.sleep(1)
            if len(data) < GOB_PER_PAGE:
                break
    return jobs


def _ct_slug(term: str) -> str:
    t = norm(term).replace(".", "")
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


CT_BASE = "https://co.computrabajo.com"
MESES = {m: i for i, m in enumerate(
    ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
     "septiembre", "octubre", "noviembre", "diciembre"], start=1)}


def ct_date(text: str) -> str:
    """'Hace 3 dias', 'Ayer', 'Hace 5 horas', '13 de octubre' -> 'YYYY-MM-DD'."""
    t = norm(text)
    today = datetime.now()
    m = re.search(r"hace\s+(\d+)\s+(minuto|hora|dia|semana|mes)", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        days = {"minuto": 0, "hora": 0, "dia": n, "semana": 7 * n, "mes": 30 * n}[unit]
        return (today - timedelta(days=days)).strftime("%Y-%m-%d")
    if "ayer" in t:
        return (today - timedelta(days=1)).strftime("%Y-%m-%d")
    if "hoy" in t:
        return today.strftime("%Y-%m-%d")
    m = re.search(r"(\d{1,2})\s+de\s+([a-z]+)", t)
    if m and m.group(2) in MESES:
        d = datetime(today.year, MESES[m.group(2)], int(m.group(1)))
        if d > today:
            d = d.replace(year=today.year - 1)
        return d.strftime("%Y-%m-%d")
    return ""


def parse_computrabajo(page_html: str) -> list[Job]:
    """Separado de la descarga para poder probarlo con HTML guardado."""
    soup = BeautifulSoup(page_html, "html.parser")
    jobs: list[Job] = []
    for art in soup.select("article.box_offer"):
        link = art.select_one("h2 a")
        if not link:
            continue
        comp = art.select_one("a[offer-grid-article-company-url]")
        loc = art.select_one("p.fs16.fc_base.mt5:not(.dFlex) span.mr10")
        extra = art.select_one("div.fs13")
        date = art.select_one("p.fc_aux")
        jobs.append(Job(
            source="computrabajo",
            id=art.get("data-id") or link["href"],
            title=link.get_text(strip=True),
            company=comp.get_text(strip=True) if comp else "Confidencial",
            location=loc.get_text(strip=True) if loc else "N/D",
            url=urljoin(CT_BASE, link["href"].split("#")[0]),
            description="",  # el listado no trae descripcion
            modality=detect_modality(
                f"{link.get_text(strip=True)} {extra.get_text(' ', strip=True) if extra else ''}"
            ),
            posted=ct_date(date.get_text(" ", strip=True)) if date else "",
        ))
    return jobs


def parse_ct_detail(page_html: str) -> tuple[str, str]:
    """Descripcion completa y salario desde la pagina de una oferta de Computrabajo."""
    soup = BeautifulSoup(page_html, "html.parser")
    box = soup.select_one("div[div-link='oferta']") or soup.select_one("div.mb40")
    text = box.get_text(" ", strip=True) if box else ""
    m = re.search(r"\$\s?[\d.]+(?:,\d+)?\s*\([^)]*\)", text)
    return text[:6000], (m.group(0) if m else "")


def ct_modality_from_detail(desc: str) -> str | None:
    """La cabecera de la oferta dice 'Remoto', 'Presencial' o 'Presencial y remoto' (hibrido)."""
    head = norm(desc[:300])
    if "presencial y remoto" in head or "hibrid" in head:
        return "hybrid"
    if "remoto" in head:
        return "remote"
    if "presencial" in head:
        return "onsite"
    return None


def _known_descriptions(source: str) -> dict[str, str]:
    """Descripciones ya guardadas por la app, para no volver a descargarlas."""
    try:
        con = sqlite3.connect(DB_PATH)
        rows = con.execute("SELECT uid, description FROM ofertas WHERE source=?", (source,)).fetchall()
        con.close()
        return {u: dsc for u, dsc in rows if dsc}
    except sqlite3.Error:
        return {}


def fetch_computrabajo(cfg: dict, sess: requests.Session) -> list[Job]:
    jobs: list[Job] = []
    pages = int(cfg.get("ct_pages", 2))
    for term in cfg["search_terms"]:
        for page in range(1, pages + 1):
            url = f"{CT_BASE}/trabajo-de-{_ct_slug(term)}" + (f"?p={page}" if page > 1 else "")
            try:
                r = sess.get(url, timeout=20)
                r.raise_for_status()
                found = parse_computrabajo(r.text)
            except Exception as e:  # noqa: BLE001
                log.warning("Computrabajo '%s' p%d fallo: %s", term, page, e)
                break
            if not found:
                if page == 1:
                    log.warning("Computrabajo '%s': 0 resultados", term)
                break
            jobs.extend(found)
            time.sleep(2)
            if len(found) < 20:
                break
    _ct_enrich(jobs, cfg, sess)
    return jobs


def _ct_enrich(jobs: list[Job], cfg: dict, sess: requests.Session) -> None:
    """El listado no trae descripcion: se abre cada oferta candidata (remota/Cali y reciente)."""
    known = _known_descriptions("computrabajo")
    budget = int(cfg.get("ct_detail_max", 80))
    todo = []
    seen: set[str] = set()
    for j in jobs:
        if j.uid in seen:
            continue
        seen.add(j.uid)
        if known.get(j.uid):
            j.description = known[j.uid]
            j.modality = ct_modality_from_detail(j.description) or j.modality
        elif location_ok(j, cfg) and age_days(j.posted) <= cfg.get("max_age_days", 30):
            todo.append(j)
    todo = todo[:budget]
    for n, j in enumerate(todo, 1):
        try:
            r = sess.get(j.url, timeout=20)
            r.raise_for_status()
            j.description, sal = parse_ct_detail(r.text)
            j.salary = j.salary or sal
            j.modality = ct_modality_from_detail(j.description) or j.modality
        except Exception as e:  # noqa: BLE001
            log.warning("Computrabajo detalle fallo: %s", e)
        if n % 10 == 0 or n == len(todo):
            log.info("Computrabajo: leyendo descripciones %d/%d", n, len(todo))
        time.sleep(1)


class _BlockWatcher(logging.Handler):
    """Detecta en los logs de JobSpy cuando un sitio responde 403/429 (bloqueo)."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.blocked: set[str] = set()

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if any(s in msg for s in ("429", "403", "blocked")):
            self.blocked.add(record.name.split(".")[-1])  # jobspy.linkedin -> linkedin


def fetch_jobspy(cfg: dict, sites: list[str]) -> list[Job]:
    """LinkedIn / Indeed via python-jobspy, un sitio a la vez.

    Si un sitio bloquea (HTTP 429/403), se deja de consultar en esta corrida
    para no empeorar el bloqueo de tu IP; los demas sitios siguen.
    """
    try:
        from jobspy import scrape_jobs
    except ImportError:
        log.warning("python-jobspy no instalado; omito %s", sites)
        return []

    watcher = _BlockWatcher()
    js_log = logging.getLogger("jobspy")
    js_log.addHandler(watcher)
    js_log.propagate = False  # sus errores no ensucian tu consola; los resumimos abajo
    terms = cfg.get("jobspy_terms") or cfg["search_terms"]
    proxy = os.getenv("JOBSPY_PROXY") or None
    pause = cfg.get("jobspy_pause_seconds", [8, 15])
    jobs: list[Job] = []
    try:
        for site in sites:
            got = 0
            for term in terms:
                if site in watcher.blocked:
                    break
                try:
                    df = scrape_jobs(
                        site_name=[site],
                        search_term=term,
                        location="Colombia",
                        country_indeed="colombia",
                        results_wanted=cfg.get("results_per_term", 15),
                        hours_old=cfg.get("hours_old", 72),
                        description_format="markdown",
                        fetch_description=bool(cfg.get("linkedin_fetch_details", False)),
                        proxies=[proxy] if proxy else None,
                        verbose=0,
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning("%s '%s' fallo: %s", site, term, e)
                    continue
                rows = df.to_dict("records")
                got += len(rows)
                jobs.extend(_jobspy_rows(rows))
                time.sleep(random.uniform(*pause))
            if site in watcher.blocked:
                log.warning("%s: bloqueado (HTTP 429/403). Se omite el resto de esta corrida; "
                            "trajo %d antes del bloqueo", site, got)
            else:
                log.info("%s: %d", site, got)
    finally:
        js_log.removeHandler(watcher)
    return jobs


def _jobspy_rows(rows: list[dict]) -> list[Job]:
    jobs: list[Job] = []
    for row in rows:
        desc = row.get("description") or ""
        desc = desc if isinstance(desc, str) else ""
        loc = row.get("location") or ""
        loc = loc if isinstance(loc, str) else "N/D"
        modality = "remote" if row.get("is_remote") is True else detect_modality(
            f"{row.get('title', '')} {loc} {desc[:1500]}"
        )
        salary = ""
        if row.get("min_amount") == row.get("min_amount") and row.get("min_amount"):
            salary = f"{row.get('currency') or ''} {row.get('min_amount')}-{row.get('max_amount')}"
        jobs.append(Job(
            source=str(row.get("site")),
            id=str(row.get("id") or row.get("job_url")),
            title=str(row.get("title") or ""),
            company=str(row.get("company") or "N/D"),
            location=loc,
            url=str(row.get("job_url") or ""),
            description=desc,
            modality=modality,
            posted=str(row.get("date_posted") or ""),
            salary=salary,
            seniority=LINKEDIN_LEVEL.get(str(row.get("job_level") or "").lower(), ""),
        ))
    return jobs


# ------------------------------------------------------------ seniority
GOB_SENIORITY = {"no_experience_required": "Junior", "trainee": "Junior", "junior": "Junior",
                 "semi_senior": "Mid", "senior": "Senior", "expert": "Senior"}
LINKEDIN_LEVEL = {"internship": "Junior", "entry level": "Junior", "associate": "Junior",
                  "mid-senior level": "Mid", "director": "Senior", "executive": "Senior"}
_SEN_PATTERNS = [  # orden importa: "semi senior" antes que "senior"
    ("Mid", r"semi[\s-]?senior|\bssr\b|\bmid[\s-]?(level|senior)?\b|\bintermedio\b|nivel medio"),
    ("Senior", r"\bsenior\b|\bsr\b|\blead\b|\blider tecnico\b|\bprincipal\b|\bstaff\b|\bexpert\b|\barquitecto\b|\barchitect\b"),
    ("Junior", r"\bjunior\b|\bjr\b|trainee|practicante|pasante|aprendiz|\bintern(ship)?\b|entry[\s-]level|"
               r"sin experiencia|recien egresado|graduate"),
]
_YEARS_RE = re.compile(
    r"(?:minimo|al menos|at least|mas de)?\s*(\d{1,2})\s*(?:\+|o mas|or more)?\s*"
    r"(?:(?:-|a|to)\s*\d{1,2}\s*)?(?:anos|ano|years?|yrs?)\b")


def extract_years(text: str) -> int | None:
    """Minimo de anos de experiencia pedidos ('3+ anos de experiencia', '2-4 years of experience')."""
    t = norm(text)
    found = []
    for m in _YEARS_RE.finditer(t):
        window = t[max(0, m.start() - 60): m.end() + 60]
        n = int(m.group(1))
        if "experien" in window and n <= 15:
            found.append(n)
    return min(found) if found else None


def _sen_from_text(text: str) -> str:
    t = norm(text)
    for level, pat in _SEN_PATTERNS:
        if re.search(pat, t):
            return level
    return ""


def detect_seniority(title: str, description: str, structured: str = "") -> tuple[str, int | None]:
    """Prioridad: dato de la plataforma > titulo > anos pedidos > descripcion."""
    years = extract_years(description) if description else None
    if structured:
        return structured, years
    lvl = _sen_from_text(title)
    if lvl:
        return lvl, years
    if years is not None:
        return ("Junior" if years <= 2 else "Mid" if years <= 4 else "Senior"), years
    return _sen_from_text(description[:3000]), years


# --------------------------------------------------------------- ingles
ENGLISH_LEVELS = ["No piden", "Basico", "Intermedio", "Avanzado"]
_EN = r"(?:ingles|english)"
_EN_PATTERNS = [  # de mayor a menor: si piden varios, cuenta el mas alto
    ("No piden", r"no (?:se )?(?:requiere|necesita|es necesario|exigimos)[^.]{0,25}" + _EN + r"|sin " + _EN),
    ("Avanzado", _EN + r"[^.\n]{0,40}(?:avanzado|fluido|fluent|fluid|advanced|nativo|native|bilingue|c1|c2)\b"
                 r"|\b(?:avanzado|fluido|fluent|advanced|nativo|native|c1|c2)\b[^.\n]{0,25}" + _EN +
                 r"|\bbilingue\b|\bbilingual\b|fluency in english|english fluency|professional working proficiency"),
    ("Intermedio", _EN + r"[^.\n]{0,40}(?:intermedio|intermediate|conversacional|conversational|b1|b2)\b"
                   r"|\b(?:intermedio|intermediate|upper[\s-]intermediate|conversacional|conversational|b1|b2)\b[^.\n]{0,25}" + _EN),
    ("Basico", _EN + r"[^.\n]{0,40}(?:basico|basic|tecnico|technical|lectura|reading|a1|a2)\b"
               r"|\b(?:basico|basic|tecnico|lectura|a2)\b[^.\n]{0,25}" + _EN),
]
_EN_WORDS = set("the and with you your we our of to for in is are will be experience team work".split())
_ES_WORDS = set("el la los las de del con para que y en es una un experiencia equipo trabajo".split())


def text_is_english(text: str) -> bool | None:
    words = re.findall(r"[a-z]+", norm(text)[:4000])
    if len(words) < 15:
        return None
    en = sum(w in _EN_WORDS for w in words)
    es = sum(w in _ES_WORDS for w in words)
    return en > es * 1.5


def detect_english(title: str, description: str) -> tuple[str, bool]:
    """(nivel, inferido). Mencion explicita > idioma de la oferta > sin dato."""
    t = norm(f"{title} . {description}")
    for level, pat in _EN_PATTERNS:
        if re.search(pat, t):
            return level, False
    if not description:
        return "", False
    lang = text_is_english(description)
    if lang is None:
        return "", False
    return ("Avanzado", True) if lang else ("No piden", False)


# ------------------------------------------------------------ startups
STARTUP_SOURCES = {"hackernews", "ycombinator"}
_STARTUP_RE = re.compile(  # "trabajamos con startups" no cuenta: solo cuando la empresa lo es
    r"\b(?:somos|we are|we're|is) (?:an? |una )?(?:[\w-]+ ){0,3}start-?ups?\b"
    r"|\bstart-?up (?:de|en|based|backed|building|que)\b|\(.{0,20}start-?up"
    r"|\b(?:early|seed)[\s-]stage\b|\bseries [abc]\b|\bserie [abc]\b|y combinator|\byc [swfx]\d{2}\b"
    r"|venture[\s-]backed|founding engineer|ingeniero fundador|empresa emergente")


def is_startup(job: Job) -> bool:
    """Fuente de startups (HN, YC) o la oferta se presenta como startup."""
    if job.source in STARTUP_SOURCES:
        return True
    return bool(_STARTUP_RE.search(norm(f"{job.title} {job.description[:4000]}")))


# ------------------------------------------------------------ hoja de vida
def suggest_cv(job: Job, cfg: dict) -> str:
    """Que version de la hoja de vida enviar: el enfoque con mas coincidencias
    (titulo cuenta doble) y el idioma segun lo que pide la oferta."""
    profiles = cfg.get("cv_profiles") or {}
    if not profiles:
        return ""
    title, body = norm(job.title), norm(job.description)
    best, best_pts = None, 0
    for name, kws in profiles.items():
        pts = sum(4 if has_kw(title, k) else 1 if has_kw(body, k) else 0 for k in kws)
        if pts > best_pts:
            best, best_pts = name, pts
    best = best or cfg.get("cv_default", next(iter(profiles)))
    lang = "EN" if job.english == "Avanzado" or job.english_inferred else "ES"
    return f"{best} {lang}"


# ---------------------------------------------------------------- scoring
# Si el titulo no tiene ninguna de estas palabras, no es un rol de desarrollo
# (p. ej. "Analista de Revenue", "Practicante de Gestion Humana").
TECH_TITLE = ["desarrollador", "desarrolladora", "developer", "programador", "programadora",
              "ingeniero", "ingeniera", "engineer", "software", "backend", "back-end", "frontend",
              "front-end", "full stack", "fullstack", "full-stack", "devops", "data", "datos",
              "ia", "ai", "ml", "llm", "qa", "tester", "web", "node", "node.js", "nodejs",
              "javascript", "typescript", "python", "java", "api", "cloud", "sistemas", "it",
              "tecnologia", "rpa", "automatizacion", "automation", "tech", "dev", "sre"]
GENERIC_TITLE = ["desarrollador", "developer", "programador", "ingeniero de software",
                 "software engineer", "backend", "frontend", "full stack", "fullstack"]


def location_ok(job: Job, cfg: dict) -> bool:
    """Remoto siempre; hibrido o sin dato solo en tus ciudades; presencial nunca."""
    if job.modality == "remote":
        return True
    if job.modality in ("onsite", "remote_restricted"):
        return False
    loc = norm(f"{job.location} {job.title}")
    # palabra completa: "cali" no debe coincidir con "calidad"
    return any(has_kw(loc, c) for c in cfg.get("accept_hybrid_in", []))


def score_job(job: Job, cfg: dict) -> int:
    title = norm(job.title)
    body = norm(job.description)
    matched: list[str] = []

    stack = 0.0
    for kw, w in cfg.get("stack_keywords", {}).items():
        if has_kw(title, kw):
            stack += w * 1.5
            matched.append(kw)
        elif has_kw(body, kw):
            stack += w
            matched.append(kw)
    stack = min(stack, 50)

    junior = sum(w for kw, w in cfg.get("junior_keywords", {}).items() if has_kw(f"{title} {body}", kw))
    junior = min(junior, 25)

    penalty = 0
    for kw, w in cfg.get("penalty_keywords", {}).items():
        if has_kw(title, kw):
            penalty += w * 1.5
        elif has_kw(body, kw):
            penalty += w * 0.5  # en la descripcion pesa menos (a veces es "deseable")

    generic = 10 if any(g in title for g in GENERIC_TITLE) else 0
    if not any(has_kw(title, w) for w in cfg.get("tech_title_words", TECH_TITLE)):
        penalty += cfg.get("non_tech_title_penalty", 30)

    job.seniority, job.years = detect_seniority(job.title, job.description, job.seniority)
    level_adj = {"Junior": 10, "Mid": -5, "Senior": -20}.get(job.seniority, 0)
    ok_years = cfg.get("comfortable_years", 2)
    if job.years is not None and job.years > ok_years:
        penalty += (job.years - ok_years) * cfg.get("penalty_per_extra_year", 6)
    generic += level_adj

    job.english, job.english_inferred = detect_english(job.title, job.description)
    if job.english:
        mine = norm(cfg.get("my_english", "intermedio"))
        my_idx = next((i for i, l in enumerate(ENGLISH_LEVELS) if norm(l) == mine), 2)
        req_idx = ENGLISH_LEVELS.index(job.english)
        if req_idx > my_idx:
            penalty += (req_idx - my_idx) * cfg.get("english_penalty_per_level", 12)
    modality = {"remote": 15, "hybrid": 8, "onsite": 0, "unknown": 3}.get(job.modality, 0)

    job.matched = matched
    job.cv = suggest_cv(job, cfg)
    job.startup = job.startup or is_startup(job)
    if job.startup:
        generic += cfg.get("startup_bonus", 5)
    return max(0, min(100, round(stack + junior + generic + modality - penalty)))


# ------------------------------------------------------------- persistencia
def db_connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS seen (
        uid TEXT PRIMARY KEY, fingerprint TEXT, source TEXT, title TEXT,
        company TEXT, url TEXT, score INTEGER, first_seen TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_fp ON seen(fingerprint)")
    return con


def is_new(con: sqlite3.Connection, job: Job) -> bool:
    row = con.execute(
        "SELECT 1 FROM seen WHERE uid=? OR fingerprint=?", (job.uid, job.fingerprint)
    ).fetchone()
    return row is None


def mark_seen(con: sqlite3.Connection, job: Job) -> None:
    con.execute(
        "INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?,?,?,?)",
        (job.uid, job.fingerprint, job.source, job.title, job.company, job.url,
         job.score, datetime.now().isoformat(timespec="seconds")),
    )


def append_csv(jobs: list[Job]) -> None:
    new_file = not CSV_PATH.exists()
    with CSV_PATH.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["fecha", "score", "fuente", "titulo", "empresa", "ubicacion",
                        "modalidad", "salario", "match", "url", "estado"])
        for j in jobs:
            w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M"), j.score, j.source, j.title,
                        j.company, j.location, j.modality, j.salary, ", ".join(j.matched),
                        j.url, "pendiente"])


# ---------------------------------------------------------------- alertas
def telegram_send(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning("Faltan TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID en .env")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=15,
        )
        if r.status_code == 429:  # rate limit: espera lo que pida Telegram
            wait = r.json().get("parameters", {}).get("retry_after", 5)
            time.sleep(wait)
            return telegram_send(text)
        r.raise_for_status()
        return True
    except Exception as e:  # noqa: BLE001
        log.error("Telegram fallo: %s", e)
        return False


def format_job(j: Job) -> str:
    e = html.escape
    icon = {"remote": "REMOTO", "hybrid": "HIBRIDO", "onsite": "PRESENCIAL"}.get(j.modality, "?")
    lines = [
        f"<b>[{j.score}] {e(j.title)}</b>",
        f"{e(j.company)} | {e(j.location)} | {icon}",
        f"Fuente: {e(j.source)}" + (f" | {e(j.posted)}" if j.posted else ""),
    ]
    if j.salary:
        lines.append(f"Salario: {e(j.salary)}")
    if j.matched:
        lines.append(f"Match: {e(', '.join(j.matched[:8]))}")
    lines.append(f'<a href="{e(j.url, quote=True)}">Ver oferta</a>')
    return "\n".join(lines)


# --------------------------------------------------------------- pipeline
def load_config() -> dict:
    with open(BASE_DIR / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def collect(cfg: dict) -> list[Job]:
    src = cfg.get("sources", {})
    sess = http_session()
    jobs: list[Job] = []
    if src.get("getonboard"):
        got = fetch_getonboard(cfg, sess); log.info("GetOnBoard: %d", len(got)); jobs += got
    if src.get("computrabajo"):
        got = fetch_computrabajo(cfg, sess); log.info("Computrabajo: %d", len(got)); jobs += got
    js_sites = [s for s in ("linkedin", "indeed") if src.get(s)]
    if js_sites:
        jobs += fetch_jobspy(cfg, js_sites)
    import boards  # bolsas remotas con API publica
    jobs += boards.collect_boards(cfg, sess)
    max_age = cfg.get("max_age_days", 30)
    fresh = [j for j in jobs if age_days(j.posted) <= max_age]
    log.info("Descartadas por antiguedad (> %d dias): %d", max_age, len(jobs) - len(fresh))
    return fresh


def age_days(posted: str) -> int:
    """Dias desde la publicacion; si no se sabe la fecha, 0 (no se descarta)."""
    try:
        return (datetime.now() - datetime.strptime(str(posted)[:10], "%Y-%m-%d")).days
    except ValueError:
        return 0


def run_once(cfg: dict, dry_run: bool = False) -> list[Job]:
    raw = collect(cfg)
    # dedupe dentro de la misma corrida
    uniq: dict[str, Job] = {}
    for j in raw:
        uniq.setdefault(j.fingerprint, j)

    con = db_connect()
    picked: list[Job] = []
    for j in uniq.values():
        if not location_ok(j, cfg):
            continue
        j.score = score_job(j, cfg)
        if j.score >= cfg.get("min_score", 35) and is_new(con, j):
            picked.append(j)
    picked.sort(key=lambda x: x.score, reverse=True)
    log.info("Total %d | unicas %d | nuevas con match %d", len(raw), len(uniq), len(picked))

    for j in picked:
        if dry_run:
            print("\n" + re.sub(r"<[^>]+>", "", format_job(j)) + f"\n{j.url}")
            continue
        if telegram_send(format_job(j)):
            mark_seen(con, j)
            time.sleep(1.1)  # Telegram: ~1 msg/s por chat
    if not dry_run:
        con.commit()
        if picked:
            append_csv(picked)
            telegram_send(f"Resumen: {len(picked)} ofertas nuevas. Registro en ofertas.csv")
    con.close()
    return picked


def _pause(args) -> None:
    """Mantiene abierta la ventana si se abrio con doble clic."""
    if getattr(sys, "frozen", False) and not args.no_pause and sys.stdin and sys.stdin.isatty():
        input("\nPresiona Enter para cerrar...")


def main() -> None:
    load_dotenv(BASE_DIR / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(BASE_DIR / "hunter.log", encoding="utf-8")])
    ap = argparse.ArgumentParser(description="Buscador de empleo con alertas")
    ap.add_argument("--loop", action="store_true", help="repetir cada interval_minutes")
    ap.add_argument("--dry-run", action="store_true", help="imprimir sin enviar ni guardar")
    ap.add_argument("--test-telegram", action="store_true", help="enviar mensaje de prueba")
    ap.add_argument("--no-pause", action="store_true",
                    help="no esperar Enter al final (para el Programador de tareas)")
    args = ap.parse_args()

    if not (BASE_DIR / "config.yaml").exists():
        print(f"[ERROR] No encuentro config.yaml en {BASE_DIR}")
        print("El .exe debe estar en la misma carpeta que config.yaml y .env")
        _pause(args)
        return
    if not args.test_telegram and not (os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")):
        print("[AVISO] No hay .env con TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID.")
        print("Corriendo en modo prueba: las ofertas se muestran aqui y no se envia nada.\n")
        args.dry_run = True

    if args.test_telegram:
        ok = telegram_send("Job Hunter conectado. Las alertas llegaran a este chat.")
        print("OK" if ok else "Fallo, revisa .env y hunter.log")
        _pause(args)
        return

    cfg = load_config()
    if not args.loop:
        try:
            picked = run_once(cfg, args.dry_run)
            print(f"\nListo: {len(picked)} ofertas nuevas con match.")
        except Exception:  # noqa: BLE001
            log.exception("Error en la corrida")
        _pause(args)
        return
    while True:
        try:
            run_once(cfg, args.dry_run)
        except Exception:  # noqa: BLE001
            log.exception("Error en la corrida; reintento en el proximo ciclo")
        mins = cfg.get("interval_minutes", 120)
        log.info("Durmiendo %d min", mins)
        time.sleep(mins * 60)


if __name__ == "__main__":
    main()
