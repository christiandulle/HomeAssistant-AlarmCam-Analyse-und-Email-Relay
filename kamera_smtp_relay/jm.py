"""Weiterleitung an Jagdmanager (Parallelbetrieb).

Mails mit einer Empfaengeradresse aus der Jagdmanager-Domain (Standard cam.jagdmanager.eu) gehen als
unveraendertes Original an den Jagdmanager-Server. Eigene Warteschlange (SQLite) und eigener Thread:
ein Ausfall auf einer Seite haelt die andere nie auf. Es werden keine Zugangsdaten gebraucht.

Antworten des Servers:
- 250: angenommen, fertig.
- 4xx (452 zu viele Mails, 451 Datenbank kurz weg) und Verbindungsfehler: wiederholen.
- 5xx (550: Code unbekannt oder Kamera pausiert): endgueltig, nie wiederholen. Nach 5 Fehlversuchen mit
  unbekanntem Code sperrt Jagdmanager die absendende IP-Adresse 15 Minuten.
"""

import logging
import os
import smtplib
import socket
import sqlite3
import ssl
import threading
import time

log = logging.getLogger("relay")

# Wartezeiten zwischen den Versuchen (Sekunden); danach gilt der letzte Wert
JM_RETRY_STEPS = (30, 60, 120, 300, 600, 1800)
JM_TIMEOUT = 60
KEEP_SENT_DAYS = 14   # so lange bleibt ein erledigter Eintrag fuer den Marker im Board

SCHEMA = """
CREATE TABLE IF NOT EXISTS jm_ausgang (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created REAL NOT NULL,
    mail_id INTEGER,
    rcpt TEXT NOT NULL,
    mail_from TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    done REAL
);
CREATE INDEX IF NOT EXISTS jm_status ON jm_ausgang(status, next_attempt);
CREATE INDEX IF NOT EXISTS jm_mail ON jm_ausgang(mail_id);
"""


def is_jm_address(address, jm_domain):
    domain = address.rsplit("@", 1)[1].strip().lower() if "@" in address else ""
    return bool(jm_domain) and domain == jm_domain


def code_of(address):
    return address.rsplit("@", 1)[0].strip().lower()


