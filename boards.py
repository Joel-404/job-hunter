"""
Bolsas de empleo remoto con API o feed publico.

Todas piden lo mismo en sus terminos: citar la fuente y enlazar a la oferta
original. La app muestra la fuente en cada oferta y abre siempre la URL original.

  remotive       https://remotive.com/api/remote-jobs   (max. 4 consultas al dia)
  remoteok       https://remoteok.com/api
  jobicy         https://jobicy.com/api/v2/remote-jobs
  himalayas      https://himalayas.app/jobs/api/search
  workingnomads  https://www.workingnomads.com/api/exposed_jobs/
  weworkremotely https://weworkremotely.com/categories/<categoria>.rss
"""
from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

import hunter as h

DEFAULT_OK_GEO = ["worldwide", "anywhere", "global", "latam", "latin america", "america latina",
                  "south america", "sudamerica", "americas", "colombia", "no restriction"]
# "US only", "must reside in the United States", "EU based"...
_RESTRICT = re.compile(
    r"\b(?:us|u\.s\.|usa|united states|canada|uk|europe|eu|emea|apac|india)[\s-]*"
    r"(?:only|based|residents?|citizens?)\b"
    r"|must (?:be )?(?:located|based|reside|live)\s+in\s+(?:the\s+)?(?:us|u\.s\.|usa|united states|canada|uk|europe|eu)\b"
    r"|\b(?:us|u\.s\.) (?:work authorization|citizenship)")

SENIORITY_MAP = {"entry": "Junior", "entry-level": "Junior", "junior": "Junior", "intern": "Junior",
                 "internship": "Junior", "mid": "Mid", "mid-level": "Mid", "midweight": "Mid",
                 "intermediate": "Mid", "senior": "Senior", "lead": "Senior", "manager": "Senior",
                 "director": "Senior", "executive": "Senior", "principal": "Senior", "staff": "Senior"}


def _ok_geo(cfg: dict) -> list[str]:
    extra = cfg.get("remote_countries_ok", []) + cfg.get("remote_regions_ok", [])
    return [h.norm(x) for x in DEFAULT_OK_GEO + extra]


# "Senior Engineer - US Remote", "Backend (Remote, USA)", "Developer (UK)"
_TITLE_RESTRICT = re.compile(
    r"\b(?:us|usa|u\.s\.|uk|eu|canada|europe|emea|india)\b[\s-]*(?:remote|only|based)\b"
    r"|\bremote\b[\s,(-]*(?:us|usa|u\.s\.|uk|eu|canada|europe|emea|india)\b"
    r"|\((?:us|usa|uk|eu|canada)\)")
_GENERIC_GEO = {"remote", "remoto", "work from home", "wfh", "remote job", "fully remote"}


def remote_modality(geo: str, title: str, desc: str, cfg: dict) -> tuple[str, str]:
    """(modalidad, ubicacion). Remoto valido si la zona incluye Colombia/LatAm/mundo y ni el
    titulo ni la descripcion lo limitan a otro pais."""
    g = h.norm(geo or "").strip(" ,.")
    label = f"Remoto: {geo}" if geo else "Remoto (no especifica pais)"
    if _TITLE_RESTRICT.search(h.norm(title)):
        return "remote_restricted", label + " (el titulo lo limita)"
    names_latam = any(x in g for x in ("latam", "latin", "colombia", "south america", "sudamerica"))
    if g and g not in _GENERIC_GEO:
        if not any(x in g for x in _ok_geo(cfg)):
            return "remote_restricted", label
        if names_latam:  # la zona nombra LatAm/Colombia de forma explicita
            return "remote", label
    if _RESTRICT.search(h.norm(desc[:5000])):
        return "remote_restricted", label + " (la descripcion lo limita)"
    return "remote", label


def _seniority(value) -> str:
    vals = value if isinstance(value, list) else [value]
    for v in vals:
        key = h.norm(str(v or ""))
        for k, lvl in SENIORITY_MAP.items():
            if key.startswith(k):
                return lvl
    return ""


def _date(value) -> str:
    """ISO, epoch (s o ms) o RFC 822 -> YYYY-MM-DD."""
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            v = float(value)
            v = v / 1000 if v > 1e11 else v
            return datetime.fromtimestamp(v, tz=timezone.utc).strftime("%Y-%m-%d")
        s = str(value)
        if re.match(r"\d{4}-\d{2}-\d{2}", s):
            return s[:10]
        return parsedate_to_datetime(s).strftime("%Y-%m-%d")
    except (ValueError, TypeError, OverflowError):
        return ""


def _salary(mn, mx, cur="USD") -> str:
    if not mn and not mx:
        return ""
    return f"{cur or 'USD'} {mn or '?'} - {mx or '?'}"


