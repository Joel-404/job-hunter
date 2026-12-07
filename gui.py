#!/usr/bin/env python3
"""
Job Hunter - interfaz grafica.
Ordena las ofertas de mas a menos adecuadas para tu perfil, permite filtrar
por fuente, modalidad, seniority, experiencia e ingles, y llevar el
seguimiento (pendiente / aplicada / entrevista / descartada).
"""
from __future__ import annotations

import logging
import os
import queue
import re
import sqlite3
import sys
import threading
import webbrowser
from datetime import datetime
import tkinter as tk
from tkinter import ttk, messagebox

from dotenv import load_dotenv

import hunter as h

# ------------------------------------------------------------------ estilo
BG = "#111418"
PANEL = "#1A1F26"
CARD = "#222832"
FG = "#E8EAED"
MUTED = "#9AA3AE"
ACCENT = "#D4AF37"
ACCENT_DK = "#A8892B"
TIERS = [  # (score minimo, etiqueta, color de fila, color de texto)
    (70, "Muy adecuada", "#16352A", "#7EE2B8"),
    (50, "Adecuada", "#2F3318", "#E3D774"),
    (35, "Posible", "#3A2A18", "#F0B37E"),
    (0, "Poco adecuada", "#2A2226", "#C9A0A8"),
]
MOD_LABEL = {"remote": "Remoto", "hybrid": "Hibrido", "onsite": "Presencial", "unknown": "Sin dato",
             "remote_restricted": "Remoto otro pais"}
STATUS = ["pendiente", "aplicada", "entrevista", "descartada"]
ENGLISH = h.ENGLISH_LEVELS  # ["No piden", "Basico", "Intermedio", "Avanzado"]

# Opciones de cada filtro: etiqueta -> valor que usa el predicado
OPTIONS = {
    "src": {o: o for o in ["Todas", "getonboard", "computrabajo", "linkedin", "indeed", "remotive",
                           "remoteok", "jobicy", "himalayas", "workingnomads", "weworkremotely",
                           "hackernews", "ycombinator"]},
    "mod": {o: o for o in ["Todas", "Remoto", "Hibrido"]},
    "st": {o: o for o in ["Pendientes", "Todas", "aplicada", "entrevista", "descartada"]},
    "sen": {"Todas": None, "Junior": {"Junior"}, "Junior o Mid": {"Junior", "Mid"},
            "Mid": {"Mid"}, "Senior": {"Senior"}},
    "exp": {"Cualquiera": None, "Sin experiencia": 0, "Hasta 1 ano": 1, "Hasta 2 anos": 2,
            "Hasta 3 anos": 3, "Hasta 5 anos": 5},
    "eng": {"Cualquiera": None, "No piden": 0, "Hasta basico": 1, "Hasta intermedio": 2,
            "Hasta avanzado": 3},
    "cv": {"Todas": None, "JavaScript": "JavaScript", "Java": "Java"},
}
COUNT_RE = re.compile(r"\s\(\d+\)$")


def tier_of(score: int):
    for t in TIERS:
        if score >= t[0]:
            return t
    return TIERS[-1]


def years_label(y, long: bool = False) -> str:
    if y is None:
        return "no indica" if long else "-"
    return f"{y}+ anos" if long else f"{y}+"


def english_label(r: dict, long: bool = False) -> str:
    lvl = r.get("english") or ""
    if not lvl:
        return "no indica" if long else "-"
    if r.get("english_inferred"):
        return f"{lvl} (la oferta esta escrita en ingles)" if long else f"{lvl}*"
    return lvl


def make_pred(key: str, v, unk: bool):
    """Predicado de un filtro. unk = incluir ofertas que no indican el dato."""
    if key == "src":
        return lambda r: v == "Todas" or r["source"] == v
    if key == "mod":
        return lambda r: v == "Todas" or MOD_LABEL.get(r["modality"]) == v
    if key == "st":
        return lambda r: v == "Todas" or (r["status"] == "pendiente" if v == "Pendientes"
                                          else r["status"] == v)
    if key == "sen":
        return lambda r: v is None or (r["seniority"] in v if r.get("seniority") else unk)
    if key == "cv":
        # compara la primera palabra: "Java" no debe incluir "JavaScript"
        return lambda r: v is None or (r.get("cv") or "").split(" ")[0] == v
    if key == "exp":
        return lambda r: v is None or (r["years"] <= v if r.get("years") is not None else unk)
    return lambda r: v is None or (ENGLISH.index(r["english"]) <= v if r.get("english") else unk)


