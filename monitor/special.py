"""Búsqueda especial: un viaje puntual para un grupo que puede viajar repartido en varias reservas.

Para cada par de fechas permitido (ida x vuelta) se consulta el precio de ida y vuelta para grupos de 1, 2, 3 y 4
personas, y se arma el costo de cada forma de repartir al grupo (p. ej. 1+3, 2+2, 1+1+2, 4). Cada grupo puede ir en
vuelos distintos (otro horario u otra aerolínea), pero todos con las mismas fechas. Se configura en
config.yaml > special_search y se corre con `python -m monitor --special`. No toca el monitoreo regular.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

from .alerts.channels import Notifier
from .alerts.format import AR_TZ, airline_names, ar_time, booking_lines, fdate, money, Candidate
from .config import Config
from .sources.base import STATUS_NO_RESULTS, STATUS_OK, PriceSource, Quote, SearchQuery
from .storage import Store, iso

log = logging.getLogger(__name__)

SPECIAL_SLOT = "special"
SPECIAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS special_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    ts_utc TEXT NOT NULL,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    depart_date TEXT NOT NULL,
    return_date TEXT NOT NULL,
    adults INTEGER NOT NULL,
    status TEXT NOT NULL,                -- ok | no_results | error
    price_total REAL,
    currency TEXT,
    stops INTEGER,
    airlines TEXT,
    depart_airport TEXT,
    return_airport TEXT,
    source_ref TEXT,
    booking_url TEXT
);
"""


@dataclass
class GroupQuote:
    depart: dt.date
    ret: dt.date
    adults: int
    quote: Quote
    links: list = field(default_factory=list)


@dataclass
class Combo:
    depart: dt.date
    ret: dt.date
    split: tuple[int, ...]
    groups: list[GroupQuote]

    @property
    def total(self) -> float:
        return sum(g.quote.price_total for g in self.groups)

    @property
    def people(self) -> int:
        return sum(self.split)


def split_text(split: tuple[int, ...]) -> str:
    return "+".join(str(n) for n in split)