def _job(source, jid, title, company, geo, url, desc, posted, cfg, salary="", seniority="") -> h.Job:
    desc = h.strip_html(desc or "")
    modality, location = remote_modality(geo, title or "", desc, cfg)
    return h.Job(source=source, id=str(jid), title=(title or "").strip(), company=company or "N/D",
                 location=location, url=url or "", description=desc[:6000], modality=modality,
                 posted=_date(posted), salary=salary, seniority=seniority)


def _get_json(sess: requests.Session, url: str, **params):
    r = sess.get(url, params=params or None, timeout=30)
    r.raise_for_status()
    return r.json()


# ------------------------------------------------------------------ fuentes
def fetch_remotive(cfg, sess):
    # Una sola consulta por corrida: toda la categoria de desarrollo (sus terminos piden max. 4/dia)
    d = _get_json(sess, "https://remotive.com/api/remote-jobs", category="software-dev")
    return [_job("remotive", j["id"], j.get("title"), j.get("company_name"),
                 j.get("candidate_required_location"), j.get("url"), j.get("description"),
                 j.get("publication_date"), cfg, salary=j.get("salary") or "")
            for j in d.get("jobs", [])]


def fetch_remoteok(cfg, sess):
    d = _get_json(sess, "https://remoteok.com/api")
    return [_job("remoteok", j.get("id"), j.get("position"), j.get("company"), j.get("location"),
                 j.get("url"), j.get("description"), j.get("date"), cfg,
                 salary=_salary(j.get("salary_min"), j.get("salary_max")))
            for j in d if isinstance(j, dict) and j.get("position")]


def fetch_jobicy(cfg, sess):
    d = _get_json(sess, "https://jobicy.com/api/v2/remote-jobs", count=100)
    return [_job("jobicy", j.get("id"), j.get("jobTitle"), j.get("companyName"), j.get("jobGeo"),
                 j.get("url"), j.get("jobDescription") or j.get("jobExcerpt"), j.get("pubDate"), cfg,
                 seniority=_seniority(j.get("jobLevel")))
            for j in d.get("jobs", [])]


def fetch_himalayas(cfg, sess):
    jobs, seen = [], set()
    for term in cfg["search_terms"]:
        try:
            d = _get_json(sess, "https://himalayas.app/jobs/api/search", q=term)
        except Exception as e:  # noqa: BLE001
            h.log.warning("Himalayas '%s' fallo: %s", term, e)
            continue
        for j in d.get("jobs", []):
            url = j.get("guid") or j.get("applicationLink")
            if url in seen:
                continue
            seen.add(url)
            geo = ", ".join(j.get("locationRestrictions") or []) or "Worldwide"
            jobs.append(_job("himalayas", url, j.get("title"), j.get("companyName"), geo, url,
                             j.get("description") or j.get("excerpt"), j.get("pubDate"), cfg,
                             salary=_salary(j.get("minSalary"), j.get("maxSalary"), j.get("currency")),
                             seniority=_seniority(j.get("seniority"))))
        time.sleep(1)
    return jobs


def fetch_workingnomads(cfg, sess):
    d = _get_json(sess, "https://www.workingnomads.com/api/exposed_jobs/")
    return [_job("workingnomads", j.get("url"), j.get("title"), j.get("company_name"),
                 j.get("location"), j.get("url"), j.get("description"), j.get("pub_date"), cfg)
            for j in d if j.get("category_name") == "Development"]


WWR_FEEDS = ["remote-back-end-programming-jobs", "remote-full-stack-programming-jobs",
             "remote-front-end-programming-jobs"]


def fetch_weworkremotely(cfg, sess):
    jobs = []
    for feed in cfg.get("wwr_feeds", WWR_FEEDS):
        try:
            r = sess.get(f"https://weworkremotely.com/categories/{feed}.rss", timeout=30)
            r.raise_for_status()
            root = ET.fromstring(r.content)
        except Exception as e:  # noqa: BLE001
            h.log.warning("WeWorkRemotely '%s' fallo: %s", feed, e)
            continue
        for it in root.iter("item"):
            raw = it.findtext("title") or ""
            company, _, title = raw.partition(": ")
            link = it.findtext("link") or it.findtext("guid") or ""
            geo = it.findtext("region") or it.findtext("country") or ""
            jobs.append(_job("weworkremotely", link, title or raw, company if title else "N/D", geo,
                             link, it.findtext("description"), it.findtext("pubDate"), cfg))
        time.sleep(1)
    return jobs


# ---------------------------------------------------------------- startups
def _first_line(html_text: str) -> str:
    first = re.split(r"<p>|\n", html_text or "", maxsplit=1)[0]
    return h.strip_html(first).strip()