# --------------------------------------------------------------- datos
COLUMNS = {
    "uid": "TEXT PRIMARY KEY", "fingerprint": "TEXT", "source": "TEXT", "title": "TEXT",
    "company": "TEXT", "location": "TEXT", "url": "TEXT", "modality": "TEXT", "posted": "TEXT",
    "salary": "TEXT", "score": "INTEGER", "matched": "TEXT", "description": "TEXT",
    "status": "TEXT DEFAULT 'pendiente'", "first_seen": "TEXT", "last_seen": "TEXT",
    "seniority": "TEXT DEFAULT ''", "years": "INTEGER", "english": "TEXT DEFAULT ''",
    "english_inferred": "INTEGER DEFAULT 0", "cv": "TEXT DEFAULT ''",
}


class Store:
    def __init__(self) -> None:
        self.con = sqlite3.connect(h.DB_PATH, check_same_thread=False)
        self.lock = threading.Lock()
        cols = ", ".join(f"{k} {v}" for k, v in COLUMNS.items())
        self.con.execute(f"CREATE TABLE IF NOT EXISTS ofertas ({cols})")
        existing = {r[1] for r in self.con.execute("PRAGMA table_info(ofertas)")}
        for k, v in COLUMNS.items():
            if k not in existing:
                self.con.execute(f"ALTER TABLE ofertas ADD COLUMN {k} {v}")
        self.con.execute("CREATE INDEX IF NOT EXISTS idx_of_fp ON ofertas(fingerprint)")
        ver = self.con.execute("PRAGMA user_version").fetchone()[0]
        if ver < 2:  # URLs relativas de Computrabajo y modalidad mal detectada
            self.con.execute("UPDATE ofertas SET url='https://co.computrabajo.com' || url "
                             "WHERE url LIKE '/%'")
            self.con.execute("DELETE FROM ofertas WHERE status='pendiente'")
        if ver < 4:
            self.con.execute("PRAGMA user_version = 4")
        self.con.commit()

    def upsert(self, j: h.Job) -> bool:
        """Guarda la oferta; devuelve True si es nueva."""
        now = datetime.now().isoformat(timespec="seconds")
        with self.lock:
            row = self.con.execute("SELECT uid FROM ofertas WHERE uid=? OR fingerprint=?",
                                   (j.uid, j.fingerprint)).fetchone()
            if row:
                self.con.execute(
                    "UPDATE ofertas SET score=?, matched=?, last_seen=?, seniority=?, years=?, "
                    "english=?, english_inferred=?, modality=?, cv=?, "
                    "description=CASE WHEN ? != '' THEN ? ELSE description END, "
                    "salary=CASE WHEN ? != '' THEN ? ELSE salary END, "
                    "company=CASE WHEN company IN ('N/D', '') THEN ? ELSE company END WHERE uid=?",
                    (j.score, ", ".join(j.matched), now, j.seniority, j.years, j.english,
                     int(j.english_inferred), j.modality, j.cv, j.description, j.description[:6000],
                     j.salary, j.salary, j.company, row[0]))
                return False
            self.con.execute(
                "INSERT INTO ofertas (uid, fingerprint, source, title, company, location, url, "
                "modality, posted, salary, score, matched, description, status, first_seen, "
                "last_seen, seniority, years, english, english_inferred, cv) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (j.uid, j.fingerprint, j.source, j.title, j.company, j.location, j.url,
                 j.modality, j.posted, j.salary, j.score, ", ".join(j.matched),
                 j.description[:6000], "pendiente", now, now, j.seniority, j.years,
                 j.english, int(j.english_inferred), j.cv))
            return True

    def rescore(self, cfg: dict) -> None:
        """Recalcula ajuste, seniority, experiencia e ingles con la config actual."""
        with self.lock:
            rows = self.con.execute("SELECT uid, source, title, company, location, url, description, "
                                    "modality, seniority FROM ofertas").fetchall()
            for uid, src, title, comp, loc, url, desc, mod, sen in rows:
                if src == "computrabajo" and desc:
                    mod = h.ct_modality_from_detail(desc) or mod
                j = h.Job(source=src, id=uid, title=title or "", company=comp or "",
                          location=loc or "", url=url or "", description=desc or "",
                          modality=mod or "unknown",
                          seniority=(sen or "") if src == "getonboard" else "")
                score = h.score_job(j, cfg)
                self.con.execute(
                    "UPDATE ofertas SET score=?, matched=?, seniority=?, years=?, english=?, "
                    "english_inferred=?, modality=?, cv=? WHERE uid=?",
                    (score, ", ".join(j.matched), j.seniority, j.years, j.english,
                     int(j.english_inferred), j.modality, j.cv, uid))
            self.con.commit()

    def commit(self) -> None:
        with self.lock:
            self.con.commit()

    def all(self) -> list[dict]:
        with self.lock:
            cur = self.con.execute("SELECT * FROM ofertas ORDER BY score DESC, first_seen DESC")
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def set_status(self, uid: str, status: str) -> None:
        with self.lock:
            self.con.execute("UPDATE ofertas SET status=? WHERE uid=?", (status, uid))
            self.con.commit()


