"""Tests fuer die Weiterleitung an Jagdmanager (Add-on 1.6.0).

Zwei Fake-Zielserver (aiosmtpd) stehen fuer RevierSpion und Jagdmanager, davor das echte RelayHandler mit
Store, Deliverer und JmDeliverer. Die Kamera ist ein smtplib-Client.
"""
import email.policy
import os
import smtplib
import socket
import sys
import time
from email.message import EmailMessage

import pytest
from aiosmtpd.controller import Controller

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "kamera_smtp_relay"))

import jm as JM            # noqa: E402
import relay as R          # noqa: E402
from store import Store, Runtime   # noqa: E402

RS_ADDR = "hof1@revierspion.de"
JM_ADDR = "abcd2345@cam.jagdmanager.eu"
JM_ADDR2 = "wxyz6789@cam.jagdmanager.eu"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Fake:
    """Fake-Zielserver. script(address, n) liefert die RCPT-Antwort (Standard 250 OK)."""

    def __init__(self, script=None, data_script=None):
        self.script = script
        self.data_script = data_script
        self.mails = []
        self.rcpt_calls = []
        self.data_calls = 0
        self.port = free_port()
        self.ctl = Controller(self, hostname="127.0.0.1", port=self.port)

    def start(self):
        self.ctl.start()
        return self

    def stop(self):
        try:
            self.ctl.stop(no_assert=True)
        except RuntimeError:   # schon gestoppt
            pass

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        self.rcpt_calls.append(address)
        answer = self.script(address, len(self.rcpt_calls)) if self.script else "250 OK"
        if answer != "250 OK":
            return answer
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        self.data_calls += 1
        if self.data_script:
            answer = self.data_script(self.data_calls)
            if answer != "250 OK":
                return answer
        self.mails.append((envelope.mail_from, list(envelope.rcpt_tos), envelope.original_content))
        return "250 OK"


