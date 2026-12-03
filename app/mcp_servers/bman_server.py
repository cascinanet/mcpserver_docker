"""Server MCP per Bman (gestionale): articoli, giacenze, clienti, punti fedeltà e documenti.

Solo lettura. Usa le "API per gestionali esterni" di Bman (REST, specifica OpenAPI in
https://{dominio}.bman.it/dev/swagger/external/swagger.json). Le operazioni di scrittura
(creare ordini o documenti, rettificare giacenze, modificare articoli e clienti) non sono
esposte di proposito: spostano dati gestionali reali e vanno aggiunte solo se servono, una
alla volta.

Autenticazione: non c'è un consenso OAuth da fare nel browser. Il server fa il login da sé
(POST {base}/oauth/api/auth/login con username, password, clientId e clientSecret, creati da
Bman in Utilità > Impostazioni > Integrazione, sezione "ApiREST") e ottiene un access token
JWT di 30 minuti, senza refresh. Il token è valido solo per il negozio che lo ha emesso, e il
login è limitato a 10 richieste al minuto per indirizzo: per questo il token è tenuto in
memoria e condiviso fra i processi dello stesso server tramite un file in DATA_DIR/creds
(chmod 600), invece di rifare il login a ogni chiamata o a ogni avvio di processo.

Configurazione (env):
    BMAN_DOMINIO         obbligatoria: il dominio del negozio, quello di {dominio}.bman.it
    BMAN_USERNAME        obbligatoria
    BMAN_PASSWORD        obbligatoria
    BMAN_CLIENT_ID       obbligatoria
    BMAN_CLIENT_SECRET   obbligatoria (si vede una sola volta, alla creazione del client)
    DATA_DIR             ereditata dall'hub, usata per il file con il token
Argomenti:
    --server-id <id>     ID del server nell'hub, per il nome del file con il token

Avvio (stdio transport):
    python3 -m app.mcp_servers.bman_server --server-id <id>
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import logging
import os
import re
import time
from pathlib import Path

import httpx

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s bman-mcp: %(message)s")
logger = logging.getLogger("bman-mcp")

_TIMEOUT = 30.0
# Margine prima della scadenza dichiarata: un token quasi scaduto rischia di scadere durante
# la richiesta. Se 'expires_in' manca nella risposta si assume una durata breve (lezione già
# imparata sui connettori Meta e Google: un campo assente non deve valere "scade adesso").
_TOKEN_MARGIN = 60.0
_DEFAULT_EXPIRES_SECONDS = 600.0

SERVER_ID: str = "bman"  # sovrascritto in main() da --server-id

# Il dominio finisce in un nome host (e le credenziali vengono inviate lì): niente di diverso
# da un'etichetta DNS semplice, altrimenti un valore come "evil.com/" o "a@b" deviterebbe il login.
_DOMINIO_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_DATA_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

TIPI_ARTICOLO = {0: "normale", 1: "seriale", 2: "bundle", 3: "lotto", 4: "taglia/colore",
                 5: "con varianti", 10: "servizio", 11: "contratto"}
TIPI_DOCUMENTO = {1: "nota di credito", 2: "fattura passiva", 3: "fattura", 4: "ddt", 5: "scontrino",
                  8: "carico", 10: "reso", 12: "ddt passivo", 16: "reso a fornitore",
                  22: "ricevuta fiscale", 23: "vendita non contabilizzata",
                  24: "reso cliente senza documento", 26: "nota di credito semplificata",
                  27: "autofattura", 28: "corrispettivo", 29: "reso corrispettivo"}

_MAX_RISULTATI = 100


class ConfigError(Exception):
    """Configurazione mancante o non valida."""


class BmanError(Exception):
    """Errore restituito da Bman, con il messaggio originale e un suggerimento sul rimedio."""


# --- configurazione e token -------------------------------------------------------------

def _normalizza_dominio(raw: str) -> str:
    """Accetta anche 'https://cascinanet.bman.it/' o 'cascinanet.bman.it' e riduce a 'cascinanet'."""
    value = (raw or "").strip().lower()
    value = re.sub(r"^https?://", "", value).split("/")[0]
    if value.endswith(".bman.it"):
        value = value[: -len(".bman.it")]
    return value


def _settings() -> dict:
    values = {
        "BMAN_DOMINIO": _normalizza_dominio(os.environ.get("BMAN_DOMINIO", "")),
        "BMAN_USERNAME": os.environ.get("BMAN_USERNAME", "").strip(),
        "BMAN_PASSWORD": os.environ.get("BMAN_PASSWORD", ""),
        "BMAN_CLIENT_ID": os.environ.get("BMAN_CLIENT_ID", "").strip(),
        "BMAN_CLIENT_SECRET": os.environ.get("BMAN_CLIENT_SECRET", "").strip(),
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ConfigError(f"Configurazione incompleta: mancano {', '.join(missing)}.")
    if not _DOMINIO_RE.fullmatch(values["BMAN_DOMINIO"]):
        raise ConfigError("BMAN_DOMINIO non valido: serve solo il dominio del negozio, quello di {dominio}.bman.it.")
    return values


def _base(dominio: str) -> str:
    return f"https://{dominio}.bman.it"


def _fingerprint(cfg: dict) -> str:
    """Identifica per quale negozio/utente/client vale un token in cache: se cambiano, la cache
    non si riusa. Non include password e secret (il file non deve contenerne nemmeno l'impronta)."""
    raw = f"{cfg['BMAN_DOMINIO']}|{cfg['BMAN_USERNAME']}|{cfg['BMAN_CLIENT_ID']}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _token_path() -> Path:
    return Path(os.environ.get("DATA_DIR", "./data")) / "creds" / f"{SERVER_ID}-bman.json"


_memory_token: dict = {"token": None, "expires_at": 0.0, "fp": None}
_login_lock = asyncio.Lock()


def _valido(entry: dict | None, fp: str) -> bool:
    return bool(entry and entry.get("token") and entry.get("fp") == fp
                and time.time() < float(entry.get("expires_at") or 0) - _TOKEN_MARGIN)


def _leggi_file() -> dict | None:
    try:
        with _token_path().open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _scrivi_file(entry: dict) -> None:
    path = _token_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(entry, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)  # sostituzione atomica: un altro processo non legge mai un file a metà
    except OSError:
        logger.warning("Impossibile salvare il token in cache su file: si userà solo la memoria.")


async def _login(cfg: dict) -> dict:
    url = f"{_base(cfg['BMAN_DOMINIO'])}/oauth/api/auth/login"
    body = {"username": cfg["BMAN_USERNAME"], "password": cfg["BMAN_PASSWORD"],
            "clientId": cfg["BMAN_CLIENT_ID"], "clientSecret": cfg["BMAN_CLIENT_SECRET"]}
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(url, json=body)
    if resp.status_code != 200:
        hint = {
            400: "controlla utente, password e il dominio del negozio",
            401: "credenziali, client o secret errati, oppure client disabilitato: se hai perso il "
                 "secret, generane uno nuovo da Utilità > Impostazioni > Integrazione, sezione ApiREST",
            403: "le credenziali non sono abilitate all'uso dell'API",
            429: "troppi login (massimo 10 al minuto): riprova tra un minuto",
        }.get(resp.status_code, "riprova più tardi")
        raise BmanError(f"Login Bman rifiutato ({resp.status_code}): {_messaggio(resp) or 'nessun dettaglio'} — {hint}.")
    data = resp.json()
    token = data.get("access_token")
    if not token:
        raise BmanError("Login Bman riuscito ma la risposta non contiene 'access_token'.")
    entry = {"token": token, "fp": _fingerprint(cfg),
             "expires_at": time.time() + float(data.get("expires_in") or _DEFAULT_EXPIRES_SECONDS)}
    _memory_token.update(entry)
    _scrivi_file(entry)
    return entry


async def _get_token(cfg: dict, rifiutato: str | None = None) -> str:
    """Token valido da memoria, poi da file (condiviso con gli altri processi), poi da un nuovo
    login. 'rifiutato' è un token appena respinto con 401: non si riusa, ma se nel frattempo un
    altro processo ne ha già ottenuto uno diverso e valido, si usa quello invece di rifare il login."""
    fp = _fingerprint(cfg)
    async with _login_lock:
        for candidato in (_memory_token, _leggi_file()):
            if _valido(candidato, fp) and candidato["token"] != rifiutato:
                _memory_token.update({k: candidato[k] for k in ("token", "expires_at", "fp")})
                return candidato["token"]
        return (await _login(cfg))["token"]


# --- chiamate alle API ------------------------------------------------------------------

def _messaggio(resp: httpx.Response) -> str:
    """Messaggio d'errore originale di Bman ({ "error", "message" }), senza riscriverlo."""
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:300].strip()
    if isinstance(data, dict):
        parts = [str(data[k]) for k in ("error", "message") if data.get(k)]
        return " — ".join(parts)
    return str(data)[:300]