class JmOutbox:
    """Warteschlange der Jagdmanager-Zustellungen: Zeilen in SQLite, Rohmails als Dateien."""

    def __init__(self, data_dir, retention_days=180):
        self.dir = os.path.join(data_dir, "jm")
        os.makedirs(self.dir, exist_ok=True)
        self.retention_days = int(retention_days)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(os.path.join(data_dir, "jm_ausgang.db"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()

    def _path(self, jm_id):
        return os.path.join(self.dir, "%d.eml" % jm_id)

    def recover(self):
        """Nach einem Neustart: Zustellungen, die gerade liefen, kommen wieder in die Warteschlange."""
        with self.lock:
            self.db.execute("UPDATE jm_ausgang SET status='queued' WHERE status='sending'")
            self.db.commit()
            return self.counts()

    def add(self, mail_id, rcpt, mail_from, content, now=None):
        now = time.time() if now is None else now
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO jm_ausgang (created, mail_id, rcpt, mail_from, size, status, next_attempt)"
                " VALUES (?,?,?,?,?, 'queued', ?)",
                (now, mail_id, rcpt, mail_from or "", len(content), now))
            jm_id = cur.lastrowid
            try:
                tmp = self._path(jm_id) + ".tmp"
                with open(tmp, "wb") as fh:
                    fh.write(content)
                os.replace(tmp, self._path(jm_id))
            except OSError:
                self.db.rollback()
                raise
            self.db.commit()
            return jm_id

    def next_due(self, now):
        with self.lock:
            return self.db.execute(
                "SELECT * FROM jm_ausgang WHERE status='queued' AND next_attempt<=? ORDER BY next_attempt, id LIMIT 1",
                (now,)).fetchone()

    def read(self, jm_id):
        try:
            with open(self._path(jm_id), "rb") as fh:
                return fh.read()
        except OSError:
            return None

    def mark_sending(self, jm_id):
        with self.lock:
            self.db.execute("UPDATE jm_ausgang SET status='sending' WHERE id=?", (jm_id,))
            self.db.commit()

    def mark_sent(self, jm_id, attempts, now):
        with self.lock:
            self.db.execute("UPDATE jm_ausgang SET status='sent', attempts=?, done=?, last_error='' WHERE id=?",
                            (attempts, now, jm_id))
            self.db.commit()
        try:
            os.remove(self._path(jm_id))
        except OSError:
            pass

    def mark_retry(self, jm_id, attempts, next_attempt, error):
        with self.lock:
            self.db.execute("UPDATE jm_ausgang SET status='queued', attempts=?, next_attempt=?, last_error=? WHERE id=?",
                            (attempts, next_attempt, error[:300], jm_id))
            self.db.commit()

    def mark_failed(self, jm_id, attempts, error, now):
        """Die Rohmail bleibt fuer die Fehlersuche und das erneute Senden liegen."""
        with self.lock:
            self.db.execute("UPDATE jm_ausgang SET status='failed', attempts=?, done=?, last_error=? WHERE id=?",
                            (attempts, now, error[:300], jm_id))
            self.db.commit()

    def requeue_failed(self, now=None):
        """Erneut senden: alle fehlgeschlagenen mit vorhandener Rohmail. Gibt die Zahl zurueck."""
        now = time.time() if now is None else now
        n = 0
        with self.lock:
            for row in self.db.execute("SELECT id FROM jm_ausgang WHERE status='failed'").fetchall():
                if not os.path.exists(self._path(row["id"])):
                    continue
                self.db.execute(
                    "UPDATE jm_ausgang SET status='queued', attempts=0, created=?, next_attempt=?, done=NULL WHERE id=?",
                    (now, now, row["id"]))
                n += 1
            self.db.commit()
        return n

    def counts(self):
        with self.lock:
            rows = self.db.execute("SELECT status, COUNT(*) AS n FROM jm_ausgang GROUP BY status").fetchall()
        out = {"queued": 0, "sending": 0, "sent": 0, "failed": 0}
        for r in rows:
            out[r["status"]] = r["n"]
        return out

    def status_for(self, mail_id):
        """Marker fuer eine Board-Mail: 'failed' vor 'queued' vor 'sent', leer ohne Jagdmanager-Zustellung."""
        with self.lock:
            rows = self.db.execute("SELECT status, last_error FROM jm_ausgang WHERE mail_id=?", (mail_id,)).fetchall()
        if not rows:
            return "", ""
        states = {r["status"] for r in rows}
        for key, shown in (("failed", "failed"), ("queued", "queued"), ("sending", "queued"), ("sent", "sent")):
            if key in states:
                err = next((r["last_error"] for r in rows if r["status"] == key and r["last_error"]), "")
                return shown, err
        return "", ""

    def purge(self, now=None):
        """Erledigte Eintraege nach KEEP_SENT_DAYS, fehlgeschlagene samt Rohmail nach der Aufbewahrung der Fotos."""
        now = time.time() if now is None else now
        with self.lock:
            self.db.execute("DELETE FROM jm_ausgang WHERE status='sent' AND done<?", (now - KEEP_SENT_DAYS * 86400,))
            old = self.db.execute("SELECT id FROM jm_ausgang WHERE status='failed' AND done<?",
                                  (now - self.retention_days * 86400,)).fetchall()
            for r in old:
                try:
                    os.remove(self._path(r["id"]))
                except OSError:
                    pass
                self.db.execute("DELETE FROM jm_ausgang WHERE id=?", (r["id"],))
            self.db.commit()
        # Rohmails ohne Zeile (z. B. nach einem Absturz) wegraeumen
        with self.lock:
            known = {r["id"] for r in self.db.execute("SELECT id FROM jm_ausgang").fetchall()}
        for name in os.listdir(self.dir):
            stem = name.split(".")[0]
            if stem.isdigit() and int(stem) not in known:
                try:
                    os.remove(os.path.join(self.dir, name))
                except OSError:
                    pass


def classify(exc):
    """(Text, endgueltig). 5xx vom Jagdmanager-Server ist endgueltig, alles andere wird wiederholt."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        parts = []
        permanent = True
        for addr, (code, msg) in exc.recipients.items():
            text = msg.decode("utf-8", "replace") if isinstance(msg, bytes) else str(msg)
            parts.append("%s %s" % (code, " ".join(text.split())))
            if code < 500:
                permanent = False
        return "Jagdmanager lehnt die Adresse ab (%s)" % "; ".join(parts), permanent
    if isinstance(exc, smtplib.SMTPResponseException) and not isinstance(
            exc, (smtplib.SMTPConnectError, smtplib.SMTPHeloError)):
        detail = exc.smtp_error.decode("utf-8", "replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        return "Jagdmanager antwortet %s %s" % (exc.smtp_code, " ".join(detail.split())), exc.smtp_code >= 500
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return "Verbindung zu Jagdmanager beendet", False
    if isinstance(exc, ssl.SSLError):
        return "SSL/TLS-Fehler zu Jagdmanager (%s)" % (getattr(exc, "reason", None) or exc), False
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "Zeitueberschreitung zu Jagdmanager", False
    if isinstance(exc, socket.gaierror):
        return "Name des Jagdmanager-Servers nicht aufloesbar", False
    if isinstance(exc, OSError):
        return "Netzwerkfehler zu Jagdmanager (%s)" % (exc.strerror or exc), False
    return "Fehler bei der Zustellung an Jagdmanager (%r)" % exc, False


def open_jm(cfg):
    """Verbindung zum Jagdmanager-Server: SSL/TLS bei Port 465, sonst STARTTLS wenn angeboten. Kein Login,
    Zertifikatspruefung normal."""
    host, port = cfg["jm_host"], int(cfg["jm_port"])
    if port == 465:
        conn = smtplib.SMTP_SSL(host, port, timeout=JM_TIMEOUT, context=ssl.create_default_context())
    else:
        conn = smtplib.SMTP(host, port, timeout=JM_TIMEOUT)
    try:
        conn.ehlo()
        if port != 465 and conn.has_extn("starttls"):
            conn.starttls(context=ssl.create_default_context())
            conn.ehlo()
    except Exception:
        conn.close()
        raise
    return conn


def check_jm(cfg):
    """Pruefung beim Start nur auf Verbindung und TLS (EHLO, STARTTLS), ohne RCPT TO: es wird nichts gezaehlt
    und keine IP gesperrt."""
    try:
        conn = open_jm(cfg)
        try:
            conn.quit()
        except Exception:
            conn.close()
        log.info("Jagdmanager %s:%s erreichbar (Verbindung und TLS in Ordnung)", cfg["jm_host"], cfg["jm_port"])
        return True
    except Exception as exc:
        text, _ = classify(exc)
        log.warning("Jagdmanager %s:%s nicht erreichbar: %s - Mails warten und werden spaeter erneut versucht",
                    cfg["jm_host"], cfg["jm_port"], text)
        return False


class JmDeliverer(threading.Thread):
    """Eigene Zustellung an Jagdmanager, unabhaengig vom Deliverer fuer RevierSpion."""

    def __init__(self, cfg, outbox):
        super().__init__(name="jm-deliverer", daemon=True)
        self.cfg = cfg
        self.outbox = outbox
        self.stop_event = threading.Event()
        self._wake = threading.Event()
        self.pause_until = 0.0
        self._last_purge = 0.0

    def wake(self):
        self._wake.set()

    def stop(self):
        self.stop_event.set()
        self._wake.set()

    def run(self):
        while not self.stop_event.is_set():
            now = time.time()
            if now - self._last_purge >= 3600:
                self._last_purge = now
                try:
                    self.outbox.purge(now)
                except Exception as exc:
                    log.error("Jagdmanager: Aufraeumen fehlgeschlagen: %r", exc)
            if now < self.pause_until:
                self.stop_event.wait(min(1.0, self.pause_until - now))
                continue
            row = self.outbox.next_due(now)
            if row is None:
                self._wake.wait(2.0)
                self._wake.clear()
                continue
            try:
                self.deliver(row)
            except Exception as exc:   # darf die Zustellung nie beenden
                log.error("[JM %d] Interner Fehler: %r", row["id"], exc)
                self.outbox.mark_retry(row["id"], row["attempts"] + 1, time.time() + 60, "Interner Fehler: %r" % exc)

    def _label(self, row):
        return "#%d" % row["mail_id"] if row["mail_id"] else "JM %d" % row["id"]

    def deliver(self, row):
        jm_id = row["id"]
        label = self._label(row)
        attempt = row["attempts"] + 1
        content = self.outbox.read(jm_id)
        if content is None:
            self.outbox.mark_failed(jm_id, row["attempts"], "Mail-Datei fehlt", time.time())
            log.error("[%s] an Jagdmanager NICHT zugestellt: Mail-Datei fehlt", label)
            return
        self.outbox.mark_sending(jm_id)
        started = time.monotonic()
        try:
            conn = open_jm(self.cfg)
            try:
                conn.sendmail(row["mail_from"], [row["rcpt"]], content)
            finally:
                try:
                    conn.quit()   # ein Fehler beim Abmelden darf eine angenommene Mail nicht erneut senden lassen
                except Exception:
                    conn.close()
        except Exception as exc:
            self._failed(row, attempt, exc, label)
            return
        self.outbox.mark_sent(jm_id, attempt, time.time())
        log.info("[%s] an Jagdmanager angenommen (%.0f kB, %.1f s, Versuch %d)",
                 label, len(content) / 1024, time.monotonic() - started, attempt)

    def _failed(self, row, attempt, exc, label):
        jm_id = row["id"]
        text, permanent = classify(exc)
        now = time.time()
        if permanent:
            self.outbox.mark_failed(jm_id, attempt, text, now)
            log.error("[%s] an Jagdmanager endgueltig abgelehnt: %s - wird nicht wiederholt, im Board erneut senden",
                      label, text)
            return
        deadline = row["created"] + int(self.cfg["jm_retry_minutes"]) * 60
        delay = JM_RETRY_STEPS[min(attempt - 1, len(JM_RETRY_STEPS) - 1)]
        if now + delay > deadline:
            reason = "nach %d Versuch%s in %d Min nicht zustellbar: %s" % (
                attempt, "" if attempt == 1 else "en", int(self.cfg["jm_retry_minutes"]), text)
            self.outbox.mark_failed(jm_id, attempt, reason, now)
            log.error("[%s] an Jagdmanager ENDGUELTIG GESCHEITERT, %s - im Board erneut senden", label, reason)
            return
        self.outbox.mark_retry(jm_id, attempt, now + delay, text)
        log.warning("[%s] an Jagdmanager Versuch %d gescheitert: %s - naechster in %d s",
                    label, attempt, text, delay)
        if isinstance(exc, (OSError, smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError)):
            self.pause_until = now + delay   # Verbindung weg: nur die Jagdmanager-Zustellung pausiert
