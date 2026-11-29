import datetime as dt

from monitor.alerts.channels import Notifier
from monitor.sources.base import STATUS_NO_RESULTS, STATUS_OK, LinkOutcome, PriceSource, Quote, SearchOutcome
from monitor.special import run_special
from monitor.storage import Store

from .conftest import FakeChannel, make_config

D = dt.date


class GroupSource(PriceSource):
    """Precio total según la cantidad de personas: grupos chicos más baratos por persona."""

    name = "fake"

    def __init__(self, per_person, missing=()):
        self.per_person, self.missing, self.calls, self.link_calls = per_person, set(missing), [], []

    def search_round_trip(self, q):
        self.calls.append(q)
        if (q.depart, q.ret, q.adults) in self.missing:
            return SearchOutcome(STATUS_NO_RESULTS, http_status=200, attempts=1, billable=True, raw_count=0)
        pp = self.per_person[q.adults] + (q.ret - D(2027, 1, 9)).days * 10 + (q.depart.day - 1) * 5
        return SearchOutcome(STATUS_OK, Quote(pp * q.adults, pp, "USD", 0, ("JA",), source_ref=f"{q.depart}{q.ret}{q.adults}",
                                             depart_airport="EZE", return_airport="AEP"),
                             http_status=200, attempts=1, billable=True)

    def booking_link(self, ref):
        self.link_calls.append(ref)
        return LinkOutcome(links=[("", f"https://example.com/{ref}")], http_status=200, attempts=1, billable=True)


def test_special_search_combines_groups(raw_config, tmp_path):
    cfg = make_config(raw_config, database={"path": str(tmp_path / "p.db")}, special_search={
        "depart_dates": ["2027-01-01", "2027-01-02"],
        "return_dates": ["2027-01-09", "2027-01-10", "2027-01-11", "2027-01-12", "2027-01-13"],
        "splits": [[1, 3], [2, 2], [1, 1, 2], [4]], "min_days": 0})
    # 1 persona 300, 2 personas 280 c/u, 3 personas 320 c/u, 4 personas 350 c/u
    src = GroupSource({1: 300, 2: 280, 3: 320, 4: 350}, missing={(D(2027, 1, 1), D(2027, 1, 9), 2)})
    tg, mail = FakeChannel("telegram"), FakeChannel("email")
    store = Store.open(cfg.database.path)
    clock = lambda: dt.datetime(2026, 11, 28, 14, tzinfo=dt.timezone.utc)
    assert run_special(cfg, store, src, Notifier([tg, mail]), clock=clock) == 0
    assert len(src.calls) == 10 * 4 and {q.adults for q in src.calls} == {1, 2, 3, 4}
    assert all(q.origin == "BUE" and q.destination == "GIG" for q in src.calls)
    (subject, body), = mail.sent
    # la mejor: 2+2 del 02/01-09/01 = 2 reservas de 2 x 285 = 1.140
    assert subject == ("Búsqueda especial BUE <-> GIG - mejor: USD 1.140 total 4 personas (2+2, ida 02/01 "
                       "vuelta 09/01)")
    assert "1) sáb 02/01/2027 -> sáb 09/01/2027 (7 días) · reparto 2+2 · USD 1.140 total (USD 285 por persona)" in body
    assert "Grupo de 2: USD 570 · JetSMART · EZE/AEP · 0 escala/s" in body
    # 01/01-09/01 no tiene precio para 2 personas: solo combina 1+3 y 4
    assert "vie 01/01/2027 -> sáb 09/01/2027 (8 días) · reparto 2+2" not in body
    assert "Reserva: https://example.com/" in body
    assert "s/d" in body                       # la celda sin precio de la tabla
    assert len(src.link_calls) <= 9            # links solo para las 3 mejores combinaciones (sin repetir)
    assert tg.sent[0][1].splitlines()[1].startswith("1) 02/01 al 09/01 · 2+2 · USD 1.140 total (USD 285 pp)")
    n = store.conn.execute("SELECT COUNT(*) FROM special_quotes").fetchone()[0]
    assert n == 40
    assert store.conn.execute("SELECT slot FROM runs").fetchone()[0] == "special"

    # segunda búsqueda: compara con la anterior
    src2 = GroupSource({1: 290, 2: 280, 3: 320, 4: 350})
    tg.sent.clear(); mail.sent.clear()
    run_special(cfg, store, src2, Notifier([tg, mail]), clock=clock)
    assert "bajó USD 20 vs. la búsqueda anterior" in mail.sent[0][1]
    store.close()


def test_special_search_min_days(raw_config, tmp_path):
    cfg = make_config(raw_config, database={"path": str(tmp_path / "p.db")}, special_search={
        "depart_dates": ["2027-01-01", "2027-01-02"],
        "return_dates": ["2027-01-09", "2027-01-10", "2027-01-11", "2027-01-12", "2027-01-13"],
        "min_days": 8})
    src = GroupSource({1: 300, 2: 280, 3: 320, 4: 350})
    store = Store.open(cfg.database.path)
    run_special(cfg, store, src, Notifier([FakeChannel("telegram"), FakeChannel("email")]),
                clock=lambda: dt.datetime(2026, 11, 29, 14, tzinfo=dt.timezone.utc))
    pairs = {(q.depart, q.ret) for q in src.calls}
    assert len(pairs) == 9 and (D(2027, 1, 2), D(2027, 1, 9)) not in pairs
    assert all((r - d).days >= 8 for d, r in pairs) and len(src.calls) == 36
    store.close()