def fetch_hackernews(cfg, sess):
    """Hilo mensual 'Ask HN: Who is hiring?' (casi todo startups). API publica de Algolia."""
    d = _get_json(sess, "https://hn.algolia.com/api/v1/search_by_date",
                  tags="story,author_whoishiring", hitsPerPage=6)
    story = next((x for x in d.get("hits", []) if "who is hiring" in (x.get("title") or "").lower()), None)
    if not story:
        return []
    item = _get_json(sess, f"https://hn.algolia.com/api/v1/items/{story['objectID']}")
    jobs = []
    for c in item.get("children", []):
        text = c.get("text") or ""
        head = _first_line(text)          # "Empresa | Rol | Lugar | REMOTE | ..."
        if not head or "remote" not in h.norm(head):
            continue                       # solo ofertas que se anuncian remotas
        parts = [p.strip() for p in head.split("|") if p.strip()]
        company = parts[0][:60] if parts else "N/D"
        title = " | ".join(parts[1:3])[:140] if len(parts) > 1 else head[:140]
        geo = next((x for x in parts if "remote" in h.norm(x)), "")
        geo = "" if h.norm(geo).strip() in ("remote", "remote ok", "remote-friendly") else geo
        modality, location = remote_modality(geo, head, h.strip_html(text), cfg)
        jobs.append(h.Job(source="hackernews", id=str(c.get("id")), title=title or head[:140],
                          company=company, location=location if modality == "remote" else head[:120],
                          url=f"https://news.ycombinator.com/item?id={c.get('id')}",
                          description=h.strip_html(text)[:6000], modality=modality,
                          posted=_date(c.get("created_at")), startup=True))
    return jobs


def _rel_date(text: str) -> str:
    """'10 days', '2 months', 'about 1 hour' -> YYYY-MM-DD aproximado."""
    m = re.search(r"(\d+)\s*(minute|hour|day|week|month|year)", text or "")
    if not m:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    n, unit = int(m.group(1)), m.group(2)
    days = {"minute": 0, "hour": 0, "day": n, "week": 7 * n, "month": 30 * n, "year": 365 * n}[unit]
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def fetch_ycombinator(cfg, sess):
    """Empleos remotos de startups de Y Combinator (datos que la pagina publica trae embebidos)."""
    import html as _html
    jobs = []
    for role in cfg.get("yc_roles", ["software-engineer"]):
        r = sess.get(f"https://www.ycombinator.com/jobs/role/{role}/remote", timeout=30)
        r.raise_for_status()
        m = re.search(r'data-page="([^"]+)"', r.text)
        if not m:
            h.log.warning("ycombinator: la pagina cambio de formato")
            continue
        posts = json.loads(_html.unescape(m.group(1))).get("props", {}).get("jobPostings", [])
        for p in posts:
            loc = p.get("location") or ""
            remote_part = next((s.strip() for s in loc.split("/") if "remote" in s.lower()), "")
            visa = (p.get("visa") or "").lower()
            exp = p.get("minExperience") or ""
            ym = re.search(r"(\d+)\+", exp)
            desc = (f"{p.get('companyOneLiner') or ''}. Experiencia minima: {exp}. "
                    f"Skills: {', '.join(p.get('skills') or [])}. Batch YC {p.get('companyBatchName') or ''}.")
            if "only" in visa and ("us" in visa or "citizen" in visa):
                modality, location = "remote_restricted", f"{loc} (visa: {p.get('visa')})"
            elif re.search(r"remote\s*\(", remote_part.lower()):
                modality, location = remote_modality(remote_part, p.get("title") or "", desc, cfg)
                modality = "remote_restricted" if "(" in remote_part else modality
            else:
                modality, location = "remote", f"Remoto ({loc})"
            job = h.Job(source="ycombinator", id=str(p.get("id")), title=p.get("title") or "",
                        company=p.get("companyName") or "N/D", location=location,
                        url="https://www.ycombinator.com" + (p.get("url") or ""), description=desc,
                        modality=modality, posted=_rel_date(p.get("lastActive") or ""),
                        salary=p.get("salaryRange") or "",
                        seniority="Junior" if "new grads" in exp.lower() else "", startup=True)
            job.years = int(ym.group(1)) if ym else (0 if "new grads" in exp.lower() else None)
            jobs.append(job)
        time.sleep(1)
    return jobs


FETCHERS = {
    "remotive": fetch_remotive,
    "remoteok": fetch_remoteok,
    "jobicy": fetch_jobicy,
    "himalayas": fetch_himalayas,
    "workingnomads": fetch_workingnomads,
    "weworkremotely": fetch_weworkremotely,
    "hackernews": fetch_hackernews,
    "ycombinator": fetch_ycombinator,
}


def collect_boards(cfg: dict, sess: requests.Session) -> list[h.Job]:
    src = cfg.get("sources", {})
    out: list[h.Job] = []
    for name, fn in FETCHERS.items():
        if not src.get(name, False):
            continue
        try:
            got = fn(cfg, sess)
            h.log.info("%s: %d", name, len(got))
            out += got
        except Exception as e:  # noqa: BLE001
            h.log.warning("%s fallo: %s", name, e)
    return out