def run_special(cfg: Config, store: Store, source: PriceSource, notifier: Notifier, *,
                clock: Callable[[], dt.datetime], dry_run: bool = False, usage: Optional[Store] = None) -> int:
    sp = cfg.special_search
    usage = usage or store
    store.conn.executescript(SPECIAL_SCHEMA)
    now = clock()
    pairs = [(d, r) for d in sp.depart_dates for r in sp.return_dates if r > d and (r - d).days >= sp.min_days]
    sizes = sorted({n for split in sp.splits for n in split if n > 0})
    queries = [(d, r, n) for d, r in pairs for n in sizes]
    if dry_run:
        queries = queries[: cfg.budget.dry_run_max_queries]
    log.info("Búsqueda especial %s<->%s: %d pares de fechas x grupos de %s = %d consultas", sp.origin,
             sp.destination, len(pairs), sizes, len(queries))
    limit = cfg.budget.max_requests_per_month
    used = usage.month_requests(now)
    if used + len(queries) > limit:
        log.warning("La búsqueda especial superaría el tope mensual (%d + %d > %d): no se corre.", used,
                    len(queries), limit)
        notifier.send("Búsqueda especial salteada por presupuesto",
                      f"Necesitaba {len(queries)} requests y el mes va en {used} de {limit}.")
        return 0

    previous = _previous_prices(store)
    run_id = store.start_run(now, "special", SPECIAL_SLOT)
    usage_run_id = run_id if usage is store else usage.start_run(now, "dry_run")
    s = cfg.search
    found: dict[tuple[dt.date, dt.date, int], GroupQuote] = {}
    errors = billable = 0
    for d, r, n in queries:
        q = SearchQuery(sp.origin, sp.destination, d, r, n, sp.max_stops, s.cabin_class, s.market, s.currency,
                        tuple(s.airlines_exclude), tuple(s.airports_exclude))
        out = source.search_round_trip(q)
        billable += int(out.billable)
        usage.record_request(usage_run_id, clock(), source.name, "fares", out.status, out.billable, out.http_status,
                             out.attempts, out.error, sp.origin, sp.destination, d, r)
        usage.commit()
        quote = out.quote if out.status == STATUS_OK else None
        store.conn.execute(
            """INSERT INTO special_quotes (run_id, ts_utc, origin, destination, depart_date, return_date, adults,
                   status, price_total, currency, stops, airlines, depart_airport, return_airport, source_ref)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, iso(clock()), sp.origin, sp.destination, d.isoformat(), r.isoformat(), n, out.status,
             quote.price_total if quote else None, quote.currency if quote else None, quote.stops if quote else None,
             ",".join(quote.airlines) if quote else None, quote.depart_airport if quote else None,
             quote.return_airport if quote else None, quote.source_ref if quote else None))
        if not dry_run:
            store.commit()
        if quote:
            found[(d, r, n)] = GroupQuote(d, r, n, quote)
            log.info("%s/%s x%d: USD %.0f total (%s, %d escala/s)", d, r, n, quote.price_total,
                     ",".join(quote.airlines), quote.stops)
        elif out.status == STATUS_NO_RESULTS:
            log.info("%s/%s x%d: sin resultados", d, r, n)
        else:
            errors += 1
            log.warning("%s/%s x%d: error (%s)", d, r, n, out.error)
        if out.fatal:
            log.error("Error fatal de la fuente: se cortan las consultas")
            break

    combos = build_combos(pairs, sp.splits, found)
    best = combos[: sp.top_n]
    if not dry_run and cfg.alerts.booking_links:
        billable += _fetch_links(source, usage, usage_run_id, clock, best[: sp.links_for_top], cfg)
    subject, body, short = special_report(cfg, now, combos, found, pairs, sizes, previous, errors)
    notifier.send(subject, body, only={"email"})
    notifier.send("", short, only={"telegram"})
    status = "ok" if not errors else "partial"
    store.finish_run(run_id, clock(), status, planned_queries=len(queries), executed_queries=len(queries),
                     billable_requests=billable, alerts_sent=len(best), notes="búsqueda especial")
    if usage is not store:
        usage.finish_run(usage_run_id, clock(), "dry_run", executed_queries=len(queries), billable_requests=billable)
    usage.commit()
    if not dry_run:
        store.commit()
    log.info("Búsqueda especial terminada: %d consultas, %d combinaciones con precio, mejor %s", len(queries),
             len(combos), f"USD {combos[0].total:.0f}" if combos else "sin precio")
    return 0


def build_combos(pairs, splits, found) -> list[Combo]:
    """Todas las formas de repartir al grupo, para cada par de fechas con precio para cada grupo. Del más barato
    al más caro (a igual total, menos reservas primero)."""
    combos = []
    for d, r in pairs:
        for split in splits:
            split = tuple(n for n in split if n > 0)
            groups = [found.get((d, r, n)) for n in split]
            if all(groups):
                combos.append(Combo(d, r, split, groups))
    combos.sort(key=lambda c: (round(c.total, 2), len(c.split), c.depart, c.ret))
    return combos


def _fetch_links(source, usage, usage_run_id, clock, combos, cfg) -> int:
    billable = 0
    seen: dict[str, list] = {}
    for c in combos:
        for g in c.groups:
            ref = g.quote.source_ref
            if not ref:
                continue
            if ref not in seen:
                out = source.booking_link(ref)
                billable += int(out.billable)
                usage.record_request(usage_run_id, clock(), source.name, "booking_link",
                                     "ok" if out.ok else "error", out.billable, out.http_status, out.attempts,
                                     out.error, cfg.special_search.origin, cfg.special_search.destination,
                                     g.depart, g.ret)
                seen[ref] = out.links if out.ok else []
            g.links = seen[ref]
    return billable


def _previous_prices(store: Store) -> dict:
    """Precios de la búsqueda especial anterior: (ida, vuelta, personas) -> total."""
    row = store.conn.execute("SELECT MAX(run_id) FROM special_quotes").fetchone()
    if not row or row[0] is None:
        return {}
    rows = store.conn.execute(
        "SELECT depart_date, return_date, adults, price_total FROM special_quotes WHERE run_id = ? AND status = 'ok'",
        (row[0],)).fetchall()
    return {(dt.date.fromisoformat(a), dt.date.fromisoformat(b), n): p for a, b, n, p in rows}


def _vs_previous(c: Combo, previous: dict) -> str:
    before = [previous.get((c.depart, c.ret, n)) for n in c.split]
    if not previous or not all(before):
        return ""
    diff = c.total - sum(before)
    if abs(diff) < 1:
        return " · igual que la búsqueda anterior"
    return f" · {'subió' if diff > 0 else 'bajó'} {money(abs(diff))} vs. la búsqueda anterior"


def special_report(cfg: Config, now: dt.datetime, combos: list[Combo], found: dict, pairs, sizes, previous,
                   errors: int) -> tuple[str, str, str]:
    sp = cfg.special_search
    people = max((sum(s) for s in sp.splits), default=0)
    head = f"{sp.origin} <-> {sp.destination}"
    if combos:
        b = combos[0]
        subject = (f"Búsqueda especial {head} - mejor: {money(b.total)} total {people} personas "
                   f"({split_text(b.split)}, ida {b.depart:%d/%m} vuelta {b.ret:%d/%m})")
    else:
        subject = f"Búsqueda especial {head} - sin combinaciones con precio"
    lines = [
        f"Búsqueda del {ar_time(now)}",
        f"Ida: {', '.join(f'{d:%d/%m}' for d in sp.depart_dates)} · vuelta: "
        f"{', '.join(f'{d:%d/%m}' for d in sp.return_dates)} · mínimo {sp.min_days} días · repartos: "
        f"{', '.join(split_text(tuple(x for x in s if x)) for s in sp.splits)} · máximo {sp.max_stops} escala/s",
        "Cada grupo es una reserva aparte: puede ir en otro vuelo u horario, con las mismas fechas. Precios en USD "
        "con impuestos, total de cada reserva.",
        "",
        f"Mejores {min(sp.top_n, len(combos))} combinaciones:",
    ]
    for i, c in enumerate(combos[: sp.top_n], 1):
        lines += ["", f"{i}) {fdate(c.depart)} -> {fdate(c.ret)} ({(c.ret - c.depart).days} días) · reparto "
                      f"{split_text(c.split)} · {money(c.total)} total ({money(c.total / c.people)} por persona)"
                      f"{_vs_previous(c, previous)}"]
        for g in c.groups:
            q = g.quote
            cand = Candidate(sp.origin, sp.destination, g.depart, g.ret, q.stops, ", ".join(q.airlines), 0, 0, "USD",
                             0, booking_links=g.links, depart_airport=q.depart_airport, return_airport=q.return_airport)
            lines.append(f"   Grupo de {g.adults}: {money(q.price_total)} · {airline_names(cfg, cand)} · "
                         f"{cand.shown_origin} · {q.stops} escala/s")
            if g.links:
                lines += [f"      {ln}" for ln in booking_lines(cand)]
    if not combos:
        lines.append("Ninguna combinación tiene precio para todos sus grupos.")
    lines += ["", "Precio total por reserva según tamaño del grupo (USD):",
              "Ida   Vuelta  " + "  ".join(f"{n} pers." for n in sizes)]
    for d, r in pairs:
        cells = []
        for n in sizes:
            g = found.get((d, r, n))
            cells.append(f"{g.quote.price_total:>7,.0f}".replace(",", ".") if g else "   s/d ")
        lines.append(f"{d:%d/%m} {r:%d/%m}   " + "  ".join(cells))
    if errors:
        lines += ["", f"Atención: {errors} consultas dieron error."]
    lines += ["", "No incluye el pasaje solo ida de 1 persona: falta confirmar en la documentación de Ignav que "
                  "ofrezca búsqueda solo ida."]
    body = "\n".join(lines)
    short = [f"Búsqueda especial {head} ({now.astimezone(AR_TZ):%d/%m %H:%M})"]
    for i, c in enumerate(combos[:5], 1):
        short.append(f"{i}) {c.depart:%d/%m} al {c.ret:%d/%m} · {split_text(c.split)} · {money(c.total)} total "
                     f"({money(c.total / c.people)} pp){_vs_previous(c, previous)}")
    if not combos:
        short.append("Sin combinaciones con precio.")
    short.append("Detalle y links en el mail.")
    return subject, body, "\n".join(short)