def wait_for(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def make_mail(images=1, subject="Alarm"):
    msg = EmailMessage()
    msg["From"] = "kamera@test.at"
    msg["To"] = RS_ADDR
    msg["Subject"] = subject
    msg.set_content("Bewegung erkannt")
    for i in range(images):
        msg.add_attachment(JPEG + bytes([i]), maintype="image", subtype="jpeg", filename="foto%d.jpg" % i)
    return msg.as_bytes(policy=email.policy.SMTP)


class Env:
    def __init__(self, tmp, rs, jmsrv, **over):
        self.cfg = dict(R.DEFAULTS)
        self.cfg.update(
            allowed_domains=["revierspion.de"], target_host="127.0.0.1", target_port=rs.port, target_user="",
            target_password="", target_sender="", throttle_minutes=0, send_delay_seconds=0, retry_minutes=2,
            jm_host="127.0.0.1", jm_port=jmsrv.port, jm_retry_minutes=2, detect_filter="aus",
            detect_enabled=False, relay_user="x@y.at", relay_password="passwortpasswort")
        self.cfg.update(over)
        self.store = Store(str(tmp), 180, 1024, share_dir=str(tmp / "share"), use_share=False, keep_sent=True,
                           video_retention_days=0)
        self.runtime = Runtime()
        self.deliverer = R.Deliverer(self.cfg, self.store, self.runtime)
        self.outbox = JM.JmOutbox(str(tmp), 180)
        self.jmd = JM.JmDeliverer(self.cfg, self.outbox)
        self.handler = R.RelayHandler(self.cfg, self.store, self.deliverer.wake, None,
                                      jm_outbox=self.outbox, jm_wake=self.jmd.wake)
        self.front_port = free_port()
        self.front = Controller(self.handler, hostname="127.0.0.1", port=self.front_port)

    def start(self, jm_thread=True):
        self.deliverer.start()
        if jm_thread:
            self.jmd.start()
        self.front.start()
        return self

    def stop(self):
        self.front.stop()
        self.deliverer.stop()
        self.jmd.stop()

    def send(self, rcpts, content=None, sender="kamera@test.at"):
        c = smtplib.SMTP("127.0.0.1", self.front_port, timeout=10)
        try:
            return c.sendmail(sender, rcpts, content or make_mail())
        finally:
            try:
                c.quit()
            except Exception:
                pass


@pytest.fixture
def servers(tmp_path, monkeypatch):
    monkeypatch.setattr(JM, "JM_RETRY_STEPS", (0.2, 0.2, 0.2))
    rs, jmsrv = Fake().start(), Fake().start()
    made = []

    def build(**over):
        jmt = over.pop("_jmt", True)
        env = Env(tmp_path, rs, jmsrv, **over).start(jm_thread=jmt)
        made.append(env)
        return env

    yield rs, jmsrv, build
    for env in made:
        env.stop()
    rs.stop()
    jmsrv.stop()


def test_nur_revierspion_wie_bisher(servers):
    rs, jmsrv, build = servers
    env = build()
    mail = make_mail()
    env.send([RS_ADDR], mail)
    assert wait_for(lambda: len(rs.mails) == 1)
    assert rs.mails[0][1] == [RS_ADDR]
    time.sleep(0.5)
    assert jmsrv.data_calls == 0 and jmsrv.rcpt_calls == []
    assert env.outbox.counts() == {"queued": 0, "sending": 0, "sent": 0, "failed": 0}
    assert env.store.get(1) is not None


def test_beide_empfaenger_getrennt(servers):
    rs, jmsrv, build = servers
    env = build()
    mail = make_mail()
    env.send([RS_ADDR, JM_ADDR], mail)
    assert wait_for(lambda: len(rs.mails) == 1 and len(jmsrv.mails) == 1)
    assert rs.mails[0][1] == [RS_ADDR]          # RevierSpion sieht die Jagdmanager-Adresse nie
    assert jmsrv.mails[0][1] == [JM_ADDR]       # Jagdmanager sieht die RevierSpion-Adresse nie
    assert wait_for(lambda: env.outbox.status_for(1)[0] == "sent")
    assert not os.listdir(env.outbox.dir)       # nach Erfolg geht die Rohmail weg


def test_jagdmanager_kopie_ist_das_unveraenderte_original(servers):
    """PTZ mit zwei Bildern: RevierSpion bekommt nur das erste, Jagdmanager das Original mit beiden."""
    rs, jmsrv, build = servers
    env = build()
    mail = make_mail(images=2)
    env.send([RS_ADDR, JM_ADDR], mail)
    assert wait_for(lambda: len(rs.mails) == 1 and len(jmsrv.mails) == 1)
    assert jmsrv.mails[0][2].count(b"Content-Type: image/jpeg") == 2
    assert rs.mails[0][2].count(b"Content-Type: image/jpeg") == 1
    assert jmsrv.mails[0][2] == mail


def test_nur_jagdmanager_kein_board_eintrag(servers):
    rs, jmsrv, build = servers
    env = build()
    env.send([JM_ADDR])
    assert wait_for(lambda: len(jmsrv.mails) == 1)
    time.sleep(0.5)
    assert rs.data_calls == 0
    assert env.store.get(1) is None
    assert env.store.cameras() == []            # keine Geisterkamera


def test_zwei_codes_je_eine_zustellung(servers):
    rs, jmsrv, build = servers
    env = build()
    env.send([RS_ADDR, JM_ADDR, JM_ADDR2])
    assert wait_for(lambda: len(jmsrv.mails) == 2)
    assert sorted(m[1][0] for m in jmsrv.mails) == sorted([JM_ADDR, JM_ADDR2])
    assert all(len(m[1]) == 1 for m in jmsrv.mails)   # nie zwei Codes in einer Mail


def test_gleicher_code_doppelt_nur_einmal(servers):
    rs, jmsrv, build = servers
    env = build()
    env.send([JM_ADDR, JM_ADDR.upper()])
    assert wait_for(lambda: len(jmsrv.mails) == 1)
    time.sleep(0.5)
    assert len(jmsrv.mails) == 1


def test_fremde_domain_bleibt_abgelehnt(servers):
    rs, jmsrv, build = servers
    env = build()
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        env.send(["jemand@fremd.de"])


def test_jagdmanager_aus_still_verworfen(servers):
    rs, jmsrv, build = servers
    env = build(jm_enabled=False)
    env.send([RS_ADDR, JM_ADDR])                # die Kamera sieht keinen Fehler
    assert wait_for(lambda: len(rs.mails) == 1)
    time.sleep(0.5)
    assert jmsrv.data_calls == 0 and jmsrv.rcpt_calls == []
    assert env.outbox.counts()["queued"] == 0
    env.send([JM_ADDR])                         # auch nur Jagdmanager: angenommen, nichts passiert
    time.sleep(0.5)
    assert env.store.cameras() == [] or all(JM_ADDR not in c["address"] for c in env.store.cameras())


def test_452_wird_wiederholt(servers):
    rs, jmsrv, build = servers
    jmsrv.script = lambda addr, n: "452 4.5.3 zu viele Mails" if n <= 2 else "250 OK"
    env = build()
    env.send([RS_ADDR, JM_ADDR])
    assert wait_for(lambda: len(jmsrv.mails) == 1)
    assert len(jmsrv.rcpt_calls) == 3
    assert wait_for(lambda: env.outbox.status_for(1)[0] == "sent")


def test_452_nach_data_wird_wiederholt(servers):
    rs, jmsrv, build = servers
    jmsrv.data_script = lambda n: "451 4.3.0 Datenbank kurz weg" if n == 1 else "250 OK"
    env = build()
    env.send([JM_ADDR])
    assert wait_for(lambda: len(jmsrv.mails) == 1)
    assert jmsrv.data_calls == 2


def test_550_nie_wiederholt(servers):
    rs, jmsrv, build = servers
    jmsrv.script = lambda addr, n: "550 5.1.1 Code unbekannt"
    env = build()
    env.send([RS_ADDR, JM_ADDR])
    assert wait_for(lambda: env.outbox.status_for(1)[0] == "failed")
    time.sleep(1.5)                              # mehrere Wiederholschritte lang warten
    assert len(jmsrv.rcpt_calls) == 1            # genau ein Versuch, sonst sperrt Jagdmanager die IP
    assert env.outbox.counts()["failed"] == 1
    assert len(os.listdir(env.outbox.dir)) == 1  # Rohmail bleibt fuer die Fehlersuche
    assert len(rs.mails) == 1                    # RevierSpion ist davon unberuehrt


def test_erneut_senden_nach_550(servers):
    rs, jmsrv, build = servers
    jmsrv.script = lambda addr, n: "550 5.1.1 Code unbekannt" if n == 1 else "250 OK"
    env = build()
    env.send([JM_ADDR])
    assert wait_for(lambda: env.outbox.counts()["failed"] == 1)
    assert env.outbox.requeue_failed() == 1
    env.jmd.wake()
    assert wait_for(lambda: len(jmsrv.mails) == 1)


def test_jagdmanager_weg_revierspion_laeuft(servers):
    rs, jmsrv, build = servers
    jmsrv.stop()                                  # Jagdmanager nicht erreichbar
    env = build()
    env.send([RS_ADDR, JM_ADDR])
    assert wait_for(lambda: len(rs.mails) == 1)   # RevierSpion kommt trotzdem sofort an
    assert wait_for(lambda: env.outbox.counts()["queued"] == 1)
    jmsrv.ctl = Controller(jmsrv, hostname="127.0.0.1", port=jmsrv.port)
    jmsrv.ctl.start()                             # Jagdmanager kommt zurueck
    assert wait_for(lambda: len(jmsrv.mails) == 1, 15)


def test_revierspion_weg_jagdmanager_laeuft(servers):
    rs, jmsrv, build = servers
    rs.stop()
    env = build(retry_minutes=10)
    env.send([RS_ADDR])                              # erst muss der Ausfall bei RevierSpion registriert sein
    assert wait_for(lambda: env.runtime.pause_until > time.time())   # Zustellung an RevierSpion pausiert (30 s)
    env.send([RS_ADDR, JM_ADDR])
    assert wait_for(lambda: len(jmsrv.mails) == 1, 5)   # Jagdmanager kommt trotzdem sofort an


def test_drosselung_und_filter_gelten_nicht_fuer_jagdmanager(servers):
    rs, jmsrv, build = servers
    env = build(throttle_minutes=60, forward_enabled=True)
    env.send([RS_ADDR, JM_ADDR])
    env.send([RS_ADDR, JM_ADDR])
    assert wait_for(lambda: len(jmsrv.mails) == 2)
    time.sleep(0.5)
    assert len(rs.mails) == 1                      # zweite Mail fuer RevierSpion gedrosselt


def test_weiterleitung_aus_betrifft_nur_revierspion(servers):
    rs, jmsrv, build = servers
    env = build(forward_enabled=False)
    env.send([RS_ADDR, JM_ADDR])
    assert wait_for(lambda: len(jmsrv.mails) == 1)
    time.sleep(0.5)
    assert rs.data_calls == 0


def test_neustart_mit_offener_warteschlange(servers, tmp_path):
    rs, jmsrv, build = servers
    env = build(_jmt=False)                        # Zustellthread aus: Mail bleibt in der Warteschlange
    env.send([JM_ADDR])
    assert env.outbox.counts()["queued"] == 1
    env.outbox.db.execute("UPDATE jm_ausgang SET status='sending'")   # Absturz mitten in der Zustellung
    env.outbox.db.commit()
    box2 = JM.JmOutbox(str(tmp_path), 180)
    assert box2.recover()["queued"] == 1
    d2 = JM.JmDeliverer(env.cfg, box2)
    d2.start()
    try:
        assert wait_for(lambda: len(jmsrv.mails) == 1)
    finally:
        d2.stop()


def test_diagnose_ohne_rcpt(servers):
    rs, jmsrv, build = servers
    env = build()
    assert JM.check_jm(env.cfg) is True
    assert jmsrv.rcpt_calls == [] and jmsrv.data_calls == 0


def test_diagnose_ohne_verbindung(servers):
    rs, jmsrv, build = servers
    jmsrv.stop()
    env = build()
    assert JM.check_jm(env.cfg) is False


def test_marker_fuer_das_board(servers):
    rs, jmsrv, build = servers
    jmsrv.script = lambda addr, n: "550 5.1.1 Code unbekannt"
    env = build()
    env.send([RS_ADDR, JM_ADDR])
    assert wait_for(lambda: env.outbox.status_for(1)[0] == "failed")
    from board import Board
    b = Board(env.cfg, env.store, env.runtime, env.deliverer.wake, "127.0.0.1", 0, [], jm=env.outbox)
    assert "JM Fehler" in b._jm_badge(1)
    assert "1 fehlgeschlagen" in b._jm_note() and "erneut senden" in b._jm_note()
    assert b._jm_badge(999) == ""