# -------------------------------------------------------- logging -> GUI
class QueueHandler(logging.Handler):
    def __init__(self, q: queue.Queue) -> None:
        super().__init__(level=logging.INFO)
        self.q = q

    def emit(self, record: logging.LogRecord) -> None:
        self.q.put(("log", record.getMessage()))


# ------------------------------------------------------------------- app
class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Job Hunter")
        self.geometry("1400x900")
        self.minsize(1100, 650)
        self.configure(bg=BG)
        self.q: queue.Queue = queue.Queue()
        self.store = Store()
        self.rows: list[dict] = []
        self.by_iid: dict[str, dict] = {}
        self.sort_col, self.sort_rev = "score", True
        self.searching = False
        self._updating = False
        self.combos: dict[str, tuple[ttk.Combobox, tk.StringVar]] = {}
        self.ok = False
        try:
            self.cfg = h.load_config()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Job Hunter", f"No pude leer config.yaml en\n{h.BASE_DIR}\n\n{e}")
            self.destroy()
            return
        self.ok = True
        self.store.rescore(self.cfg)
        self._style()
        self._build()
        self.reload()
        if not any(r["status"] == "pendiente" for r in self.rows):
            self.after(600, self.start_search)
        self.after(150, self._poll)

    # ............................................................. estilo
    def _style(self) -> None:
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=CARD,
                     font=("Segoe UI", 10), bordercolor=PANEL)
        st.configure("Panel.TFrame", background=PANEL)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Panel.TLabel", background=PANEL, foreground=FG)
        st.configure("Muted.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        st.configure("Title.TLabel", background=BG, foreground=ACCENT, font=("Segoe UI Semibold", 20))
        st.configure("Sub.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 10))
        st.configure("DTitle.TLabel", background=PANEL, foreground=FG, font=("Segoe UI Semibold", 14))
        st.configure("Accent.TButton", background=ACCENT, foreground="#111", borderwidth=0,
                     font=("Segoe UI Semibold", 10), padding=(16, 8))
        st.map("Accent.TButton", background=[("disabled", "#555"), ("active", ACCENT_DK)])
        st.configure("TButton", background=CARD, foreground=FG, borderwidth=0, padding=(12, 6))
        st.map("TButton", background=[("active", "#2E3642")])
        st.configure("TCheckbutton", background=BG, foreground=FG)
        st.map("TCheckbutton", background=[("active", BG)])
        st.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=FG,
                     arrowcolor=ACCENT)
        st.map("TCombobox", fieldbackground=[("readonly", CARD)], foreground=[("readonly", FG)],
               selectbackground=[("readonly", CARD)], selectforeground=[("readonly", FG)],
               background=[("readonly", CARD)])
        st.configure("TEntry", fieldbackground=CARD, foreground=FG, insertcolor=FG)
        st.configure("TSpinbox", fieldbackground=CARD, foreground=FG, arrowcolor=ACCENT,
                     background=CARD)
        self.option_add("*TCombobox*Listbox.background", CARD)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                     rowheight=30, borderwidth=0, font=("Segoe UI", 10))
        st.configure("Treeview.Heading", background=CARD, foreground=ACCENT,
                     font=("Segoe UI Semibold", 10), borderwidth=0, padding=6)
        st.map("Treeview", background=[("selected", "#3B4A63")], foreground=[("selected", "#fff")])
        st.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=CARD, borderwidth=0)

    # ............................................................ layout
    def _build(self) -> None:
        top = ttk.Frame(self, padding=(20, 16, 20, 8))
        top.pack(fill="x")
        left = ttk.Frame(top)
        left.pack(side="left")
        ttk.Label(left, text="Job Hunter", style="Title.TLabel").pack(anchor="w")
        self.lbl_stats = ttk.Label(left, text="", style="Sub.TLabel")
        self.lbl_stats.pack(anchor="w")

        right = ttk.Frame(top)
        right.pack(side="right")
        self.var_tg = tk.BooleanVar(value=bool(os.getenv("TELEGRAM_BOT_TOKEN")))
        ttk.Checkbutton(right, text="Avisar por Telegram", variable=self.var_tg).pack(side="left", padx=12)
        self.btn_search = ttk.Button(right, text="Buscar ofertas ahora", style="Accent.TButton",
                                     command=self.start_search)
        self.btn_search.pack(side="left")

        prog = ttk.Frame(self, padding=(20, 0, 20, 6))
        prog.pack(fill="x")
        self.pbar = ttk.Progressbar(prog, mode="indeterminate", length=200)
        self.lbl_status = ttk.Label(prog, text="Listo.", style="Sub.TLabel")
        self.lbl_status.pack(side="left")

        # Fila 1 de filtros
        flt = ttk.Frame(self, padding=(20, 4, 20, 6))
        flt.pack(fill="x")
        self.var_text = tk.StringVar()
        self.var_min = tk.IntVar(value=int(self.cfg.get("min_score", 35)))
        ttk.Label(flt, text="Buscar").pack(side="left")
        ttk.Entry(flt, textvariable=self.var_text, width=22).pack(side="left", padx=(6, 14))
        self._combo(flt, "src", "Fuente", 17)
        self._combo(flt, "mod", "Modalidad", 13)
        self._combo(flt, "st", "Estado", 15)
        ttk.Label(flt, text="Ajuste minimo").pack(side="left")
        sp = ttk.Spinbox(flt, from_=0, to=100, increment=5, width=5, textvariable=self.var_min,
                         command=self.refresh)
        sp.pack(side="left", padx=6)
        sp.bind("<KeyRelease>", lambda _e: self.refresh())
        self.var_text.trace_add("write", lambda *_: self.refresh())
        leg = ttk.Frame(flt)
        leg.pack(side="right")
        for _, name, bg, fg in TIERS:
            tk.Label(leg, text=f" {name} ", bg=bg, fg=fg, font=("Segoe UI", 9)).pack(side="left", padx=2)

        # Fila 2 de filtros
        flt2 = ttk.Frame(self, padding=(20, 0, 20, 10))
        flt2.pack(fill="x")
        self._combo(flt2, "sen", "Seniority", 16)
        self._combo(flt2, "exp", "Experiencia pedida", 18)
        self._combo(flt2, "eng", "Ingles pedido", 20)
        self._combo(flt2, "cv", "CV sugerida", 15)
        self.var_unknown = tk.BooleanVar(value=True)
        ttk.Checkbutton(flt2, text="Incluir ofertas que no indican el dato",
                        variable=self.var_unknown, command=self.refresh).pack(side="left", padx=(4, 14))
        ttk.Button(flt2, text="Limpiar filtros", command=self.clear_filters).pack(side="right")

        # Tabla + detalle
        body = ttk.PanedWindow(self, orient="vertical")
        body.pack(fill="both", expand=True, padx=20, pady=(0, 16))
        tbl = ttk.Frame(body, style="Panel.TFrame")
        cols = ("score", "tier", "title", "company", "seniority", "years", "english", "cv",
                "modality", "source", "posted", "status")
        heads = {"score": "Ajuste", "tier": "Encaje", "title": "Oferta", "company": "Empresa",
                 "seniority": "Seniority", "years": "Exp.", "english": "Ingles", "cv": "CV",
                 "modality": "Modalidad", "source": "Fuente", "posted": "Publicada", "status": "Estado"}
        widths = {"score": 58, "tier": 100, "title": 300, "company": 150, "seniority": 78,
                  "years": 50, "english": 92, "cv": 105, "modality": 85, "source": 98, "posted": 90,
                  "status": 82}
        self.tree = ttk.Treeview(tbl, columns=cols, show="headings", selectmode="browse")
        for c in cols:
            self.tree.heading(c, text=heads[c], command=lambda c=c: self.sort_by(c))
            self.tree.column(c, width=widths[c], anchor="w" if c in ("title", "company") else "center",
                             stretch=c in ("title", "company"))
        for _, name, bg, fg in TIERS:
            self.tree.tag_configure(name, background=bg, foreground=fg)
        self.tree.tag_configure("faded", foreground="#6B7280")
        self.tree.tag_configure("empty", foreground=MUTED)
        vs = ttk.Scrollbar(tbl, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_detail())
        self.tree.bind("<Double-1>", lambda _e: self.open_url())
        body.add(tbl, weight=3)

        det = ttk.Frame(body, style="Panel.TFrame", padding=16)
        self.d_title = ttk.Label(det, text="Selecciona una oferta", style="DTitle.TLabel", wraplength=1200)
        self.d_title.pack(anchor="w")
        self.d_meta = ttk.Label(det, text="", style="Muted.TLabel", wraplength=1300)
        self.d_meta.pack(anchor="w", pady=(2, 8))
        self.d_match = tk.Text(det, height=1, bg=PANEL, fg=ACCENT, bd=0, font=("Segoe UI", 10),
                               wrap="word", highlightthickness=0)
        self.d_match.pack(fill="x")
        self.d_desc = tk.Text(det, height=4, bg=CARD, fg=FG, bd=0, font=("Segoe UI", 10),
                              wrap="word", padx=10, pady=8, highlightthickness=0)
        self.d_desc.pack(fill="both", expand=True, pady=8)
        btns = ttk.Frame(det, style="Panel.TFrame")
        btns.pack(fill="x")
        ttk.Button(btns, text="Abrir oferta", style="Accent.TButton", command=self.open_url).pack(side="left")
        for st in STATUS:
            ttk.Button(btns, text=st.capitalize(), command=lambda s=st: self.mark(s)).pack(side="left", padx=(8, 0))
        ttk.Label(btns, text="Doble clic abre la oferta.   * = ingles deducido: la oferta esta escrita en ingles",
                  style="Muted.TLabel").pack(side="right")
        body.add(det, weight=2)

    def _combo(self, parent, key: str, label: str, width: int) -> None:
        ttk.Label(parent, text=label).pack(side="left")
        opts = list(OPTIONS[key])
        var = tk.StringVar(value=opts[0])
        cb = ttk.Combobox(parent, textvariable=var, values=opts, state="readonly", width=width)
        cb.pack(side="left", padx=(6, 14))
        var.trace_add("write", lambda *_: None if self._updating else self.refresh())
        self.combos[key] = (cb, var)

    def choice(self, key: str) -> str:
        return COUNT_RE.sub("", self.combos[key][1].get())

    def clear_filters(self) -> None:
        self._updating = True
        for key, (_cb, var) in self.combos.items():
            var.set(list(OPTIONS[key])[0])
        self.var_text.set("")
        self.var_min.set(0)
        self.var_unknown.set(True)
        self._updating = False
        self.refresh()

    # ............................................................ filtros
    def _preds(self) -> dict:
        txt = h.norm(self.var_text.get())
        try:
            mn = int(self.var_min.get())
        except (tk.TclError, ValueError):
            mn = 0
        unk = self.var_unknown.get()
        max_age = self.cfg.get("max_age_days", 30)
        preds = {
            "base": lambda r: r["score"] >= mn
            and (r["status"] != "pendiente" or self._loc_ok(r))
            and not (r["status"] == "pendiente" and h.age_days(r["posted"] or "") > max_age)
            and (not txt or txt in h.norm(f"{r['title']} {r['company']} {r['matched']}")),
        }
        for key in OPTIONS:
            preds[key] = make_pred(key, OPTIONS[key].get(self.choice(key)), unk)
        return preds

    def _loc_ok(self, r: dict) -> bool:
        """Misma regla de modalidad/ciudad que la busqueda (remoto, o hibrido en tus ciudades)."""
        return h.location_ok(h.Job(source=r["source"], id=r["uid"], title=r["title"] or "",
                                   company="", location=r["location"] or "", url="",
                                   modality=r["modality"] or "unknown"), self.cfg)

    def _option_counts(self, preds: dict) -> None:
        """Pone en cada opcion cuantas ofertas hay, con los demas filtros aplicados,
        para que nunca elijas a ciegas una combinacion vacia."""
        unk = self.var_unknown.get()
        self._updating = True
        for key, (cb, var) in self.combos.items():
            others = [p for k, p in preds.items() if k != key]
            pool = [r for r in self.rows if all(p(r) for p in others)]
            opts = list(OPTIONS[key])
            labels = []
            for o in opts:
                test = make_pred(key, OPTIONS[key][o], unk)
                labels.append(f"{o} ({sum(1 for r in pool if test(r))})")
            cb["values"] = labels
            cur = COUNT_RE.sub("", var.get())
            var.set(labels[opts.index(cur)] if cur in opts else labels[0])
        self._updating = False

    # ............................................................ datos
    def reload(self) -> None:
        self.rows = self.store.all()
        self.refresh()

    def filtered(self) -> list[dict]:
        preds = self._preds()
        out = [r for r in self.rows if all(p(r) for p in preds.values())]
        key = {"tier": "score"}.get(self.sort_col, self.sort_col)

        def sk(r):
            v = r.get(key)
            if key in ("score", "years"):
                return v if v is not None else -1
            return str(v or "")

        out.sort(key=sk, reverse=self.sort_rev)
        self._option_counts(preds)
        return out

    def refresh(self) -> None:
        if self._updating or not hasattr(self, "tree"):
            return
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self.by_iid.clear()
        rows = self.filtered()
        for r in rows:
            tier = tier_of(r["score"])
            tags = (tier[1],) if r["status"] in ("pendiente", "entrevista") else ("faded",)
            iid = self.tree.insert("", "end", values=(
                r["score"], tier[1], r["title"], r["company"], r.get("seniority") or "Sin dato",
                years_label(r.get("years")), english_label(r), r.get("cv") or "-",
                MOD_LABEL.get(r["modality"], "?"),
                r["source"], (r["posted"] or "")[:16], r["status"]), tags=tags)
            self.by_iid[iid] = r
        if not rows:
            self.tree.insert("", "end", values=(
                "", "", "Ninguna oferta cumple estos filtros. Mira los numeros entre parentesis "
                "de cada filtro o pulsa Limpiar filtros.", "", "", "", "", "", "", "", "", ""),
                tags=("empty",))
        top = sum(1 for r in self.rows if r["score"] >= 70 and r["status"] == "pendiente")
        pend = sum(1 for r in self.rows if r["status"] == "pendiente")
        apl = sum(1 for r in self.rows if r["status"] in ("aplicada", "entrevista"))
        self.lbl_stats.config(text=f"{len(rows)} ofertas en vista   |   {top} muy adecuadas pendientes"
                                   f"   |   {pend} pendientes   |   {apl} aplicadas o en entrevista")
        if sel and sel[0] in self.by_iid:
            self.tree.selection_set(sel)

    def sort_by(self, col: str) -> None:
        self.sort_rev = not self.sort_rev if self.sort_col == col else col in ("score", "tier", "posted")
        self.sort_col = col
        self.refresh()

    def current(self) -> dict | None:
        sel = self.tree.selection()
        return self.by_iid.get(sel[0]) if sel else None

    def show_detail(self) -> None:
        r = self.current()
        if not r:
            return
        tier = tier_of(r["score"])
        self.d_title.config(text=r["title"])
        meta = [f"Ajuste {r['score']}/100 ({tier[1]})", r["company"], r["location"],
                MOD_LABEL.get(r["modality"], "?"), r["source"],
                f"Seniority: {r.get('seniority') or 'no indica'}",
                f"Experiencia: {years_label(r.get('years'), long=True)}",
                f"Ingles: {english_label(r, long=True)}",
                f"Enviar CV: {r.get('cv') or 'cualquiera'}"]
        if r["salary"]:
            meta.append(r["salary"])
        if r["posted"]:
            meta.append(f"Publicada: {r['posted'][:16]}")
        self.d_meta.config(text="   |   ".join(m for m in meta if m))
        for w, val in ((self.d_match, "Coincide con tu perfil: " + (r["matched"] or "solo por titulo")),
                       (self.d_desc, r["description"] or "No se pudo leer la descripcion. "
                                                         "Abre la oferta para verla.")):
            w.config(state="normal")
            w.delete("1.0", "end")
            w.insert("1.0", val)
            w.config(state="disabled")

    def open_url(self) -> None:
        r = self.current()
        if r and r["url"]:
            webbrowser.open(r["url"])

    def mark(self, status: str) -> None:
        r = self.current()
        if not r:
            return
        self.store.set_status(r["uid"], status)
        r["status"] = status
        self.refresh()

    # .......................................................... busqueda
    def start_search(self) -> None:
        if self.searching:
            return
        self.searching = True
        self.btn_search.config(state="disabled", text="Buscando...")
        self.pbar.pack(side="right")
        self.pbar.start(12)
        threading.Thread(target=self._search_worker, args=(self.var_tg.get(),), daemon=True).start()

    def _search_worker(self, telegram: bool) -> None:
        try:
            self.cfg = h.load_config()
            raw = h.collect(self.cfg)
            uniq: dict[str, h.Job] = {}
            for j in raw:
                uniq.setdefault(j.fingerprint, j)
            new: list[h.Job] = []
            for j in uniq.values():
                if not h.location_ok(j, self.cfg):
                    continue
                j.score = h.score_job(j, self.cfg)
                if j.score <= 0:
                    continue
                if self.store.upsert(j):
                    new.append(j)
            self.store.commit()
            new.sort(key=lambda x: x.score, reverse=True)
            sent = 0
            if telegram and os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
                con = h.db_connect()
                for j in new:
                    if j.score >= self.cfg.get("min_score", 35) and h.is_new(con, j):
                        self.q.put(("log", f"Enviando a Telegram: {j.title[:50]}"))
                        if h.telegram_send(h.format_job(j)):
                            h.mark_seen(con, j)
                            sent += 1
                con.commit()
                con.close()
            good = sum(1 for j in new if j.score >= self.cfg.get("min_score", 35))
            self.q.put(("done", f"Busqueda terminada: {len(raw)} revisadas, {len(new)} nuevas, "
                                f"{good} con buen ajuste" + (f", {sent} enviadas a Telegram" if sent else "")))
        except Exception as e:  # noqa: BLE001
            logging.getLogger("hunter").exception("Error en la busqueda")
            self.q.put(("done", f"Error: {e}. Revisa hunter.log"))

    def _poll(self) -> None:
        try:
            while True:
                kind, msg = self.q.get_nowait()
                self.lbl_status.config(text=msg)
                if kind == "done":
                    self.searching = False
                    self.pbar.stop()
                    self.pbar.pack_forget()
                    self.btn_search.config(state="normal", text="Buscar ofertas ahora")
                    self.store.rescore(self.cfg)
                    self.reload()
        except queue.Empty:
            pass
        self.after(150, self._poll)


def main() -> None:
    load_dotenv(h.BASE_DIR / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(h.BASE_DIR / "hunter.log", encoding="utf-8")])
    app = App()
    if not app.ok:
        return
    logging.getLogger("hunter").addHandler(QueueHandler(app.q))
    app.mainloop()


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    main()