async def _api(method: str, path: str, *, body=None, params: dict | None = None):
    cfg = _settings()
    url = f"{_base(cfg['BMAN_DOMINIO'])}/dev{path}"
    params = {k: v for k, v in (params or {}).items() if v is not None}
    token = await _get_token(cfg)
    for tentativo in (1, 2):
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.request(method, url, json=body, params=params or None,
                                        headers={"Authorization": f"Bearer {token}"})
        if resp.status_code == 401 and tentativo == 1:
            token = await _get_token(cfg, rifiutato=token)  # scaduto o revocato: un solo nuovo login
            continue
        break
    if resp.status_code >= 400:
        hint = {
            401: "il token è stato rifiutato anche dopo un nuovo login: controlla le credenziali",
            403: "token di un altro negozio, oppure API non disponibile per queste credenziali",
            404: "risorsa non trovata",
            429: "troppe richieste: riprova tra poco",
            500: "errore interno di Bman: non è un problema dei parametri inviati e non si risolve riprovando; "
                 "se si ripete sempre per lo stesso endpoint, segnalalo all'assistenza Bman",
        }.get(resp.status_code, "")
        raise BmanError(f"Bman ha risposto {resp.status_code}: {_messaggio(resp) or 'risposta senza messaggio'}"
                        + (f" — {hint}." if hint else "."))
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return resp.text


