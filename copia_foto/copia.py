"""Copia che aggiunge soltanto: non cancella e non sovrascrive mai una foto."""
import os
import shutil
import time

SUFFISSO = ".copia_parziale"
ETA_MINIMA = 600          # salta i file toccati negli ultimi 10 minuti
SPAZIO_MINIMO = 20 * 10**9
DATABASE_DA_TENERE = 14


class Problema(Exception):
    pass


def disco_di_rete(percorso, montaggi="/proc/mounts"):
    """Vero solo se il disco e' davvero collegato: altrimenti si riempirebbe il Fuji."""
    radice = "/".join(percorso.split("/")[:3])
    try:
        os.listdir(radice)  # sveglia il collegamento automatico
    except OSError:
        return False
    with open(montaggi, encoding="utf-8") as f:
        for riga in f:
            campi = riga.split()
            if campi[1].replace("\\040", " ") == radice and campi[2] in ("cifs", "smb3", "nfs", "nfs4"):
                return True
    return False


def elenco(radice):
    def errore(e):
        raise e
    for base, cartelle, nomi in os.walk(radice, onerror=errore):
        cartelle.sort()
        for nome in sorted(nomi):
            if not nome.endswith(SUFFISSO):
                yield os.path.join(base, nome)


def copia_file(origine, arrivo):
    os.makedirs(os.path.dirname(arrivo), exist_ok=True)
    parziale = arrivo + SUFFISSO
    with open(origine, "rb") as a, open(parziale, "wb") as b:
        shutil.copyfileobj(a, b, 4 * 1024 * 1024)
        b.flush()
        os.fsync(b.fileno())
    info = os.stat(origine)
    if os.path.getsize(parziale) != info.st_size:
        raise OSError(f"copia incompleta: {arrivo}")
    try:
        os.utime(parziale, (info.st_atime, info.st_mtime))
    except OSError:
        pass  # la data del file e' un di piu'
    os.rename(parziale, arrivo)


def copia_cartella(origine, arrivo, adesso=None):
    """Restituisce quanti file nuovi, gia' presenti, diversi e gli errori."""
    adesso = adesso or time.time()
    esito = {"nuovi": 0, "byte": 0, "presenti": 0, "diversi": [], "errori": [], "rimandati": 0}
    for file in elenco(origine):
        relativo = os.path.relpath(file, origine)
        meta = os.path.join(arrivo, relativo)
        try:
            info = os.stat(file)
            if os.path.exists(meta):
                esito["presenti"] += 1
                if os.path.getsize(meta) != info.st_size:
                    if relativo.lower().endswith(".xmp"):
                        continue
                    esito["diversi"].append(relativo)
                continue
            if adesso - max(info.st_mtime, info.st_ctime) < ETA_MINIMA:
                esito["rimandati"] += 1
                continue
            if shutil.disk_usage(arrivo).free < info.st_size + SPAZIO_MINIMO:
                raise Problema("spazio quasi finito sul disco di destinazione")
            copia_file(file, meta)
            esito["nuovi"] += 1
            esito["byte"] += info.st_size
        except OSError as e:
            esito["errori"].append(f"{relativo}: {e}")
            if len(esito["errori"]) >= 20:
                raise Problema("troppi errori di fila, mi fermo: " + esito["errori"][-1])
    return esito


def copia_database(origine, arrivo):
    """Copia i salvataggi del database e ne tiene gli ultimi 14 (solo quelli messi qui)."""
    if not os.path.isdir(origine):
        return 0
    os.makedirs(arrivo, exist_ok=True)
    nuovi = 0
    def salvataggi(cartella):
        return [n for n in os.listdir(cartella) if n.startswith("immich-db-backup-") and n.endswith(".sql.gz")]
    for nome in salvataggi(origine):
        if not os.path.exists(os.path.join(arrivo, nome)):
            copia_file(os.path.join(origine, nome), os.path.join(arrivo, nome))
            nuovi += 1
    vecchi = sorted(salvataggi(arrivo), key=lambda n: os.path.getmtime(os.path.join(arrivo, n)))
    for nome in vecchi[:-DATABASE_DA_TENERE]:
        os.remove(os.path.join(arrivo, nome))
    return nuovi


def esegui(opzioni, immich="/media/immich", collegato=disco_di_rete):
    problemi, persone = [], []
    libreria = os.path.join(immich, "library")
    if not os.path.isdir(immich):
        return {"problemi": ["non trovo la cartella di Immich"], "persone": []}
    configurate = {p["cartella"] for p in opzioni["persone"]}
    for p in opzioni["persone"]:
        nome, arrivo = p["cartella"], p["destinazione"].rstrip("/")
        if "/" in nome or nome in ("", ".", ".."):
            problemi.append(f"nome cartella non valido: {nome}")
            continue
        if not collegato(arrivo):
            problemi.append(f"il disco di {nome} non e' collegato")
            continue
        origine = os.path.join(libreria, nome)
        if not os.path.isdir(origine):
            persone.append({"cartella": nome, "nuovi": 0, "presenti": 0, "byte": 0})
            continue
        try:
            os.makedirs(arrivo, exist_ok=True)
            e = copia_cartella(origine, arrivo)
        except (Problema, OSError) as errore:
            problemi.append(f"{nome}: {errore}")
            continue
        if e["errori"]:
            problemi.append(f"{nome}: {len(e['errori'])} file non copiati, il primo e' {e['errori'][0]}")
        if e["diversi"]:
            problemi.append(f"{nome}: {len(e['diversi'])} file diversi dalla copia, il primo e' {e['diversi'][0]}")
        persone.append({"cartella": nome, **{k: e[k] for k in ("nuovi", "presenti", "byte", "rimandati")}})
    if opzioni.get("database_in"):
        base = opzioni["database_in"].rstrip("/")
        try:
            if not base.startswith("/share/") or not collegato(base):
                raise Problema("il disco non e' collegato")
            copia_database(os.path.join(immich, "backups"), os.path.join(base, "_database_immich"))
        except (Problema, OSError) as errore:
            problemi.append(f"database: {errore}")
    escluse = []
    if os.path.isdir(libreria):
        escluse = sorted(n for n in os.listdir(libreria)
                         if n not in configurate and os.path.isdir(os.path.join(libreria, n))
                         and next(elenco(os.path.join(libreria, n)), None))
    return {"problemi": problemi, "persone": persone, "senza_copia": escluse}
