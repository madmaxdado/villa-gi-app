"""Corsello: quando la videocamera sente movimento guarda la diretta e cerca persone e auto."""
import asyncio
import json
import logging
import os
import re
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import paho.mqtt.client as mqtt
import websockets

from flusso import Flusso
from visione import Giudice, Rilevatore, leggi_zona

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("corsello")

OPZIONI = json.loads(Path(os.getenv("CORSELLO_OPZIONI", "/data/options.json")).read_text())
TOKEN = os.getenv("SUPERVISOR_TOKEN", "")
WS = os.getenv("CORSELLO_WS", "ws://supervisor/core/websocket")
MEDIA = Path(os.getenv("CORSELLO_MEDIA", "/media"))
VIDEO, SCARTI, TMP = MEDIA / "garage", MEDIA / "garage_scarti", MEDIA / ".corsello"
FOTO = VIDEO / "ultimo_corsello.jpg"
CODA_FINALE = 5      # secondi ancora registrati dopo la fine del movimento
DOPO_GARAGE = 40     # secondi guardati e registrati da quando si apre un garage
MASSIMO = 180        # durata massima di un video
SENZA_IMMAGINI = 12  # oltre questi secondi senza immagini il programma si dichiara non operativo
MODELLO = os.getenv("CORSELLO_MODELLO", "/app/modello.onnx")


NOME = re.compile(r"(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)((?:_[a-z]+)*)\.mp4")


class Mqtt:
    DISP = {"identifiers": ["corsello_villa_gi"], "name": "Corsello", "manufacturer": "Fatto in casa"}

    def __init__(self):
        if os.getenv("CORSELLO_MQTT"):
            h, p = os.environ["CORSELLO_MQTT"].split(":")
            dati = {"host": h, "port": int(p)}
        else:
            r = urllib.request.Request("http://supervisor/services/mqtt", headers={"Authorization": f"Bearer {TOKEN}"})
            dati = json.load(urllib.request.urlopen(r, timeout=10))["data"]
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="corsello")
        if dati.get("username"):
            self.c.username_pw_set(dati["username"], dati["password"])
        self.stati = {}
        self.c.will_set("corsello/operativo", "OFF", retain=True)
        self.c.on_connect = self._connesso
        self.c.connect_async(dati["host"], int(dati["port"]), 30)
        self.c.loop_start()

    def _connesso(self, c, *_):
        for chiave, nome, classe in (("operativo", "Operativo", "running"), ("persona", "Persona", "occupancy"),
                                     ("auto", "Auto", "occupancy"), ("garage", "Garage in apertura", "garage_door")):
            conf = {"name": nome, "unique_id": f"corsello_{chiave}", "device_class": classe,
                    "default_entity_id": f"binary_sensor.corsello_{chiave}",
                    "state_topic": f"corsello/{chiave}", "device": self.DISP}
            if chiave == "operativo":
                conf["entity_category"] = "diagnostic"
            c.publish(f"homeassistant/binary_sensor/corsello_{chiave}/config", json.dumps(conf), retain=True)
        conf = {"name": "Ritardo ultimo riconoscimento", "unique_id": "corsello_ritardo",
                "default_entity_id": "sensor.corsello_ritardo", "state_topic": "corsello/ritardo",
                "unit_of_measurement": "s", "device_class": "duration", "entity_category": "diagnostic",
                "device": self.DISP}
        c.publish("homeassistant/sensor/corsello_ritardo/config", json.dumps(conf), retain=True)
        for k, v in self.stati.items():
            c.publish(f"corsello/{k}", v, retain=True)

    def stato(self, chiave, valore):
        if self.stati.get(chiave) != valore:
            self.stati[chiave] = valore
            self.c.publish(f"corsello/{chiave}", valore, retain=True)

    def evento(self, dati):
        self.c.publish("corsello/evento", json.dumps(dati), qos=1)