# --- helper di costruzione richieste e riassunto risposte --------------------------------

def _filtro(chiave: str, operatore: str, valore) -> dict:
    """Valore sempre testo, anche per numeri e sì/no (lo vuole l'API: 'true'/'false')."""
    if isinstance(valore, bool):
        valore = "true" if valore else "false"
    return {"chiave": chiave, "operatore": operatore, "valore": str(valore)}


def _like(valore: str) -> str:
    """Ricerca 'contiene' se non sono già stati indicati i caratteri jolly."""
    valore = valore.strip()
    return valore if "%" in valore else f"%{valore}%"


def _filtri_extra(filtri) -> list[dict]:
    out = []
    for f in filtri or []:
        if not isinstance(f, dict) or not f.get("chiave") or not f.get("operatore") or f.get("valore") is None:
            raise ValueError("Ogni elemento di 'filtri' deve avere 'chiave', 'operatore' e 'valore'.")
        out.append(_filtro(str(f["chiave"]), str(f["operatore"]), f["valore"]))
    return out


def _limite(valore, default: int = 20) -> int:
    return max(1, min(int(valore or default), _MAX_RISULTATI))


# Bman restituisce alcuni testi (descrizioni, nomi di categoria, varianti) con le entità HTML
# "rovinate": ogni '&' è diventata una 'x' ("xlt;p xgt;" = "<p>", "xamp;egrave;" = "&egrave;" = "è",
# "xpara;" = "(" e "xparc;" = ")"). Verificato dal vivo sul negozio. Si ripristina solo se compare
# uno di questi segni, così i testi normali non vengono toccati.
_SEGNO_X_AL_POSTO_DI_E = re.compile(r"x(?:lt|gt|amp|quot|apos|para|parc|#\d+);")


def _decodifica_testo(valore: str) -> str:
    if not _SEGNO_X_AL_POSTO_DI_E.search(valore):
        return valore
    valore = valore.replace("xpara;", "(").replace("xparc;", ")")
    valore = re.sub(r"x(?=(?:lt|gt|amp|quot|apos|#\d+);)", "&", valore)
    for _ in range(3):  # "&amp;egrave;" richiede due passaggi
        nuovo = html.unescape(valore)
        if nuovo == valore:
            break
        valore = nuovo
    return valore


def _decodifica_ricorsiva(dati):
    if isinstance(dati, str):
        return _decodifica_testo(dati)
    if isinstance(dati, list):
        return [_decodifica_ricorsiva(v) for v in dati]
    if isinstance(dati, dict):
        return {k: _decodifica_ricorsiva(v) for k, v in dati.items()}
    return dati


def _testo_da_html(valore: str | None, massimo: int = 300) -> str | None:
    if not valore:
        return None
    testo = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", _decodifica_testo(valore)))).strip()
    return (testo[:massimo] + "…") if len(testo) > massimo else (testo or None)


