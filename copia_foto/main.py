import datetime as dt
import json
import os
import sys
import threading
import time
import urllib.request

import copia

API = "http://supervisor/core/api/"
STATO = "/data/stato.json"
subito = threading.Event()


def chiama(percorso, dati):
    r = urllib.request.Request(API + percorso, json.dumps(dati).encode(), {
        "Authorization": "Bearer " + os.environ.get("SUPERVISOR_TOKEN", ""),
        "Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=30) as risposta:
        return risposta.status


def pubblica(stato):
    if not stato:
        return
    try:
        chiama("states/sensor.copia_foto", {"state": stato["esito"], "attributes": {
            "friendly_name": "Copia foto", "icon": "mdi:image-sync",
            **{k: v for k, v in stato.items() if k != "esito"}}})
    except OSError as e:
        print("stato non pubblicato:", e)


def avvisa(servizio, testo):
    if not servizio:
        return True
    try:
        chiama("services/notify/" + servizio.removeprefix("notify."),
               {"title": "Copia foto non riuscita", "message": testo})
        return True
    except OSError as e:
        print("avviso non inviato, riprovo:", e)
        return False


def prossima(ora, adesso):
    h, m = map(int, ora.split(":"))
    quando = adesso.replace(hour=h, minute=m, second=0, microsecond=0)
    return quando if quando > adesso else quando + dt.timedelta(days=1)


def ascolta():
    for riga in sys.stdin:
        if "copia" in riga:
            subito.set()


def giro(opzioni, tentativi):
    for n in range(tentativi):
        print("inizio copia", dt.datetime.now().strftime("%d/%m %H:%M"))
        try:
            esito = copia.esegui(opzioni)
        except Exception as e:  # un errore imprevisto va comunque segnalato
            esito = {"problemi": [f"errore imprevisto: {e}"], "persone": [], "senza_copia": []}
        print(json.dumps(esito, ensure_ascii=False))
        if not esito["problemi"]:
            break
        if n + 1 < tentativi:
            time.sleep(600)
    return esito


def main():
    with open("/data/options.json", encoding="utf-8") as f:
        opzioni = json.load(f)
    try:
        with open(STATO, encoding="utf-8") as f:
            stato = json.load(f)
    except (OSError, ValueError):
        stato = {}
    threading.Thread(target=ascolta, daemon=True).start()
    copia_alle = prossima(opzioni["ora"], dt.datetime.now())
    avviso, avviso_alle = None, None
    print("prossima copia:", copia_alle)
    ultimo = 0
    while True:
        a_mano = subito.wait(30)
        subito.clear()
        adesso = dt.datetime.now()
        if a_mano or adesso >= copia_alle:
            esito = giro(opzioni, 1 if a_mano else 3)
            fine = dt.datetime.now()
            riuscita = not esito["problemi"]
            stato = {**stato, "esito": "riuscita" if riuscita else "problema",
                     "ultima_prova": fine.isoformat(timespec="seconds"), **esito}
            if riuscita:
                stato["ultima_riuscita"] = stato["ultima_prova"]
                avviso = None
            else:
                avviso = "; ".join(esito["problemi"])[:400]
                avviso_alle = fine if a_mano else prossima(opzioni["ora_avviso"], fine)
            with open(STATO + ".tmp", "w", encoding="utf-8") as f:
                json.dump(stato, f)
            os.replace(STATO + ".tmp", STATO)
            copia_alle = prossima(opzioni["ora"], fine)
            print("prossima copia:", copia_alle)
            ultimo = 0
        if avviso and dt.datetime.now() >= avviso_alle:
            if avvisa(opzioni.get("notifica"), avviso):
                avviso = None
            else:
                avviso_alle = dt.datetime.now() + dt.timedelta(minutes=10)
        if time.monotonic() - ultimo > 600 or not ultimo:
            pubblica(stato)
            ultimo = time.monotonic()


if __name__ == "__main__":
    main()
