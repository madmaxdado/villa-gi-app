"""Riconoscimento di persone e auto (YOLOX, licenza Apache 2.0)."""
import cv2
import numpy as np
import onnxruntime as ort

CLASSI = {0: "persona", 2: "auto", 5: "auto", 7: "auto"}  # auto, autobus, camion


class Rilevatore:
    def __init__(self, modello, soglia=0.45, thread=2):
        o = ort.SessionOptions()
        o.intra_op_num_threads = thread
        self.s = ort.InferenceSession(modello, o, providers=["CPUExecutionProvider"])
        i = self.s.get_inputs()[0]
        self.nome, self.lato, self.soglia = i.name, i.shape[2], soglia
        griglie, passi = [], []
        for p in (8, 16, 32):
            n = self.lato // p
            y, x = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
            griglie.append(np.stack((x, y), 2).reshape(-1, 2))
            passi.append(np.full((n * n, 1), p))
        self.g, self.p = np.concatenate(griglie), np.concatenate(passi)

    def __call__(self, bgr):
        """Ritorna [(tipo, punteggio, (x1, y1, x2, y2) da 0 a 1)]."""
        h, w = bgr.shape[:2]
        r = min(self.lato / h, self.lato / w)
        img = np.full((self.lato, self.lato, 3), 114, np.uint8)
        nh, nw = int(h * r), int(w * r)
        img[:nh, :nw] = cv2.resize(bgr, (nw, nh))
        out = self.s.run(None, {self.nome: img.transpose(2, 0, 1)[None].astype(np.float32)})[0][0]
        c = (out[:, :2] + self.g) * self.p
        d = np.exp(out[:, 2:4]) * self.p
        punti = out[:, 4:5] * out[:, 5:]
        # le tre classi di veicoli contano come una sola
        per_tipo = {"persona": punti[:, 0], "auto": punti[:, [2, 5, 7]].max(1)}
        ris = []
        for tipo, v in per_tipo.items():
            k = np.where(v >= self.soglia)[0]
            if not len(k):
                continue
            box = np.concatenate((c[k] - d[k] / 2, d[k]), 1)
            for j in np.array(cv2.dnn.NMSBoxes(box.tolist(), v[k].tolist(), self.soglia, 0.45)).flatten():
                x, y, bw, bh = box[j] / r
                ris.append((tipo, float(v[k][j]), (
                    max(0.0, x / w), max(0.0, y / h), min(1.0, (x + bw) / w), min(1.0, (y + bh) / h))))
        return ris


def leggi_zona(testo):
    z = np.array([[float(v) for v in p.split(",")] for p in testo.split()], np.float32)
    if len(z) < 3:
        raise ValueError("la zona deve avere almeno 3 punti")
    return z


def nel_corsello(box, zona):
    """Conta il punto dove poggia a terra: piedi o ruote."""
    return cv2.pointPolygonTest(zona, (float((box[0] + box[2]) / 2), float(min(box[3], 0.995))), False) >= 0


def iou(a, b):
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    i = w * h
    return i / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - i)


class Giudice:
    """Decide, fotogramma dopo fotogramma, se nell'evento c'e' una persona o un'auto."""

    def __init__(self, zona, auto_ferme=()):
        self.zona, self.ferme = zona, list(auto_ferme)
        self.conta = {"persona": 0, "auto": 0}
        self.prime_auto, self.ultime_auto = [], []
        self.visti = set()
        self.persona_ora = self.auto_ora = False

    def guarda(self, trovati):
        """Ritorna i tipi confermati adesso per la prima volta: [(tipo, punteggio, box)]."""
        dentro = [t for t in trovati if nel_corsello(t[2], self.zona)]
        self.ultime_auto = [t[2] for t in dentro if t[0] == "auto"]
        nuovi = []
        self.persona_ora = self.auto_ora = False
        for tipo in ("persona", "auto"):
            c = [t for t in dentro if t[0] == tipo]
            if tipo == "auto":  # un'auto gia' parcheggiata non conta finche' non si muove
                c = [t for t in c if not any(iou(t[2], f) > 0.75 for f in self.ferme)]
            if not c:
                continue
            if tipo == "persona":
                self.persona_ora = True
            else:
                self.auto_ora = True
            m = max(c, key=lambda t: t[1])
            self.conta[tipo] += 1
            if tipo not in self.visti and (self.conta[tipo] >= 2 or m[1] >= 0.8):
                self.visti.add(tipo)
                nuovi.append(m)
        return nuovi