def _etichette_opzionali(raw) -> dict[int, str]:
    """Mappa numero campo (1-25) -> etichetta, dalla risposta di config/nomecampoopzionale.
    Il formato non è descritto nella specifica: si accettano le forme plausibili (lista di
    testi in ordine, lista di oggetti con un numero e un testo, dizionario numero -> testo);
    se non si riconosce nulla, i campi restano col loro nome tecnico (opzionale1...)."""
    mappa: dict[int, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if str(k).isdigit() and isinstance(v, str) and v.strip():
                mappa[int(k)] = v.strip()
    elif isinstance(raw, list):
        for posizione, item in enumerate(raw, start=1):
            if isinstance(item, str) and item.strip():
                mappa[posizione] = item.strip()
            elif isinstance(item, dict):
                numero = next((int(v) for v in item.values() if isinstance(v, int) and not isinstance(v, bool)), None)
                testo = next((v.strip() for v in item.values() if isinstance(v, str) and v.strip()), None)
                if numero and testo:
                    mappa[numero] = testo
    return mappa


_etichette_cache: dict[int, str] | None = None


async def _etichette() -> dict[int, str]:
    global _etichette_cache
    if _etichette_cache is None:
        try:
            _etichette_cache = _etichette_opzionali(await _api("GET", "/api/config/nomecampoopzionale", params={"idxCampo": 0}))
        except (BmanError, httpx.RequestError):
            return {}  # non bloccare la ricerca per un'etichetta: si ritenta alla prossima chiamata
    return _etichette_cache


def _riassunto_articolo(a: dict, etichette: dict[int, str], con_depositi: bool = True) -> dict:
    iva = a.get("iva") or 0
    przc = a.get("przc")
    campi = {}
    for n in range(1, 26):
        valore = a.get(f"opzionale{n}")
        if valore not in (None, ""):
            campi[etichette.get(n, f"opzionale{n}")] = valore
    foto = (a.get("arrFoto") or [a.get("foto")])[0]
    out = {
        "id": a.get("id"),
        "codice": a.get("codice"),
        "tipo": TIPI_ARTICOLO.get(a.get("tipoArt"), a.get("tipoArt")),
        "descrizione": _testo_da_html(a.get("descrizioneHtml")),
        "campi": campi,
        "prezzo_acquisto": a.get("prza"),
        "prezzo_vendita_iva_esclusa": przc,
        "prezzo_vendita_iva_inclusa": round(przc * (1 + iva / 100), 2) if isinstance(przc, (int, float)) else None,
        "iva_percentuale": iva,
        # Senza depositi l'API restituisce sempre 0: meglio nessun dato che un falso "esaurito".
        "giacenza": a.get("giacenza") if con_depositi else None,
        "disponibilita": a.get("disponibilita") if con_depositi else None,
        "in_arrivo": a.get("inArrivo") if con_depositi else None,
        "unita_di_misura": a.get("unitaDiMisura"),
        "categorie": [a[f"categoria{i}str"] for i in range(1, 11) if a.get(f"categoria{i}str")],
        "tag": a.get("tags") or [],
        "fuori_produzione": a.get("fuoriProduzione"),
        "in_saldo": bool((a.get("saldo") or {}).get("idSaldo")),
        "codici_aggiuntivi": a.get("arrCodiciAggiuntivi") or [],
        "foto": foto,
    }
    if a.get("listaVarianti"):
        out["numero_varianti"] = len(a["listaVarianti"])
    return out


def _riassunto_cliente(c: dict) -> dict:
    indirizzo = " ".join(str(p) for p in (c.get("indirizzo"), c.get("civico")) if p)
    localita = " ".join(str(p) for p in (c.get("cap"), c.get("comune"), f"({c['provincia']})" if c.get("provincia") else None) if p)
    return {
        "id": c.get("id"),
        "ragione_sociale": c.get("ragioneSociale"),
        "nome": c.get("nome"),
        "cognome": c.get("cognome"),
        "indirizzo": ", ".join(p for p in (indirizzo, localita) if p) or None,
        "telefono": c.get("telefono1"),
        "cellulare": c.get("cellulare"),
        "email": c.get("email1"),
        "pec": c.get("pec"),
        "partita_iva": c.get("partitaiva"),
        "codice_fiscale": c.get("codicefiscale"),
        "punti_fedelta": c.get("punti"),
        "note": _testo_da_html(c.get("note"), 200),
    }


def _riassunto_documento(d: dict, dettagliato: bool) -> dict:
    out = {
        "id": d.get("idDocumento"),
        "numero": d.get("numero"),
        "data": d.get("data"),
        "tipo": TIPI_DOCUMENTO.get(d.get("tipoDocumento"), d.get("tipoDocumento")),
        "id_contatto": d.get("idContatto"),
        "id_ragione_sociale": d.get("idRagioneSociale"),
        "totale_netto": d.get("totaleNetto"),
        "totale_ivato": d.get("totaleIvato"),
        "stato_invio_sdi": d.get("statoInvioSDI"),
        "url_pdf": d.get("urlPDF"),
        "note": _testo_da_html(d.get("note"), 200),
    }
    if dettagliato:
        out["righe"] = [
            {k: r.get(k) for k in ("codice", "descrizione", "qt", "prezzoNettoUnitario", "scontoPerc",
                                    "prezzoTotaleNetto", "prezzoTotaleIvato", "aliquota", "taglia", "colore")
             if r.get(k) not in (None, "")}
            for r in d.get("righe") or []
        ]
    return out


def _tipo_documento(valore) -> int:
    if isinstance(valore, bool):
        raise ValueError("'tipo_documento' non valido.")
    if isinstance(valore, int) or (isinstance(valore, str) and valore.strip().isdigit()):
        codice = int(valore)
        if codice in TIPI_DOCUMENTO:
            return codice
    elif isinstance(valore, str):
        nome = valore.strip().lower().replace("_", " ")
        for codice, etichetta in TIPI_DOCUMENTO.items():
            if etichetta == nome:
                return codice
    elenco = ", ".join(f"{c} = {e}" for c, e in TIPI_DOCUMENTO.items())
    raise ValueError(f"'tipo_documento' non riconosciuto. Valori ammessi: {elenco}.")


# --- strumenti --------------------------------------------------------------------------

_CONFIG = {
    "depositi": ("/api/config/depositi", ()),
    "categorie": ("/api/config/categorie", ("id_padre",)),
    "campi_opzionali": ("/api/config/nomecampoopzionale", ("indice_campo",)),
    "listini_sconto": ("/api/config/listinisconto", ()),
    "categorie_sconto": ("/api/config/categoriesconto", ()),
    "tag": ("/api/config/tags", ()),
    "ragioni_sociali": ("/api/config/ragionisociali", ()),
    "numerazioni": ("/api/config/numerazioni", ("id_ragione_sociale",)),
    "varianti": ("/api/config/varianti", ("id_gruppo", "nome_gruppo")),
    "conti_correnti": ("/api/config/conticorrenti", ("id_ragione_sociale",)),
    "modalita_pagamento": ("/api/config/modalitapagamento", ("id_ragione_sociale",)),
}
_CONFIG_PARAM_API = {"id_padre": "idPadre", "indice_campo": "idxCampo", "id_ragione_sociale": None,
                     "id_gruppo": "idGruppo", "nome_gruppo": "nomeGruppo"}


async def _configurazione(args: dict) -> dict:
    tipo = (args.get("tipo") or "").strip().lower()
    if tipo not in _CONFIG:
        raise ValueError(f"'tipo' non riconosciuto. Valori ammessi: {', '.join(_CONFIG)}.")
    path, ammessi = _CONFIG[tipo]
    params = {}
    for nome in ammessi:
        valore = args.get(nome)
        if nome == "id_ragione_sociale":
            # Per numerazioni è facoltativo (idRagione), per conti correnti e modalità di pagamento
            # è obbligatorio (idRagioneSociale): due nomi diversi per lo stesso concetto, nell'API.
            chiave_api = "idRagione" if tipo == "numerazioni" else "idRagioneSociale"
            if valore is None and tipo != "numerazioni":
                raise ValueError(f"Per '{tipo}' serve 'id_ragione_sociale' (vedi tipo='ragioni_sociali').")
            params[chiave_api] = valore
        elif nome == "id_padre":
            # La radice dell'albero è -1 (verificato dal vivo): con 0 o senza il parametro non
            # si ottiene nulla di utile, quindi i due casi vengono ricondotti alla radice.
            params["idPadre"] = -1 if not valore else valore
        else:
            params[_CONFIG_PARAM_API[nome]] = valore
    return {"tipo": tipo, "dati": _decodifica_ricorsiva(await _api("GET", path, params=params))}


def _depositi_predefiniti() -> list[int]:
    """Depositi da usare per giacenza e disponibilità quando la chiamata non li indica: env facoltativa
    BMAN_DEPOSITI ('1,2'). L'elenco dei depositi non è ricavabile dall'API (config/depositi dà errore 500)."""
    out = []
    for parte in os.environ.get("BMAN_DEPOSITI", "").replace(";", ",").split(","):
        if parte.strip().isdigit():
            out.append(int(parte.strip()))
    return out


async def _cerca_articoli(args: dict) -> dict:
    filtri = []
    if args.get("testo"):
        # Filtro speciale 'all': ogni parola del testo deve comparire nei campi opzionali,
        # nella descrizione o nei codici.
        filtri.append(_filtro("all", "=", args["testo"].strip()))
    if args.get("codice"):
        filtri.append(_filtro("codice", "LIKE", _like(args["codice"])))
    if args.get("categoria"):
        livello = int(args.get("livello_categoria") or 1)
        if not 1 <= livello <= 10:
            raise ValueError("'livello_categoria' deve essere tra 1 e 10.")
        filtri.append(_filtro(f"strCategoria{livello}", "LIKE", _like(args["categoria"])))
    if args.get("tag"):
        filtri.append(_filtro("tag", "=", args["tag"].strip()))
    if args.get("fuori_produzione") is not None:
        filtri.append(_filtro("fuoriProduzione", "=", bool(args["fuori_produzione"])))
    if args.get("solo_in_saldo"):
        filtri.append(_filtro("onsale", "=", 1))
    filtri += _filtri_extra(args.get("filtri"))

    per_pagina = _limite(args.get("per_pagina"))
    pagina = max(1, int(args.get("pagina") or 1))
    body = {"filtri": filtri, "nPagina": pagina, "numeroPerPagina": per_pagina}
    if args.get("ordina_per"):
        body["ordinamentoCampo"] = args["ordina_per"]
        body["ordinamentoDirezione"] = 0 if (args.get("direzione") or "desc").lower() == "asc" else 1
    depositi = [int(i) for i in args["id_depositi"]] if args.get("id_depositi") else _depositi_predefiniti()
    if depositi:
        body["listaDepositi"] = depositi

    articoli = await _api("POST", "/anag/getAnagrafiche", body=body) or []
    if args.get("completo"):
        elenco = articoli
    else:
        etichette = await _etichette()
        elenco = [_riassunto_articolo(a, etichette, con_depositi=bool(depositi)) for a in articoli]
    avviso = None if depositi else (
        "Giacenza e disponibilità NON sono state calcolate: senza 'id_depositi' l'API Bman le restituisce "
        "sempre a 0 (e nel riassunto sono null). Riprova indicando gli ID dei depositi, oppure usa "
        "'disponibilita_articolo'.")
    return {
        "articoli": elenco,
        "pagina": pagina,
        "per_pagina": per_pagina,
        "restituiti": len(elenco),
        "possibili_altre_pagine": len(articoli) >= per_pagina,
        "depositi_usati": depositi or None,
        "avviso": avviso,
        "nota": "Le promozioni e i bundle attivi occupano sempre le prime righe di ogni pagina, "
                "prima degli articoli normali. Giacenza e disponibilità sono sui soli depositi indicati.",
    }


async def _disponibilita_articolo(args: dict) -> dict:
    if args.get("id_articolo") is None or args.get("id_deposito") is None:
        raise ValueError("Servono 'id_articolo' e 'id_deposito' (vedi configurazione tipo='depositi').")
    body = {"idAnagrafica": int(args["id_articolo"]), "idDeposito": int(args["id_deposito"])}
    for src, dst in (("taglia", "taglia"), ("colore", "colore")):
        if args.get(src):
            body[dst] = args[src]
    if args.get("varianti"):
        body["varianti"] = [{"idVariante": int(v["id_variante"]), "idVarianteValore": int(v["id_valore"])}
                            for v in args["varianti"]]
    valore = await _api("POST", "/anag/getDisponibilitaArticolo", body=body)
    return {"id_articolo": body["idAnagrafica"], "id_deposito": body["idDeposito"], "disponibilita": valore,
            "nota": "Giacenza reale meno la quantità impegnata, più l'eventuale merce in arrivo."}


async def _cerca_clienti(args: dict) -> dict:
    # L'API accetta solo chiavi di filtro in una lista bianca, con maiuscole/minuscole esatte, e non
    # la documenta. Verificata dal vivo: 'RagioneSociale' (con 'ragioneSociale', 'nome', 'email1',
    # 'partitaiva', ... risponde 400 "filtro non valido"). Per la partita IVA c'è un endpoint dedicato.
    filtri = []
    if args.get("ragione_sociale"):
        filtri.append(_filtro("RagioneSociale", "LIKE", _like(args["ragione_sociale"])))
    filtri += _filtri_extra(args.get("filtri"))
    if not filtri:
        # Senza filtri l'API restituirebbe l'intera anagrafica clienti.
        raise ValueError("Indica 'ragione_sociale' (o 'filtri'). Per cercare per partita IVA usa 'cliente_per_partita_iva'.")
    limite = _limite(args.get("limite"))
    try:
        clienti = await _api("POST", "/clienti/filters", body=filtri) or []
    except BmanError as exc:
        if "filtro" in str(exc).lower():
            raise BmanError(f"{exc} Le chiavi di filtro dei clienti sono limitate e rispettano maiuscole e minuscole: "
                            "l'unica verificata è 'RagioneSociale'. Per la partita IVA usa 'cliente_per_partita_iva'.") from exc
        raise
    return {
        "clienti": [_riassunto_cliente(c) for c in clienti[:limite]],
        "totale_trovati": len(clienti),
        "mostrati": min(len(clienti), limite),
    }


async def _cliente_per_partita_iva(args: dict) -> dict:
    piva = (args.get("partita_iva") or "").strip()
    if not piva:
        raise ValueError("Serve 'partita_iva'.")
    cliente = await _api("GET", "/clienti/bypartitaiva", params={"partitaIva": piva})
    if not cliente:
        return {"trovato": False, "partita_iva": piva}
    return {"trovato": True, "cliente": _riassunto_cliente(cliente)}


_FEDELTA = {"punti": "storicopunti", "premi_disponibili": "premidisponibili", "premi_ritirati": "premiritirati"}


async def _fedelta_cliente(args: dict) -> dict:
    tipo = (args.get("tipo") or "punti").strip().lower()
    if tipo not in _FEDELTA:
        raise ValueError(f"'tipo' deve essere uno tra: {', '.join(_FEDELTA)}.")
    if args.get("id_cliente") is None:
        raise ValueError("Serve 'id_cliente' (vedi cerca_clienti).")
    dati = await _api("GET", f"/clienti/{_FEDELTA[tipo]}/{int(args['id_cliente'])}")
    limite = _limite(args.get("limite"), 50)
    if isinstance(dati, list):
        return {"tipo": tipo, "totale": len(dati), "dati": dati[:limite]}
    return {"tipo": tipo, "dati": dati}


async def _elenco_documenti(args: dict) -> dict:
    if args.get("tipo_documento") is None:
        raise ValueError("Serve 'tipo_documento' (obbligatorio per l'API).")
    filtri = [_filtro("tipodocumento", "=", _tipo_documento(args["tipo_documento"]))]
    for nome, operatore in (("data_da", ">="), ("data_a", "<=")):
        if args.get(nome):
            if not _DATA_RE.fullmatch(args[nome]):
                raise ValueError(f"'{nome}' deve avere il formato AAAA-MM-GG.")
            filtri.append(_filtro("data", operatore, args[nome]))  # con '<=' e senza ora, l'intera giornata è inclusa
    for nome, chiave in (("id_contatto", "idcontatto"), ("id_ragione_sociale", "idragionesociale"),
                         ("id_deposito", "iddeposito")):
        if args.get(nome) is not None:
            filtri.append(_filtro(chiave, "=", int(args[nome])))
    if args.get("numero"):
        filtri.append(_filtro("numero", "LIKE", _like(args["numero"])))

    dettagliato = bool(args.get("dettagliato"))
    pagina = max(1, int(args.get("pagina") or 1))
    body = {"filtri": filtri, "nPagina": pagina, "dettagliato": dettagliato}
    if args.get("ordina_per"):
        body["ordinamentoCampo"] = args["ordina_per"]
        # Attenzione: qui 1 = crescente e 2 = decrescente, l'opposto della convenzione di getAnagrafiche.
        body["ordinamentoDirezione"] = 2 if (args.get("direzione") or "asc").lower() == "desc" else 1
    documenti = await _api("POST", "/documents/getDocumenti", body=body) or []
    return {
        "documenti": [_riassunto_documento(d, dettagliato) for d in documenti],
        "pagina": pagina,
        "restituiti": len(documenti),
        "possibili_altre_pagine": len(documenti) >= 50,  # l'API restituisce al massimo 50 documenti per pagina
        "nota": "Sono restituiti solo i documenti terminati.",
    }


_PAGINA = {"type": "integer", "description": "Numero della pagina, da 1 (default 1)."}

TOOLS = [
    types.Tool(
        name="configurazione",
        description="Dati di riferimento del negozio Bman: depositi, categorie, etichette dei campi opzionali "
                    "degli articoli, listini e categorie sconto, tag, ragioni sociali, numerazioni, varianti, "
                    "conti correnti, modalità di pagamento. Serve per trovare gli ID da usare negli altri strumenti.",
        inputSchema={
            "type": "object",
            "required": ["tipo"],
            "properties": {
                "tipo": {"type": "string", "enum": list(_CONFIG), "description": "Quale elenco leggere."},
                "id_padre": {"type": "integer", "description": "Solo per 'categorie': ID della categoria padre (omesso = categorie di primo livello)."},
                "indice_campo": {"type": "integer", "description": "Solo per 'campi_opzionali': numero del campo (1-25), 0 per tutti."},
                "id_ragione_sociale": {"type": "integer", "description": "Per 'conti_correnti' e 'modalita_pagamento' (obbligatorio) e 'numerazioni' (facoltativo)."},
                "id_gruppo": {"type": "integer", "description": "Solo per 'varianti': ID del gruppo."},
                "nome_gruppo": {"type": "string", "description": "Solo per 'varianti': nome del gruppo (es. Taglia)."},
            },
        },
    ),
    types.Tool(
        name="cerca_articoli",
        description="Cerca articoli in Bman con prezzi, giacenza, disponibilità, categorie e tag. Tutti i criteri si combinano in AND.",
        inputSchema={
            "type": "object",
            "properties": {
                "testo": {"type": "string", "description": "Ricerca libera: ogni parola deve comparire nei campi opzionali, nella descrizione o nei codici."},
                "codice": {"type": "string", "description": "Codice articolo (cerca anche tra i codici aggiuntivi). Contiene, salvo '%' espliciti."},
                "categoria": {"type": "string", "description": "Nome della categoria (contiene)."},
                "livello_categoria": {"type": "integer", "description": "Livello della categoria cercata, 1-10 (default 1)."},
                "tag": {"type": "string", "description": "Nome del tag."},
                "fuori_produzione": {"type": "boolean", "description": "true = solo fuori produzione, false = solo in produzione."},
                "solo_in_saldo": {"type": "boolean", "description": "true = solo articoli in saldo."},
                "filtri": {"type": "array", "description": "Filtri avanzati, chiave/operatore/valore, nei campi ammessi dall'API (es. przc, tipoArt, bmanShop).",
                           "items": {"type": "object", "required": ["chiave", "operatore", "valore"],
                                     "properties": {"chiave": {"type": "string"}, "operatore": {"type": "string"}, "valore": {"type": "string"}}}},
                "id_depositi": {"type": "array", "items": {"type": "integer"}, "description": "ID dei depositi su cui calcolare giacenza e disponibilità. SENZA, giacenza e disponibilità non vengono calcolate (l'API darebbe sempre 0). Se non li conosci, chiedili all'utente: l'elenco depositi di Bman al momento dà errore 500."},
                "ordina_per": {"type": "string", "description": "Campo per ordinare, tra quelli filtrabili (es. codice, przc, ID). Default: ID decrescente."},
                "direzione": {"type": "string", "enum": ["asc", "desc"], "description": "Direzione dell'ordinamento (default desc)."},
                "pagina": _PAGINA,
                "per_pagina": {"type": "integer", "description": "Articoli per pagina (default 20, max 100)."},
                "completo": {"type": "boolean", "description": "true = restituisce tutti i campi dell'articolo (molto lungo). Default: solo un riassunto."},
            },
        },
    ),
    types.Tool(
        name="disponibilita_articolo",
        description="Disponibilità di un articolo su un deposito: giacenza reale meno l'impegnato, più la merce in arrivo.",
        inputSchema={
            "type": "object",
            "required": ["id_articolo", "id_deposito"],
            "properties": {
                "id_articolo": {"type": "integer", "description": "ID dell'articolo (negativo per bundle e promozioni)."},
                "id_deposito": {"type": "integer", "description": "ID del deposito."},
                "taglia": {"type": "string", "description": "Per gli articoli a taglia e colore."},
                "colore": {"type": "string", "description": "Per gli articoli a taglia e colore."},
                "varianti": {"type": "array", "description": "Per gli articoli con varianti: un vincolo per dimensione, con gli ID.",
                             "items": {"type": "object", "required": ["id_variante", "id_valore"],
                                       "properties": {"id_variante": {"type": "integer"}, "id_valore": {"type": "integer"}}}},
            },
        },
    ),
    types.Tool(
        name="cerca_clienti",
        description="Cerca clienti non cancellati in Bman per ragione sociale (contiene) o con filtri avanzati. "
                    "Per la partita IVA usa 'cliente_per_partita_iva'. I criteri si combinano in AND.",
        inputSchema={
            "type": "object",
            "properties": {
                "ragione_sociale": {"type": "string", "description": "Contiene. Chiave API 'RagioneSociale'."},
                "filtri": {"type": "array", "description": "Filtri avanzati chiave/operatore/valore. Le chiavi sono limitate dall'API e "
                                                           "sensibili alle maiuscole (verificata: RagioneSociale); una chiave non ammessa dà errore 400.",
                           "items": {"type": "object", "required": ["chiave", "operatore", "valore"],
                                     "properties": {"chiave": {"type": "string"}, "operatore": {"type": "string"}, "valore": {"type": "string"}}}},
                "limite": {"type": "integer", "description": "Numero massimo di clienti restituiti (default 20, max 100)."},
            },
        },
    ),
    types.Tool(
        name="cliente_per_partita_iva",
        description="Trova un cliente per partita IVA (il primo trovato, se più clienti la condividono).",
        inputSchema={"type": "object", "required": ["partita_iva"],
                     "properties": {"partita_iva": {"type": "string", "description": "Partita IVA da cercare."}}},
    ),
    types.Tool(
        name="fedelta_cliente",
        description="Programma fedeltà di un cliente: storico dei punti, premi riscattabili con i punti attuali, premi già ritirati.",
        inputSchema={
            "type": "object",
            "required": ["id_cliente"],
            "properties": {
                "id_cliente": {"type": "integer", "description": "ID del cliente (vedi cerca_clienti)."},
                "tipo": {"type": "string", "enum": list(_FEDELTA), "description": "Cosa leggere (default punti)."},
                "limite": {"type": "integer", "description": "Numero massimo di righe restituite (default 50, max 100)."},
            },
        },
    ),
    types.Tool(
        name="elenco_documenti",
        description="Elenca documenti terminati di un tipo (fatture, DDT, scontrini, note di credito, ...), "
                    "con filtri per periodo, cliente, deposito e numero, in versione sintetica o con le righe.",
        inputSchema={
            "type": "object",
            "required": ["tipo_documento"],
            "properties": {
                "tipo_documento": {"type": ["integer", "string"], "description": "Obbligatorio. Codice o nome: " + ", ".join(f"{c} {e}" for c, e in TIPI_DOCUMENTO.items()) + "."},
                "data_da": {"type": "string", "description": "AAAA-MM-GG, inclusa."},
                "data_a": {"type": "string", "description": "AAAA-MM-GG, inclusa l'intera giornata."},
                "id_contatto": {"type": "integer", "description": "ID del cliente o fornitore."},
                "id_ragione_sociale": {"type": "integer", "description": "ID della ragione sociale."},
                "id_deposito": {"type": "integer", "description": "ID del deposito."},
                "numero": {"type": "string", "description": "Numero del documento (contiene, salvo '%' espliciti)."},
                "dettagliato": {"type": "boolean", "description": "true = include le righe di ogni documento."},
                "ordina_per": {"type": "string", "enum": ["data", "numero", "idcontatto", "idragionesociale"], "description": "Default: data e numero crescenti."},
                "direzione": {"type": "string", "enum": ["asc", "desc"], "description": "Con 'ordina_per' (default asc)."},
                "pagina": _PAGINA,
            },
        },
    ),
]

_DISPATCH = {
    "configurazione": _configurazione,
    "cerca_articoli": _cerca_articoli,
    "disponibilita_articolo": _disponibilita_articolo,
    "cerca_clienti": _cerca_clienti,
    "cliente_per_partita_iva": _cliente_per_partita_iva,
    "fedelta_cliente": _fedelta_cliente,
    "elenco_documenti": _elenco_documenti,
}


def _sanitize(message: str) -> str:
    """Rete di sicurezza: se password, secret o token finissero in un messaggio d'errore li maschera."""
    segreti = [os.environ.get("BMAN_PASSWORD"), os.environ.get("BMAN_CLIENT_SECRET"), _memory_token.get("token")]
    for segreto in segreti:
        if segreto and segreto in message:
            message = message.replace(segreto, "***")
    return message


app = Server("bman")


@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return TOOLS


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    handler = _DISPATCH.get(name)
    if handler is None:
        return [types.TextContent(type="text", text=f"Tool sconosciuto: {name}")]
    try:
        result = await handler(arguments or {})
        return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False, default=str))]
    except (ConfigError, BmanError, ValueError) as exc:
        return [types.TextContent(type="text", text=_sanitize(str(exc)))]
    except httpx.RequestError as exc:
        safe = _sanitize(str(exc))
        logger.warning("Tool '%s': Bman irraggiungibile: %s", name, safe)
        return [types.TextContent(type="text", text=f"Impossibile raggiungere Bman: {safe}")]
    except Exception as exc:  # noqa: BLE001
        safe = _sanitize(str(exc))
        logger.warning("Tool '%s' errore: %s", name, safe)
        return [types.TextContent(type="text", text=f"Errore: {safe}")]


async def _run() -> None:
    async with stdio_server() as (read, write):
        await app.run(read, write, app.create_initialization_options())


def main() -> None:
    global SERVER_ID
    parser = argparse.ArgumentParser(description="Server MCP Bman (gestionale, sola lettura)")
    parser.add_argument("--server-id", default="bman", help="ID del server nell'hub (per il file con il token)")
    SERVER_ID = parser.parse_args().server_id
    asyncio.run(_run())


if __name__ == "__main__":
    main()