class Casa:
    """Segue il sensore di movimento e l'allarme di Home Assistant."""

    def __init__(self):
        self.collegata = False
        self.movimento = threading.Event()
        self.inizio = 0.0
        self.fine = 0.0
        self.allarme = None
        self.garage = {g: None for g in OPZIONI.get("garage", [])}
        self.nomi = {}
        self.aperture = deque()   # garage appena aperti, da registrare
        threading.Thread(target=lambda: asyncio.run(self._gira()), daemon=True, name="casa").start()

    def _cambia(self, ent, stato):
        if ent == OPZIONI["sensore_movimento"]:
            if stato == "on" and not self.movimento.is_set():
                self.inizio = time.monotonic()
                self.movimento.set()
            elif stato != "on" and self.movimento.is_set():
                self.fine = time.monotonic()
                self.movimento.clear()
        elif ent == OPZIONI["stato_allarme"]:
            self.allarme = stato
        elif ent in self.garage:
            if self.garage[ent] == "closed" and stato in ("opening", "open"):
                self.aperture.append((self.nomi.get(ent, ent), time.monotonic()))
            self.garage[ent] = stato

    async def _gira(self):
        while True:
            try:
                async with websockets.connect(WS, max_size=None, ping_interval=20) as ws:
                    await ws.recv()
                    await ws.send(json.dumps({"type": "auth", "access_token": TOKEN}))
                    if json.loads(await ws.recv())["type"] != "auth_ok":
                        raise PermissionError("Home Assistant non accetta l'accesso")
                    await ws.send(json.dumps({"id": 1, "type": "subscribe_entities", "entity_ids": [
                        OPZIONI["sensore_movimento"], OPZIONI["stato_allarme"], *self.garage]}))
                    async for m in ws:
                        m = json.loads(m)
                        if m["type"] == "result" and not m["success"]:
                            raise RuntimeError(m.get("error"))
                        if m["type"] != "event":
                            continue
                        self.collegata = True
                        for ent, s in m["event"].get("a", {}).items():
                            self.nomi[ent] = s.get("a", {}).get("friendly_name", ent)
                            self._cambia(ent, s["s"])
                        for ent, s in m["event"].get("c", {}).items():
                            if "s" in s.get("+", {}):
                                self._cambia(ent, s["+"]["s"])
            except Exception as e:
                log.warning("collegamento con Home Assistant perso: %s", e)
            self.collegata = False
            if self.movimento.is_set():   # senza notizie il movimento non puo' restare acceso per sempre
                self.fine = time.monotonic()
                self.movimento.clear()
            await asyncio.sleep(3)


