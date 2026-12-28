"""Tiene aperta la diretta, conserva gli ultimi secondi e registra senza ricomprimere."""
import logging
import os
import threading
import time
from collections import deque
from fractions import Fraction

import av

log = logging.getLogger("flusso")
PRIMA = 6.0  # secondi conservati prima del movimento


class Registrazione:
    def __init__(self, file, video, audio):
        self.file, self.tmp = file, file + ".parte"
        self.c = av.open(self.tmp, "w", format="mp4", options={"movflags": "+faststart"})
        self.v = self.c.add_stream_from_template(video)
        self.a = self.c.add_stream_from_template(audio) if audio is not None else None
        self.base, self.ultimo = None, {}

    def scrivi(self, tipo, dati, pts, dts, tb, chiave):
        if self.base is None:
            if tipo != "video" or not chiave:
                return
            self.base = Fraction(dts) * tb
        s = self.v if tipo == "video" else self.a
        if s is None:
            return
        off = int(self.base / tb)
        if dts - off < 0 or dts - off <= self.ultimo.get(tipo, -1):
            return
        self.ultimo[tipo] = dts - off
        p = av.Packet(dati)
        p.time_base, p.pts, p.dts, p.is_keyframe, p.stream = tb, pts - off, dts - off, chiave, s
        self.c.mux(p)

    def chiudi(self, tieni=True):
        try:
            self.c.close()
        finally:
            if tieni and self.base is not None:
                os.replace(self.tmp, self.file)
            elif os.path.exists(self.tmp):
                os.remove(self.tmp)
        return tieni and self.base is not None


class Flusso:
    def __init__(self, url):
        self.url = url
        self.voluto = threading.Event()   # la diretta deve essere aperta
        self.guarda = threading.Event()   # servono le immagini decodificate
        self.blocco = threading.RLock()
        self.nuova = threading.Condition()
        self.immagine, self.numero = None, 0
        self.ultimo_dato = 0.0
        self.errore = None
        self.reg = None
        self.coda = deque()
        self._dec, self._sv, self._sa = None, None, None
        threading.Thread(target=self._gira, daemon=True, name="flusso").start()

    @property
    def vivo(self):
        return time.monotonic() - self.ultimo_dato < 8

    def _gira(self):
        attesa = 1
        while True:
            self.voluto.wait()
            try:
                try:
                    self._leggi()
                finally:   # i dati della diretta chiusa non sono piu' utilizzabili
                    with self.blocco:
                        self.coda.clear()
                        self._sv = self._sa = self._dec = None
                    self.ultimo_dato = 0.0
                attesa = 1
            except Exception as e:  # rete, videocamera o go2rtc: si riprova
                self.errore = str(e)
                log.warning("diretta interrotta: %s", e)
                time.sleep(attesa)
                attesa = min(attesa * 2, 15)

    def _leggi(self):
        t0 = time.monotonic()
        opz = {"rtsp_transport": "tcp", "fflags": "nobuffer", "analyzeduration": "500000", "probesize": "500000"}
        with av.open(self.url, options=opz, timeout=(12, 8)) as c:
            sv = c.streams.video[0]
            sa = c.streams.audio[0] if c.streams.audio else None
            with self.blocco:
                self.coda.clear()
                self._sv, self._sa, self._dec = sv, sa, None
            log.info("diretta aperta in %.1f s", time.monotonic() - t0)
            self.errore = None
            for p in c.demux([s for s in (sv, sa) if s is not None]):
                if not self.voluto.is_set():
                    break
                if p.dts is None or p.size == 0:
                    continue
                self.ultimo_dato = time.monotonic()
                tipo = p.stream.type
                v = (tipo, bytes(p), p.pts if p.pts is not None else p.dts, p.dts, p.time_base,
                     bool(p.is_keyframe), self.ultimo_dato)
                with self.blocco:
                    self.coda.append(v)
                    self._sfoltisci()
                    if self.reg:
                        self.reg.scrivi(*v[:6])
                if tipo == "video":
                    self._decodifica(v)
            else:
                raise ConnectionError("la diretta e' finita")
        log.info("diretta chiusa")

    def _sfoltisci(self):
        """Butta i blocchi vecchi, ma la coda inizia sempre da un'immagine completa."""
        lim = time.monotonic() - PRIMA
        chiavi = [i for i, v in enumerate(self.coda) if v[0] == "video" and v[5] and v[6] <= lim]
        if chiavi and chiavi[-1] > 0:
            for _ in range(chiavi[-1]):
                self.coda.popleft()

    def _decodifica(self, v):
        if not self.guarda.is_set():
            self._dec = None
            return
        if self._dec is None:
            # recupera dall'ultima immagine completa, senza aspettare la prossima
            with self.blocco:
                video = [x for x in self.coda if x[0] == "video"]
            inizio = max((i for i, x in enumerate(video) if x[5]), default=None)
            if inizio is None:
                return
            cc = self._sv.codec_context
            self._dec = av.CodecContext.create(cc.name, "r")
            if cc.extradata:
                self._dec.extradata = cc.extradata
            self._dec.thread_count = 2
            self._dec.thread_type = "SLICE"   # niente ritardo da thread per fotogramma
            da_fare = video[inizio:]
        else:
            da_fare = [v]
        ultimo = None
        for x in da_fare:
            try:
                for f in self._dec.decode(av.Packet(x[1])):
                    ultimo = f
            except av.error.InvalidDataError:
                continue
        if ultimo is not None:
            with self.nuova:
                self.immagine, self.numero = ultimo, self.numero + 1
                self.nuova.notify_all()

    def prossima(self, dopo, attesa):
        """La diretta piu' recente, saltando le immagini rimaste indietro."""
        with self.nuova:
            if not self.nuova.wait_for(lambda: self.numero > dopo, attesa):
                return None, dopo
            f, n = self.immagine, self.numero
        return f.to_ndarray(format="bgr24"), n

    def registra(self, file):
        with self.blocco:
            if self.reg or self._sv is None:
                return False
            audio = self._sa if self._sa is not None and self._sa.codec_context.name == "aac" else None
            self.reg = Registrazione(file, self._sv, audio)
            for v in self.coda:
                self.reg.scrivi(*v[:6])
        return True

    def ferma(self, tieni):
        with self.blocco:
            r, self.reg = self.reg, None
        return r.chiudi(tieni) if r else False
