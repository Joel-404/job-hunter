#!/usr/bin/env python3
"""
Busqueda sin ventana para la nube (GitHub Actions).
Escribe docs/jobs.json, que la app web del iPhone (docs/index.html) lee desde GitHub Pages.

Uso local de prueba:  python cloud.py
"""
from __future__ import annotations

import json
import logging
import os
import sys
from collections import Counter
from datetime import datetime, timezone

import hunter as h

OUT = h.BASE_DIR / "docs" / "jobs.json"
DESC_CHARS = 1500  # la app solo muestra un resumen; la oferta completa se abre en su web

FIELDS = ("uid", "source", "title", "company", "location", "url", "modality", "posted", "salary",
          "score", "matched", "seniority", "years", "english", "english_inferred", "description")


def to_record(j: h.Job) -> dict:
    return {"uid": j.uid, "source": j.source, "title": j.title, "company": j.company,
            "location": j.location, "url": j.url, "modality": j.modality, "posted": str(j.posted)[:10],
            "salary": j.salary, "score": j.score, "matched": ", ".join(j.matched),
            "seniority": j.seniority, "years": j.years, "english": j.english,
            "english_inferred": bool(j.english_inferred), "cv": j.cv, "startup": bool(j.startup),
            "description": j.description[:DESC_CHARS]}


def from_record(r: dict) -> h.Job:
    return h.Job(source=r["source"], id=r["uid"].split(":", 1)[-1], title=r["title"],
                  company=r["company"], location=r["location"], url=r["url"],
                  description=r.get("description", ""), modality=r["modality"],
                  posted=r.get("posted", ""), salary=r.get("salary", ""),
                  seniority=r.get("seniority", "") if r["source"] in ("getonboard", "himalayas", "jobicy") else "")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)])
    cfg = h.load_config()
    max_age = cfg.get("max_age_days", 30)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    old: dict[str, dict] = {}
    meta: dict = {}
    if OUT.exists():
        try:
            prev = json.loads(OUT.read_text(encoding="utf-8"))
            old = {r["uid"]: r for r in prev.get("jobs", [])}
            meta = prev.get("meta", {})
        except (ValueError, KeyError):
            old, meta = {}, {}

    # El flujo corre cada hora (GitHub se salta muchas ejecuciones programadas), pero Remotive
    # pide max. 4 consultas al dia: solo se consulta si pasaron 6 horas desde la ultima.
    last_remotive = meta.get("remotive_at", "")
    if last_remotive and _hours_since(last_remotive) < 6:
        cfg.setdefault("sources", {})["remotive"] = False
    else:
        meta["remotive_at"] = now

    # No volver a abrir en Computrabajo las ofertas cuya descripcion ya tenemos.
    known = {u: r.get("description", "") for u, r in old.items() if r.get("description")}
    h._known_descriptions = lambda source: {u: dsc for u, dsc in known.items() if u.startswith(source + ":")}

    raw = h.collect(cfg)
    uniq: dict[str, h.Job] = {}
    for j in raw:
        uniq.setdefault(j.fingerprint, j)

    out: dict[str, dict] = {}
    for j in uniq.values():
        if not h.location_ok(j, cfg):
            continue
        j.score = h.score_job(j, cfg)
        if j.score <= 0:
            continue
        rec = to_record(j)
        rec["first_seen"] = old.get(j.uid, {}).get("first_seen", now)
        rec["last_seen"] = now
        out[j.uid] = rec

    # Lo que no aparecio esta vez (fuente caida o bloqueada) se conserva mientras siga vigente,
    # re-puntuado con la config actual.
    for uid, rec in old.items():
        if uid in out or h.age_days(rec.get("posted", "")) > max_age:
            continue
        j = from_record(rec)
        if not h.location_ok(j, cfg):
            continue
        j.score = h.score_job(j, cfg)
        new_rec = to_record(j)
        new_rec["first_seen"] = rec.get("first_seen", now)
        new_rec["last_seen"] = rec.get("last_seen", now)
        out[uid] = new_rec

    jobs = sorted(out.values(), key=lambda r: (-r["score"], r["first_seen"]))
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({
        "updated": now,
        "count": len(jobs),
        "sources": dict(Counter(r["source"] for r in jobs)),
        "new": sum(1 for u in out if u not in old),
        "meta": meta,
        "jobs": jobs,
    }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    h.log.info("jobs.json: %d ofertas (%d nuevas)", len(jobs), sum(1 for u in out if u not in old))

    # Alertas de Telegram para las nuevas con buen ajuste (si hay secretos configurados)
    if os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID") and old:
        fresh = [r for u, r in out.items() if u not in old and r["score"] >= cfg.get("min_score", 35)]
        for r in sorted(fresh, key=lambda r: -r["score"])[:15]:
            h.telegram_send(h.format_job(_job_for_alert(r)))
    return 0


def _hours_since(iso: str) -> float:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 3600
    except ValueError:
        return 1e9


def _job_for_alert(r: dict) -> h.Job:
    j = from_record(r)
    j.score = r["score"]
    j.matched = [m for m in r.get("matched", "").split(", ") if m]
    return j


if __name__ == "__main__":
    sys.exit(main())