class Corsello:
    def __init__(self):
        for d in (VIDEO, SCARTI, TMP):
            d.mkdir(parents=True, exist_ok=True)
        for f in TMP.iterdir():
            f.unlink()
        self.zona = leggi_zona(OPZIONI["zona"])
        self.vede = Rilevatore(MODELLO, OPZIONI["soglia"])
        self.mqtt, self.casa, self.flusso = Mqtt(), Casa(), Flusso(OPZIONI["flusso"])
        # finche la diretta non e stata aperta davvero almeno una volta non e operativo
        self.guasto, self.auto_ferme = True, []
        self.armato_da = None
        for k in ("persona", "auto", "garage"):
            self.mqtt.stato(k, "OFF")
        threading.Thread(target=self._sorveglia, daemon=True, name="sorveglia").start()

    @property
    def armato(self):
        return self.casa.allarme in OPZIONI["sempre_aperta_con"]

    def _sorveglia(self):
        giro = 0
        while True:
            if self.armato:
                self.armato_da = self.armato_da or time.monotonic()
                self.flusso.voluto.set()
            else:
                self.armato_da = None
                if self.guasto:                       # riprova finche' la diretta torna
                    self.flusso.voluto.set()
                elif not self.flusso.guarda.is_set():
                    self.flusso.voluto.clear()
            if self.flusso.vivo:
                self.guasto = False
            elif self.armato_da and time.monotonic() - self.armato_da > 20:
                self.guasto = True
            self.mqtt.stato("operativo", "ON" if self.casa.collegata and not self.guasto else "OFF")
            if giro % 1800 == 0:
                self._pulisci()
            giro += 1
            time.sleep(2)

    def _pulisci(self):
        lim = time.time() - OPZIONI["ore_scarti"] * 3600
        for f in SCARTI.glob("*.mp4"):
            if f.stat().st_mtime < lim:
                f.unlink()
        # video del corsello: 3 giorni, di piu' se segnati come strani. Le sottocartelle non si toccano
        n = 0
        for f in VIDEO.glob("*.mp4"):
            m = NOME.fullmatch(f.name)
            if not m:
                continue
            giorni = OPZIONI["giorni_strani"] if "_strano" in m[2] else OPZIONI["giorni"]
            if datetime.now() - datetime.strptime(m[1], "%Y-%m-%d_%H-%M-%S") > timedelta(days=giorni):
                f.unlink()
                n += 1
        if n:
            log.info("cancellati %d video scaduti", n)

    def gira(self):
        log.info("pronto")
        while True:
            if self.casa.movimento.wait(0.2) or self.casa.aperture:
                try:
                    self.evento()
                except Exception:
                    log.exception("errore durante l'evento")
                    self.guasto = True
                    for f in self.flusso.ferma():
                        os.remove(f)
                    time.sleep(2)
                finally:
                    self.flusso.guarda.clear()
                    for k in ("persona", "auto", "garage"):
                        self.mqtt.stato(k, "OFF")

    def evento(self):
        inizio = self.casa.inizio if time.monotonic() - self.casa.inizio < 5 else time.monotonic()
        aperti, fino_a = [], 0.0
        armato_prima = self.armato
        self.flusso.guarda.set()
        self.flusso.voluto.set()
        giudice = Giudice(self.zona, self.auto_ferme)
        ferme = deque(maxlen=5)
        numero, analizzate = self.flusso.numero, 0
        ultima_img, ultimo_visto = time.monotonic(), 0.0
        while True:
            ora = time.monotonic()
            while self.casa.aperture:
                quale, quando = self.casa.aperture.popleft()
                aperti.append(quale)
                fino_a = quando + DOPO_GARAGE
                self.mqtt.stato("garage", "ON")
                self.mqtt.evento({"tipo": "garage", "nome": quale})
                log.info("%s in apertura", quale)
            if ora - inizio > MASSIMO:
                break
            if (not self.casa.movimento.is_set() and ora > fino_a
                    and ora - max(self.casa.fine, ultimo_visto) > CODA_FINALE):
                if analizzate or ora - inizio > SENZA_IMMAGINI:
                    break
            self.flusso.registra(str(TMP / datetime.now().strftime("%Y-%m-%d_%H-%M-%S.mp4")))
            img, numero = self.flusso.prossima(numero, 0.5)
            if img is None:
                if time.monotonic() - ultima_img > SENZA_IMMAGINI:
                    log.warning("nessuna immagine dalla diretta")
                    self.guasto = True
                    break
                continue
            ultima_img = time.monotonic()
            trovati = self.vede(img)
            analizzate += 1
            nuovi = giudice.guarda(trovati)
            ferme.append(giudice.ultime_auto)
            if giudice.persona_ora or giudice.auto_ora:
                ultimo_visto = time.monotonic()
            if nuovi:
                self._foto(img, nuovi)
            for tipo, punti, _ in nuovi:
                da = max(inizio, self.casa.inizio) if self.casa.movimento.is_set() else inizio
                ritardo = round(time.monotonic() - da, 1)
                self.mqtt.stato(tipo, "ON")
                self.mqtt.stato("ritardo", str(ritardo))
                self.mqtt.evento({"tipo": tipo, "punteggio": round(punti, 2), "ritardo": ritardo,
                                  "foto": FOTO.name})
                log.info("%s nel corsello (%.0f%%), %.1f s dopo il movimento", tipo, punti * 100, ritardo)
            time.sleep(0.4 if giudice.visti else 0.1)
        if analizzate:
            self.auto_ferme = [b for g in ferme for b in g]
        utile = bool(giudice.visti or aperti)
        # strano: con l'allarme attivo dall'inizio alla fine. Se si spegne nel frattempo siete voi che rientrate
        strano = utile and armato_prima and self.armato
        cosa = [t for t in ("persona", "auto") if t in giudice.visti] + (["garage"] if aperti else [])
        for f in map(Path, self.flusso.ferma()):
            if not utile and not OPZIONI["ore_scarti"]:
                f.unlink()
                continue
            finale = "_".join([f.stem, *cosa, *(["strano"] if strano else [])]) + ".mp4"
            os.replace(f, (VIDEO if utile else SCARTI) / finale)
            if utile:
                self.mqtt.c.publish("corsello/video", json.dumps({"video": finale, "cosa": cosa, "strano": strano}), qos=1)
        log.info("evento finito: %s, %d immagini analizzate", ", ".join(sorted(giudice.visti) + aperti) or "scartato", analizzate)

    @staticmethod
    def _foto(img, trovati):
        img = img.copy()
        h, w = img.shape[:2]
        for _, _, b in trovati:
            cv2.rectangle(img, (int(b[0] * w), int(b[1] * h)), (int(b[2] * w), int(b[3] * h)), (0, 200, 255), 3)
        parte = str(TMP / "foto.jpg")
        cv2.imwrite(parte, img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        os.replace(parte, FOTO)


if __name__ == "__main__":
    Corsello().gira()
