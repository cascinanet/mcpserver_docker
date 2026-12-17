"""Server MCP per Bman (gestionale): articoli, giacenze, clienti, punti fedeltà e documenti.

Lettura e scrittura. Usa le "API per gestionali esterni" di Bman (REST, specifica OpenAPI in
https://{dominio}.bman.it/dev/swagger/external/swagger.json). Le scritture (clienti, articoli,
giacenze, ordini, preventivi, documenti, codici fornitore) modificano dati gestionali reali e non
hanno un "annulla": ogni strumento ha l'opzione 'simula', controlla i campi prima dell'invio e non
ripete mai l'invio dopo un errore di rete; BMAN_SOLA_LETTURA=true le disattiva.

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
    BMAN_DEPOSITI        facoltativa: ID dei depositi ("1,2") per giacenza e disponibilità quando la
                         chiamata non li indica (senza depositi l'API darebbe sempre 0)
    BMAN_SOLA_LETTURA    facoltativa: "true" nasconde e rifiuta tutti gli strumenti di scrittura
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
from datetime import datetime
from pathlib import Path

import httpx

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from app.mcp_servers import bman_campi as campi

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

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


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


async def _api(method: str, path: str, *, body=None, params: dict | None = None, form: dict | None = None):
    """'form' = invio multipart/form-data con quei campi di testo (usato solo da PUT /clienti/{id}, la
    cui specifica lo dichiara così); altrimenti il corpo è JSON."""
    cfg = _settings()
    url = f"{_base(cfg['BMAN_DOMINIO'])}/dev{path}"
    params = {k: v for k, v in (params or {}).items() if v is not None}
    token = await _get_token(cfg)
    for tentativo in (1, 2):
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            extra = {"files": {k: (None, v) for k, v in form.items()}} if form is not None else {"json": body}
            resp = await client.request(method, url, params=params or None,
                                        headers={"Authorization": f"Bearer {token}"}, **extra)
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
                        + (f" — {hint}." if hint else "."), status=resp.status_code)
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
    "gruppi_utenti": ("/api/config/gruppiutenti", ()),
    "template_preventivi": ("/api/config/templatepreventivi", ()),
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


# --- scritture --------------------------------------------------------------------------
#
# Ogni operazione modifica dati gestionali REALI e non c'è un "annulla" via API. Per questo:
#  - le chiavi si controllano prima dell'invio (Bman ignora in silenzio quelle che non conosce);
#  - 'simula' = true mostra cosa verrebbe inviato senza inviare nulla;
#  - nessun tentativo automatico dopo un errore di rete: se non si sa se la richiesta è arrivata,
#    si dice chiaramente che l'esito è incerto (un secondo invio potrebbe duplicare un documento);
#  - BMAN_SOLA_LETTURA=true (env) disattiva tutte le scritture senza toccare il codice.

def _sola_lettura() -> bool:
    return os.environ.get("BMAN_SOLA_LETTURA", "").strip().lower() in ("1", "true", "si", "sì", "yes")


def _normalizza(dati, schema, percorso: str = "dati"):
    """Controlla le chiavi di 'dati' sullo schema e le riporta alla grafia esatta dell'API
    (che non distingue maiuscole e minuscole, ma così il messaggio d'errore e la simulazione
    mostrano i nomi veri). Chiavi sconosciute -> errore con l'elenco di quelle ammesse."""
    if schema == "mappa":
        if not isinstance(dati, dict):
            raise ValueError(f"'{percorso}' deve essere un oggetto chiave -> valore.")
        return dati
    if isinstance(schema, campi.Lista):
        if not isinstance(dati, list) or not all(isinstance(x, dict) for x in dati):
            raise ValueError(f"'{percorso}' deve essere una lista di oggetti.")
        return [_normalizza(x, schema.elemento, f"{percorso}[{i}]") for i, x in enumerate(dati)]
    if schema is None:
        return dati
    if not isinstance(dati, dict):
        raise ValueError(f"'{percorso}' deve essere un oggetto.")
    canoniche = {k.lower(): k for k in schema}
    out = {}
    for chiave, valore in dati.items():
        canonica = canoniche.get(str(chiave).lower())
        if canonica is None:
            vicine = [k for k in schema if str(chiave).lower()[:4] and str(chiave).lower()[:4] in k.lower()][:8]
            raise ValueError(
                f"Campo sconosciuto in '{percorso}': '{chiave}'. Bman ignorerebbe in silenzio un campo che non conosce, "
                + (f"quindi l'operazione non verrebbe eseguita come previsto. Forse intendevi: {', '.join(vicine)}. " if vicine else "")
                + f"Campi ammessi: {', '.join(schema)}.")
        if valore is None:
            continue  # null = "non indicato"; per Bman equivale a non inviare il campo
        out[canonica] = _normalizza(valore, schema[canonica], f"{percorso}.{canonica}")
    return out


def _numero(valore, nome: str, *, minimo: float | None = None, strettamente_positivo: bool = False) -> float:
    if isinstance(valore, bool) or not isinstance(valore, (int, float)):
        raise ValueError(f"'{nome}' deve essere un numero.")
    if strettamente_positivo and valore <= 0:
        raise ValueError(f"'{nome}' deve essere maggiore di zero.")
    if minimo is not None and valore < minimo:
        raise ValueError(f"'{nome}' non può essere minore di {minimo:g}.")
    return valore


def _intero(valore, nome: str) -> int:
    if isinstance(valore, bool) or not isinstance(valore, (int, float, str)) or not str(valore).lstrip("-").isdigit():
        raise ValueError(f"'{nome}' deve essere un numero intero.")
    return int(valore)


def _data_ora(valore, nome: str) -> None:
    try:
        datetime.fromisoformat(str(valore).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"'{nome}' deve essere una data in formato ISO, es. 2026-12-31 o 2026-12-31T10:30:00.") from None


def _richiedi(dati: dict, *chiavi: str) -> None:
    mancanti = [k for k in chiavi if dati.get(k) in (None, "")]
    if mancanti:
        raise ValueError(f"Mancano campi obbligatori in 'dati': {', '.join(mancanti)}.")


def _righe_valide(righe, nome: str, *, chiave_qt: str = "qt", descrizione_obbligatoria: bool = False) -> None:
    if not righe:
        raise ValueError(f"'{nome}' deve contenere almeno una riga.")
    for i, r in enumerate(righe):
        _numero(r.get(chiave_qt), f"{nome}[{i}].{chiave_qt}", strettamente_positivo=True)
        if not (r.get("codice") or r.get("idAnagrafica")):
            raise ValueError(f"'{nome}[{i}]': indica 'codice' oppure 'idAnagrafica'.")
        if descrizione_obbligatoria and not r.get("descrizione"):
            raise ValueError(f"'{nome}[{i}].descrizione' è obbligatoria.")


async def _esegui(args: dict, metodo: str, path: str, corpo, *, riepilogo):
    """Invia (o, con 'simula', mostra soltanto) la richiesta di scrittura."""
    if args.get("simula"):
        return {"simulazione": True, "inviato": False, "richiesta": f"{metodo} {path}", "corpo": corpo,
                "nota": "Nessuna modifica fatta in Bman. Richiama lo strumento senza 'simula' per eseguire davvero."}
    risposta = await _api(metodo, path, body=corpo)
    return {"eseguito": True, **riepilogo(risposta)}


def _dati(args: dict, schema, *, nome: str = "dati") -> dict:
    grezzo = args.get(nome)
    if not isinstance(grezzo, dict) or not grezzo:
        raise ValueError(f"Serve '{nome}': un oggetto con i campi da scrivere (nomi dei campi dell'API Bman).")
    return _normalizza(grezzo, schema, nome)


async def _rettifica_giacenza(args: dict) -> dict:
    if args.get("id_articolo") is None or args.get("id_deposito") is None:
        raise ValueError("Servono 'id_articolo' e 'id_deposito'.")
    corpo = {"idAnagrafica": _intero(args["id_articolo"], "id_articolo"),
             "idDeposito": _intero(args["id_deposito"], "id_deposito")}
    modalita = [n for n in ("nuova_qt", "seriali_da_aggiungere", "seriali_da_rimuovere") if args.get(n) not in (None, [], "")]
    if not modalita:
        raise ValueError("Indica 'nuova_qt' (articoli normali o con varianti) oppure i seriali da aggiungere/rimuovere.")
    if "nuova_qt" in modalita and len(modalita) > 1:
        raise ValueError("'nuova_qt' non si combina con i seriali: sono articoli di tipo diverso.")
    if "nuova_qt" in modalita:
        corpo["nuovaQt"] = _numero(args["nuova_qt"], "nuova_qt", minimo=0)
    for src, dst in (("seriali_da_aggiungere", "serialiDaAggiungere"), ("seriali_da_rimuovere", "serialiDaRimuovere")):
        if args.get(src):
            if not isinstance(args[src], list) or not all(isinstance(x, str) and x.strip() for x in args[src]):
                raise ValueError(f"'{src}' deve essere una lista di numeri di serie (testo).")
            corpo[dst] = [x.strip() for x in args[src]]
    if args.get("id_variante"):
        corpo["idAnagraficaVariante"] = _intero(args["id_variante"], "id_variante")
    elif args.get("valori_varianti"):
        corpo["valoriVarianti"] = _normalizza(args["valori_varianti"], campi.Lista({"variante": None, "varianteValore": None}), "valori_varianti")

    def riepilogo(r):
        righe = (r or {}).get("righe") or []
        return {"righe_modificate": [{"id_riga_giacenza": x.get("idArticolo"), "seriale": x.get("seriale"),
                                      "qt_prima": x.get("vecchiaQt"), "qt_dopo": x.get("nuovaQt")} for x in righe]}
    return await _esegui(args, "POST", "/anag/rettificaGiacenza", corpo, riepilogo=riepilogo)


async def _crea_cliente(args: dict) -> dict:
    _rifiuta_campi_di_sistema(args)
    dati = _dati(args, campi.CLIENTE)
    if not any(dati.get(k) for k in ("ragioneSociale", "nome", "cognome")):
        raise ValueError("Per creare un cliente indica almeno 'ragioneSociale' oppure 'nome'/'cognome'.")
    return await _esegui(args, "POST", "/clienti", dati, riepilogo=lambda r: {"cliente": _riassunto_cliente(r or {})})


def _rifiuta_campi_di_sistema(args: dict) -> None:
    grezzo = args.get("dati")
    if isinstance(grezzo, dict):
        vietati = [k for k in grezzo if str(k).lower() in campi.CLIENTE_SOLO_SISTEMA]
        if vietati:
            raise ValueError(f"I campi {', '.join(vietati)} li gestisce Bman e non si modificano con le API "
                             "(per l'ID del cliente usa 'id_cliente').")


async def _aggiorna_cliente(args: dict) -> dict:
    if args.get("id_cliente") is None:
        raise ValueError("Serve 'id_cliente' (vedi cerca_clienti).")
    id_cliente = _intero(args["id_cliente"], "id_cliente")
    _rifiuta_campi_di_sistema(args)
    dati = _dati(args, campi.CLIENTE)
    if not dati:
        raise ValueError("Indica almeno un campo da modificare in 'dati'.")
    # Aggiornamento parziale: solo i campi indicati e non nulli sovrascrivono quelli esistenti.
    # La specifica dichiara il corpo come multipart/form-data con un campo 'cliente', ma il testo
    # parla di "JSON inviato": si prova il JSON e, solo se Bman risponde 415 (formato non
    # supportato, quindi nulla è stato elaborato), si ripete come multipart.
    path = f"/clienti/{id_cliente}"
    if args.get("simula"):
        return await _esegui(args, "PUT", path, dati, riepilogo=lambda r: {})
    try:
        risposta = await _api("PUT", path, body=dati)
    except BmanError as exc:
        if exc.status != 415:
            raise
        risposta = await _api("PUT", path, form={"cliente": json.dumps(dati, ensure_ascii=False)})
    return {"eseguito": True, "cliente": _riassunto_cliente(risposta or {})}


async def _crea_articolo(args: dict) -> dict:
    dati = _dati(args, campi.ARTICOLO_CREA)
    _richiedi(dati, "codice")
    if "tipoArt" not in dati:
        raise ValueError("Indica 'tipoArt': 0 normale, 1 seriale, 5 con varianti, 10 servizio, 11 contratto.")
    if _intero(dati["tipoArt"], "tipoArt") not in (0, 1, 5, 10, 11):
        raise ValueError("'tipoArt' non supportato in creazione: ammessi 0 normale, 1 seriale, 5 con varianti, 10 servizio, 11 contratto.")
    if not (dati.get("idDeposito") or dati.get("deposito")):
        raise ValueError("Indica 'idDeposito' (o 'deposito' per nome): serve per la giacenza iniziale.")
    for nome in ("prza", "przb", "przc", "qt"):
        if nome in dati:
            _numero(dati[nome], nome, minimo=0)
    return await _esegui(args, "POST", "/anag/insertAnagrafica", dati, riepilogo=lambda r: {"id_articolo": r})


async def _aggiorna_articolo(args: dict) -> dict:
    if args.get("id_articolo") is None:
        raise ValueError("Serve 'id_articolo' (vedi cerca_articoli).")
    dati = _dati(args, campi.ARTICOLO_AGGIORNA)
    dati.pop("idAnagrafica", None)
    if not dati:
        raise ValueError("Indica almeno un campo da modificare in 'dati'.")
    corpo = {"idAnagrafica": _intero(args["id_articolo"], "id_articolo"), **dati}
    for nome in ("prza", "przb", "przc"):
        if nome in corpo:
            _numero(corpo[nome], nome, minimo=0)
    r = await _esegui(args, "POST", "/anag/updateAnagrafica", corpo, riepilogo=lambda r: {"id_articolo": r})
    if r.get("eseguito"):
        r["attenzione"] = ("Le liste (codici aggiuntivi, foto, tag, prezzi e provvigioni per listino) sostituiscono per intero "
                           "quelle presenti. Giacenze: usa 'rettifica_giacenza', non si modificano da qui.")
    return r


async def _codice_fornitore(args: dict) -> dict:
    azione = (args.get("azione") or "").strip().lower()
    if azione not in ("salva", "elimina"):
        raise ValueError("'azione' deve essere 'salva' o 'elimina'.")
    if args.get("id_articolo") is None or args.get("id_fornitore") is None:
        raise ValueError("Servono 'id_articolo' e 'id_fornitore'.")
    corpo = {"idAnagrafica": _intero(args["id_articolo"], "id_articolo"), "idFornitore": _intero(args["id_fornitore"], "id_fornitore")}
    if azione == "salva":
        if not args.get("codice_fornitore"):
            raise ValueError("Per salvare serve 'codice_fornitore'.")
        corpo["codiceFornitore"] = str(args["codice_fornitore"]).strip()
        corpo["qtConfezione"] = _numero(args.get("qt_confezione", 1), "qt_confezione", strettamente_positivo=True)
        corpo["prezzoAcquistoFornitore"] = _numero(args.get("prezzo_acquisto", 0), "prezzo_acquisto", minimo=0)
        path = "/anag/insertUpdateFornitore"
    else:
        if args.get("codice_fornitore"):
            corpo["codiceFornitore"] = str(args["codice_fornitore"]).strip()
        path = "/anag/deleteFornitore"
    avviso = None if corpo.get("codiceFornitore") or azione == "salva" else \
        "Senza 'codice_fornitore' vengono eliminati TUTTI i codici di questo articolo per questo fornitore."
    r = await _esegui(args, "POST", path, corpo, riepilogo=lambda r: {"azione": azione, "esito": r})
    if avviso:
        r["avviso"] = avviso
    return r


def _controlla_carrello(dati: dict, preventivo: bool) -> None:
    _richiedi(dati, "riferimento", "idGruppoOrdine", "comprezzi")
    if _intero(dati["comprezzi"], "comprezzi") not in (1, 2):
        raise ValueError("'comprezzi' deve essere 1 (prezzi ivati) o 2 (prezzi netti).")
    if not (dati.get("cliID") or dati.get("cliCodFiscale") or dati.get("cliPIva") or dati.get("cliEmail")):
        raise ValueError("Indica il cliente: 'cliID' (consigliato) oppure codice fiscale, partita IVA o email; "
                         "se non esiste, Bman lo crea con i dati 'cli...' indicati.")
    _righe_valide(dati.get("oggetti"), "oggetti", descrizione_obbligatoria=True)
    prezzo = "prezzoIvato" if dati["comprezzi"] == 1 else "prezzoNetto"
    for i, r in enumerate(dati["oggetti"]):
        if r.get(prezzo) is not None:
            _numero(r[prezzo], f"oggetti[{i}].{prezzo}", minimo=0)
    for nome in ("dataOrdine", "dataScadenzaPreventivo"):
        if dati.get(nome):
            _data_ora(dati[nome], nome)
    if preventivo and not dati.get("dataScadenzaPreventivo"):
        raise ValueError("Per un preventivo serve 'dataScadenzaPreventivo'.")


async def _crea_ordine(args: dict) -> dict:
    tipo = (args.get("tipo") or "ordine").strip().lower()
    if tipo not in ("ordine", "preventivo"):
        raise ValueError("'tipo' deve essere 'ordine' o 'preventivo'.")
    dati = _dati(args, campi.ORDINE)
    _controlla_carrello(dati, preventivo=tipo == "preventivo")
    # Per Bman l'invio dell'email al cliente è attivo di default: qui è spento, salvo richiesta esplicita.
    dati.setdefault("inviaMailOrdine", False)
    path = "/documents/createorder" if tipo == "ordine" else "/documents/createquotation"
    return await _esegui(args, "POST", path, dati, riepilogo=lambda r: {"tipo": tipo, "id_documento": (r or {}).get("idOrdine"),
        "nota": "Bman ha avviato in automatico le notifiche webhook e la generazione del PDF."
                + (" L'email al cliente è stata inviata." if dati.get("inviaMailOrdine") else " Email al cliente non inviata.")})


async def _crea_documento(args: dict) -> dict:
    dati = _dati(args, campi.DOCUMENTO)
    _richiedi(dati, "tipoDocumento", "idUtente", "idDeposito", "idRagione", "comePrezzi")
    _intero(dati["tipoDocumento"], "tipoDocumento")
    if _intero(dati["comePrezzi"], "comePrezzi") not in (1, 2):
        raise ValueError("'comePrezzi' deve essere 1 (prezzi ivati) o 2 (prezzi netti).")
    if not dati.get("righe"):
        raise ValueError("'righe' deve contenere almeno una riga.")
    for i, r in enumerate(dati["righe"]):
        _numero(r.get("qt"), f"righe[{i}].qt", strettamente_positivo=True)
        if r.get("codice") == "INTERNAL_CODE":
            if not r.get("descrizione") or r.get("prezzo") is None or not r.get("idIva"):
                raise ValueError(f"'righe[{i}]': una voce libera (INTERNAL_CODE) richiede descrizione, prezzo e idIva.")
        elif not (r.get("codice") or r.get("idAnagrafica")):
            raise ValueError(f"'righe[{i}]': indica 'codice' oppure 'idAnagrafica'.")
        if r.get("prezzo") is not None:
            _numero(r["prezzo"], f"righe[{i}].prezzo", minimo=0)
    return await _esegui(args, "POST", "/documents/createdocument", dati,
                         riepilogo=lambda r: {"id_documento": (r or {}).get("idDocumento")})


async def _crea_ordine_fornitore(args: dict) -> dict:
    dati = _dati(args, campi.ORDINE_FORNITORE)
    _richiedi(dati, "idGruppoOrdine")
    if not (dati.get("idFornitore") or dati.get("fornitore")):
        raise ValueError("Indica il fornitore: 'idFornitore' (consigliato) oppure i dati in 'fornitore' (se non esiste, Bman lo crea).")
    _righe_valide(dati.get("righe"), "righe")
    for i, r in enumerate(dati["righe"]):
        if r.get("prezzoAcquisto") is not None:
            _numero(r["prezzoAcquisto"], f"righe[{i}].prezzoAcquisto", minimo=0)
    if dati.get("dataOrdine"):
        _data_ora(dati["dataOrdine"], "dataOrdine")
    return await _esegui(args, "POST", "/documents/createsupplierorder", dati, riepilogo=lambda r: {
        "id_ordine": (r or {}).get("idOrdine"), "id_fornitore": (r or {}).get("idFornitore"),
        "nota": "L'ordine è numerato e inviato; a Bman non risulta nessuna email al fornitore né il PDF."})


_COME_RATE = {"auto": "Auto", "manuale": "Manuale", "segna_come_pagata": "SegnaComePagata",
              "abbuono": "Abbuono", "storno": "Storno"}


async def _crea_rate(args: dict) -> dict:
    come = _COME_RATE.get(str(args.get("come") or "").strip().lower())
    if come is None:
        raise ValueError(f"'come' deve essere uno tra: {', '.join(_COME_RATE)}.")
    if args.get("id_documento") is None or args.get("tipo_documento") is None:
        raise ValueError("Servono 'id_documento' e 'tipo_documento' (vedi elenco_documenti).")
    corpo = {"idDocumento": _intero(args["id_documento"], "id_documento"),
             "tipoDocumento": _tipo_documento(args["tipo_documento"]), "come": come}
    if args.get("importo") is not None:
        corpo["importo"] = _numero(args["importo"], "importo", strettamente_positivo=True)
    for src, dst in (("id_modalita_pagamento", "idModalitaPagamento"), ("id_cassa", "idCassa"),
                     ("id_conto_corrente", "idContoCorrente"), ("id_gruppo_scadenze", "idGruppoScadenze")):
        if args.get(src) is not None:
            corpo[dst] = _intero(args[src], src)
    for src, dst in (("data_scadenza", "dataScadenza"), ("data_pagamento", "dataPagamento")):
        if args.get(src):
            _data_ora(args[src], src)
            corpo[dst] = args[src]
    if come in ("Manuale", "SegnaComePagata") and not corpo.get("dataScadenza"):
        raise ValueError(f"Con come='{args['come']}' serve 'data_scadenza'.")
    if args.get("pagata") is not None:
        if come != "Manuale":
            raise ValueError("'pagata' vale solo con come='manuale'.")
        corpo["pagata"] = bool(args["pagata"])
    if come == "Storno":
        ids = args.get("id_rate_da_stornare")
        if not isinstance(ids, list) or not ids:
            raise ValueError("Con come='storno' serve 'id_rate_da_stornare': gli ID delle rate non pagate dei documenti speculari.")
        corpo["idRateDaStornare"] = [_intero(x, "id_rate_da_stornare") for x in ids]
    elif args.get("id_rate_da_stornare"):
        raise ValueError("'id_rate_da_stornare' vale solo con come='storno'.")
    return await _esegui(args, "POST", "/documents/crearate", corpo, riepilogo=lambda r: {
        "id_rate": (r or {}).get("idRate"), "id_rate_residue": (r or {}).get("idRateResidue"),
        "importo_stornato": (r or {}).get("importoStornato")})


def _pagamenti(args: dict) -> list[dict] | None:
    """Pagamenti con i nomi dell'API. Cassa e conto corrente valgono -1 quando non servono (non 0,
    che per Bman è un ID): se mancano si mettono a -1, così come idPos a 0 (nessun POS)."""
    if args.get("pagamenti") in (None, []):
        return None
    pagamenti = _normalizza(args["pagamenti"], campi.PAGAMENTI, "pagamenti")
    for i, p in enumerate(pagamenti):
        if p.get("idModalita") is None:
            raise ValueError(f"'pagamenti[{i}].idModalita' è obbligatorio (vedi configurazione tipo='modalita_pagamento'; "
                             "-11 = non riscosso, -5 = buono di reso).")
        _intero(p["idModalita"], f"pagamenti[{i}].idModalita")
        if p.get("importo") is None:
            if i != len(pagamenti) - 1:
                raise ValueError(f"'pagamenti[{i}].importo' si può omettere solo nell'ultimo pagamento (vale il residuo).")
        else:
            _numero(p["importo"], f"pagamenti[{i}].importo", minimo=0)
        p.setdefault("idCassa", -1)
        p.setdefault("idCc", -1)
        p.setdefault("idPos", 0)
    return pagamenti


def _corpo_finalizza(args: dict) -> dict:
    if args.get("id_documento") is None or args.get("id_utente") is None:
        raise ValueError("Servono 'id_documento' e 'id_utente' (l'utente a cui nome si registra il movimento di magazzino).")
    return {"idDocumento": _intero(args["id_documento"], "id_documento"), "idUtente": _intero(args["id_utente"], "id_utente")}


def _passi(r: dict) -> dict:
    return {"passi_non_eseguiti": r.get("passiNonEseguiti") or None}


async def _finalizza_documento(args: dict) -> dict:
    corpo = _corpo_finalizza(args)
    for src, dst in (("numero_documento_fornitore", "numeroDocumentoFornitore"), ("causale", "causale")):
        if args.get(src):
            corpo[dst] = str(args[src]).strip()
    if args.get("data_documento_fornitore"):
        _data_ora(args["data_documento_fornitore"], "data_documento_fornitore")
        corpo["dataDocumentoFornitore"] = args["data_documento_fornitore"]
    for src, dst in (("continua_senza_codice_fiscale", "continuaSenzaCodiceFiscale"), ("continua_senza_rate", "continuaSenzaRate")):
        if args.get(src) is not None:
            corpo[dst] = bool(args[src])
    pagamenti = _pagamenti(args)
    if pagamenti:
        corpo["pagamenti"] = pagamenti

    def riepilogo(r):
        r = r or {}
        return {"id_documento": r.get("idDocumento"), "tipo": TIPI_DOCUMENTO.get(r.get("tipoDocumento"), r.get("tipoDocumento")),
                "numero": r.get("strNumero") or r.get("numero"), "data": r.get("dataDoc"), "protocollo": r.get("protocollo") or None,
                "magazzino_movimentato": r.get("esito"), "id_operazione_magazzino": r.get("idOperazione"), **_passi(r)}
    return await _esegui(args, "POST", "/documents/finalizedocument", corpo, riepilogo=riepilogo)


async def _finalizza_vendita(args: dict) -> dict:
    corpo = _corpo_finalizza(args)
    pagamenti = _pagamenti(args)
    if pagamenti:
        corpo["pagamenti"] = pagamenti
    for src, dst in (("id_cassa_emissione", "idCassaEmissione"), ("id_deposito_scambio", "idDepositoScambio")):
        if args.get(src) is not None:
            corpo[dst] = _intero(args[src], src)

    def riepilogo(r):
        r = r or {}
        out = {"id_documento": r.get("idDocumento"), "tipo": TIPI_DOCUMENTO.get(r.get("tipoDocumento"), r.get("tipoDocumento")),
               "numero": r.get("strNumero") or r.get("numero"), "data": r.get("dataDoc"),
               "magazzino_movimentato": r.get("esito"), "id_operazione_magazzino": r.get("idOperazione"),
               "id_buoni_reso": r.get("idBuoniReso") or None, **_passi(r)}
        if r.get("errore"):
            out["attenzione"] = (f"Pagamento non riuscito: {r['errore']} (cassa/conto {r.get('intErrore')}). Il documento è "
                                 "comunque numerato e il magazzino movimentato, ma senza rata: crearla con crea_rate.")
        return out
    return await _esegui(args, "POST", "/documents/finalizesale", corpo, riepilogo=riepilogo)


async def _crea_ordine_tra_depositi(args: dict) -> dict:
    dati = _dati(args, campi.ORDINE_TRA_DEPOSITI)
    _richiedi(dati, "idGruppoMittente", "idGruppoDestinatario")
    if not dati.get("idRighe") or not isinstance(dati["idRighe"], list):
        raise ValueError("'idRighe' deve essere la lista degli ID delle righe d'ordine da copiare.")
    quantita = dati.get("righeQuantita")
    if not isinstance(quantita, dict) or {str(k) for k in quantita} != {str(i) for i in dati["idRighe"]}:
        raise ValueError("'righeQuantita' deve avere una quantità per ciascuna riga di 'idRighe' (chiave = ID riga).")
    for k, v in quantita.items():
        _numero(v, f"righeQuantita[{k}]", strettamente_positivo=True)
    return await _esegui(args, "POST", "/documents/createorderdeposito", dati,
                         riepilogo=lambda r: {"id_ordine": (r or {}).get("idOrdine")})


_PAGINA = {"type": "integer", "description": "Numero della pagina, da 1 (default 1)."}

_AVVISO = ("ATTENZIONE: scrive dati REALI nel gestionale e non si può annullare via API. Chiedi conferma "
           "all'utente prima di eseguire; con simula=true mostra cosa verrebbe inviato senza modificare nulla.")
_SIMULA = {"type": "boolean", "description": "true = controlla e mostra la richiesta senza inviarla a Bman (nessuna modifica)."}

TOOLS = [
    types.Tool(
        name="configurazione",
        description="Dati di riferimento del negozio Bman: depositi, gruppi di utenti (gli ID da usare come idGruppoOrdine, "
                    "idGruppoMittente e idGruppoDestinatario negli ordini), template dei preventivi, categorie, etichette dei campi opzionali "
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

    types.Tool(
        name="rettifica_giacenza",
        description="Corregge la giacenza REALE di un articolo su un deposito, portandola al valore indicato (non è una differenza) "
                    "e registrando il movimento di magazzino. Per gli articoli seriali si aggiungono o tolgono seriali specifici. "
                    "Una chiamata corregge una sola riga: per gli articoli con varianti indica la combinazione. " + _AVVISO,
        inputSchema={
            "type": "object",
            "required": ["id_articolo", "id_deposito"],
            "properties": {
                "id_articolo": {"type": "integer", "description": "ID dell'articolo."},
                "id_deposito": {"type": "integer", "description": "ID del deposito."},
                "nuova_qt": {"type": "number", "description": "Nuova giacenza reale ASSOLUTA (articoli normali e con varianti), >= 0."},
                "id_variante": {"type": "integer", "description": "Solo articoli con varianti: ID della combinazione (ha la precedenza su valori_varianti)."},
                "valori_varianti": {"type": "array", "description": "Solo articoli con varianti: la combinazione per nome.",
                                    "items": {"type": "object", "properties": {"variante": {"type": "string", "description": "es. Colore"}, "varianteValore": {"type": "string", "description": "es. Rosso"}}}},
                "seriali_da_aggiungere": {"type": "array", "items": {"type": "string"}, "description": "Solo articoli seriali: numeri di serie da aggiungere (quantità 1)."},
                "seriali_da_rimuovere": {"type": "array", "items": {"type": "string"}, "description": "Solo articoli seriali: numeri di serie da rimuovere (un seriale inesistente dà errore)."},
                "simula": _SIMULA,
            },
        },
    ),
    types.Tool(
        name="crea_cliente",
        description="Crea un cliente (o contatto) in Bman. 'dati' usa i nomi dei campi dell'API: tipoCli (0 privato, 1 azienda), "
                    "ragioneSociale, nome, cognome, indirizzo, civico, cap, comune, provincia (sigla), nazione, telefono1, cellulare, email1, pec, "
                    "codicefiscale, partitaiva, codiceFattElettronica, note, tipo (0 cliente, 1 fornitore, 2 generico, 3 lead)... "
                    "Prima controlla con cliente_per_partita_iva che non esista già. " + _AVVISO,
        inputSchema={"type": "object", "required": ["dati"], "properties": {
            "dati": {"type": "object", "description": "Campi del cliente, con i nomi dell'API Bman (un nome sbagliato dà errore)."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="aggiorna_cliente",
        description="Modifica un cliente esistente: solo i campi indicati in 'dati' (non nulli) sovrascrivono quelli attuali, gli altri restano. "
                    "Stessi nomi di campo di crea_cliente. Punti fedeltà e dati di sistema non si modificano. " + _AVVISO,
        inputSchema={"type": "object", "required": ["id_cliente", "dati"], "properties": {
            "id_cliente": {"type": "integer", "description": "ID del cliente (vedi cerca_clienti)."},
            "dati": {"type": "object", "description": "Solo i campi da cambiare, con i nomi dell'API Bman."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="crea_articolo",
        description="Crea un articolo (normale, seriale, con varianti, servizio, contratto) con prezzi, categorie, codici e giacenza iniziale. "
                    "'dati' usa i nomi dei campi dell'API: codice, tipoArt (0 normale, 1 seriale, 5 con varianti, 10 servizio, 11 contratto), "
                    "idDeposito (obbligatorio, per la giacenza iniziale), qt, prza (acquisto), przc (vendita IVA esclusa), iva (codice aliquota "
                    "come nel negozio, es. IVA22), strCategoria1..10 (per nome, create se mancano), opzionale1..25, descrizioneHtml, unitaDiMisura, "
                    "tags, arrFoto (solo https), codiciAggiuntivi, prezziPerListino, varianti, seriali, bmanShop, ecommerce... " + _AVVISO,
        inputSchema={"type": "object", "required": ["dati"], "properties": {
            "dati": {"type": "object", "description": "Campi dell'articolo, con i nomi dell'API Bman (un nome sbagliato dà errore)."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="aggiorna_articolo",
        description="Modifica un articolo esistente. Stessi campi di crea_articolo (più idAttributo, idIva, idCategoriaSconto, ...). "
                    "Attenzione: le liste (codiciAggiuntivi, arrFoto, tags, prezziPerListino, provvigioniPerListino) SOSTITUISCONO per intero quelle "
                    "attuali: per aggiungere un tag, rimanda anche quelli esistenti. La giacenza non si cambia da qui (usa rettifica_giacenza). " + _AVVISO,
        inputSchema={"type": "object", "required": ["id_articolo", "dati"], "properties": {
            "id_articolo": {"type": "integer", "description": "ID dell'articolo (vedi cerca_articoli)."},
            "dati": {"type": "object", "description": "Solo i campi da cambiare, con i nomi dell'API Bman."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="codice_fornitore",
        description="Salva (crea o aggiorna) o elimina il codice con cui un fornitore fornisce un articolo, con quantità per confezione e prezzo di acquisto. "
                    "Eliminando senza 'codice_fornitore' si cancellano TUTTI i codici di quella coppia articolo/fornitore. " + _AVVISO,
        inputSchema={"type": "object", "required": ["azione", "id_articolo", "id_fornitore"], "properties": {
            "azione": {"type": "string", "enum": ["salva", "elimina"]},
            "id_articolo": {"type": "integer"}, "id_fornitore": {"type": "integer", "description": "ID del fornitore (contatto)."},
            "codice_fornitore": {"type": "string", "description": "Codice presso il fornitore (obbligatorio per 'salva')."},
            "qt_confezione": {"type": "number", "description": "Quantità per confezione (default 1)."},
            "prezzo_acquisto": {"type": "number", "description": "Prezzo di acquisto presso il fornitore (default 0)."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="crea_ordine",
        description="Crea un ordine cliente (o un preventivo, con tipo='preventivo') completo: intestazione, righe, spedizione e pagamento; impegna "
                    "le quantità a magazzino e avvia webhook e PDF. L'email al cliente NON viene inviata, salvo 'inviaMailOrdine': true. "
                    "'dati': riferimento*, idGruppoOrdine* (deposito che riceve), comprezzi* (1 prezzi ivati, 2 netti), cliID (o cliCodFiscale/cliPIva/cliEmail "
                    "e dati cli...: il cliente viene creato se manca), oggetti* (righe: codice o idAnagrafica, descrizione*, qt, prezzoIvato/prezzoNetto, iva), "
                    "idModalitaPagamento, statoPagamento (1 non pagato, 2 pagato), spedizione... (spedizioneIDSede, spedizioneNome...), note, noteInterne, "
                    "dataScadenzaPreventivo (obbligatoria per i preventivi), idTemplatePreventivo (solo preventivi: vedi configurazione "
                    "tipo='template_preventivi'), nonImpegnareArticoli. Gli ID per idGruppoOrdine: configurazione tipo='gruppi_utenti'. " + _AVVISO,
        inputSchema={"type": "object", "required": ["dati"], "properties": {
            "tipo": {"type": "string", "enum": ["ordine", "preventivo"], "description": "Default ordine."},
            "dati": {"type": "object", "description": "Il carrello, con i nomi dei campi dell'API Bman."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="crea_documento",
        description="Crea un documento contabile o di magazzino (scontrino, fattura, DDT, nota di credito, carico, reso...: non ordini né preventivi, per quelli usa crea_ordine). "
                    "'dati': tipoDocumento* (vedi elenco_documenti per i codici), idUtente*, idDeposito*, idRagione*, idDestinatario (cliente o fornitore; obbligatorio "
                    "tranne scontrino, vendita non contabilizzata e carico), comePrezzi* (1 ivati, 2 netti), idNumerazione, fattElettr, righe* (codice o idAnagrafica, qt > 0, "
                    "prezzo, scontoPerc, idIva; voce libera = codice INTERNAL_CODE con descrizione, prezzo e idIva). Gli ID si trovano con 'configurazione'. " + _AVVISO,
        inputSchema={"type": "object", "required": ["dati"], "properties": {
            "dati": {"type": "object", "description": "Il documento, con i nomi dei campi dell'API Bman."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="crea_ordine_fornitore",
        description="Crea un ordine a fornitore (viene numerato e portato allo stato inviato; nessuna email al fornitore). "
                    "'dati': idGruppoOrdine* (deposito che ordina e riceve), idFornitore (o i dati in 'fornitore': viene cercato per CF, P.IVA o email, "
                    "creato se manca), righe* (idAnagrafica o codice, qt, prezzoAcquisto facoltativo, scontoPerc), riferimento, dataOrdine, note, noteInterne. " + _AVVISO,
        inputSchema={"type": "object", "required": ["dati"], "properties": {
            "dati": {"type": "object", "description": "L'ordine, con i nomi dei campi dell'API Bman."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="crea_ordine_tra_depositi",
        description="Crea un ordine di trasferimento tra depositi copiando righe d'ordine esistenti con le quantità indicate. "
                    "'dati': idGruppoMittente*, idGruppoDestinatario*, idRighe* (ID delle righe d'ordine da copiare), righeQuantita* "
                    "(oggetto ID riga -> quantità esatta, una per ogni riga), idUtente. " + _AVVISO,
        inputSchema={"type": "object", "required": ["dati"], "properties": {
            "dati": {"type": "object", "description": "L'ordine, con i nomi dei campi dell'API Bman."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="finalizza_documento",
        description="Finalizza (chiude) un documento già creato: fattura, DDT, nota di credito, ricevuta fiscale e i corrispondenti "
                    "passivi. Assegna numero e data DEFINITIVI, scrive totali, movimenta il magazzino e aggiorna i collegamenti (DDT "
                    "fatturati, seriali). Scontrini, corrispettivi, carichi, resi, danneggiamenti e scambi si chiudono con "
                    "finalizza_vendita. Per fatture e note di credito servono prima le rate (crea_rate), salvo continua_senza_rate. " + _AVVISO,
        inputSchema={"type": "object", "required": ["id_documento", "id_utente"], "properties": {
            "id_documento": {"type": "integer", "description": "ID del documento da finalizzare (es. da crea_documento)."},
            "id_utente": {"type": "integer", "description": "ID dell'utente che finalizza: il movimento di magazzino va a suo nome, nel suo deposito."},
            "numero_documento_fornitore": {"type": "string", "description": "Solo passivi: numero del documento del fornitore (obbligatorio se non già salvato)."},
            "data_documento_fornitore": {"type": "string", "description": "Solo passivi: data ISO del documento del fornitore."},
            "causale": {"type": "string", "description": "Causale del documento (fatture, DDT, note di credito)."},
            "continua_senza_codice_fiscale": {"type": "boolean", "description": "true = chiude la fattura anche se il cliente/fornitore italiano non ha codice fiscale."},
            "continua_senza_rate": {"type": "boolean", "description": "true = chiude anche se le rate non coprono il totale (o non ci sono)."},
            "pagamenti": {"type": "array", "description": "Solo ricevuta fiscale e nota di credito semplificata: come in finalizza_vendita.",
                          "items": {"type": "object"}},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="finalizza_vendita",
        description="Chiude una vendita o un movimento di magazzino già creato: scontrino, corrispettivo, vendita senza documento, carico, "
                    "reso, reso corrispettivo, reso cliente senza documento, reso a fornitore, danneggiamenti, scambio. Assegna numero e data "
                    "DEFINITIVI, movimenta il magazzino, crea rate e pagamenti e accredita i punti fedeltà. Per scontrino, corrispettivo, "
                    "vendita senza documento e carico i pagamenti devono coprire il totale. " + _AVVISO,
        inputSchema={"type": "object", "required": ["id_documento", "id_utente"], "properties": {
            "id_documento": {"type": "integer", "description": "ID del documento da chiudere (es. da crea_documento)."},
            "id_utente": {"type": "integer", "description": "ID dell'utente che chiude: il movimento di magazzino va a suo nome, nel suo deposito."},
            "pagamenti": {"type": "array", "description": "Un elemento per modalità di pagamento, con i nomi dell'API: idModalita* (vedi configurazione "
                                                          "tipo='modalita_pagamento'; -11 non riscosso, -5 buono di reso), importo (omettibile solo "
                                                          "nell'ultimo: vale il residuo), idCassa (contanti), idCc (conto corrente), idPos, rispostaPos, "
                                                          "modalitaPagamento. Sostituiscono i pagamenti già presenti. Per i resi uno solo; per reso a "
                                                          "fornitore, danneggiamenti e scambio può restare vuoto.",
                          "items": {"type": "object"}},
            "id_cassa_emissione": {"type": "integer", "description": "ID della cassa che emette il documento (arrotondamenti del resto in contanti)."},
            "id_deposito_scambio": {"type": "integer", "description": "Solo scambio: ID del deposito che riceve la merce."},
            "simula": _SIMULA}},
    ),
    types.Tool(
        name="crea_rate",
        description="Crea le rate di pagamento di un documento già esistente (fattura, nota di credito, ...; non ordini né preventivi). "
                    "Modi: 'auto' (dal gruppo scadenze), 'manuale' (una rata, eventualmente già pagata), 'segna_come_pagata' "
                    "(una rata che salda il dovuto), 'abbuono' (salda con la modalità abbuono, senza movimento di cassa; importo "
                    "facoltativo, default il residuo), 'storno' (compensa con le rate non pagate dei documenti speculari). "
                    "Gli ID di modalità di pagamento e conti correnti si trovano con 'configurazione'. " + _AVVISO,
        inputSchema={"type": "object", "required": ["come", "id_documento", "tipo_documento"], "properties": {
            "come": {"type": "string", "enum": list(_COME_RATE), "description": "Modo di creazione delle rate."},
            "id_documento": {"type": "integer", "description": "ID del documento (vedi elenco_documenti)."},
            "tipo_documento": {"type": ["integer", "string"], "description": "Codice o nome del tipo, come in elenco_documenti."},
            "importo": {"type": "number", "description": "Importo della rata (manuale, segna_come_pagata, abbuono)."},
            "id_modalita_pagamento": {"type": "integer", "description": "ID della modalità di pagamento (configurazione tipo='modalita_pagamento')."},
            "id_cassa": {"type": "integer", "description": "ID della cassa, per i pagamenti in contanti."},
            "id_conto_corrente": {"type": "integer", "description": "ID del conto corrente (configurazione tipo='conti_correnti')."},
            "id_gruppo_scadenze": {"type": "integer", "description": "ID del gruppo scadenze (modo 'auto')."},
            "data_scadenza": {"type": "string", "description": "Scadenza ISO (es. 2026-12-31), obbligatoria per 'manuale' e 'segna_come_pagata'."},
            "pagata": {"type": "boolean", "description": "Solo 'manuale': true se la rata è già pagata."},
            "data_pagamento": {"type": "string", "description": "Data del pagamento ISO, per le rate pagate."},
            "id_rate_da_stornare": {"type": "array", "items": {"type": "integer"}, "description": "Solo 'storno': ID delle rate non pagate da compensare."},
            "simula": _SIMULA}},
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
    "rettifica_giacenza": _rettifica_giacenza,
    "crea_cliente": _crea_cliente,
    "aggiorna_cliente": _aggiorna_cliente,
    "crea_articolo": _crea_articolo,
    "aggiorna_articolo": _aggiorna_articolo,
    "codice_fornitore": _codice_fornitore,
    "crea_ordine": _crea_ordine,
    "crea_documento": _crea_documento,
    "crea_ordine_fornitore": _crea_ordine_fornitore,
    "crea_ordine_tra_depositi": _crea_ordine_tra_depositi,
    "crea_rate": _crea_rate,
    "finalizza_documento": _finalizza_documento,
    "finalizza_vendita": _finalizza_vendita,
}

SCRITTURE = frozenset({"rettifica_giacenza", "crea_cliente", "aggiorna_cliente", "crea_articolo", "aggiorna_articolo",
                       "codice_fornitore", "crea_ordine", "crea_documento", "crea_ordine_fornitore",
                       "crea_ordine_tra_depositi", "crea_rate",
                       "finalizza_documento", "finalizza_vendita"})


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
    if _sola_lettura():
        return [t for t in TOOLS if t.name not in SCRITTURE]
    return TOOLS


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    handler = _DISPATCH.get(name)
    if handler is None:
        return [types.TextContent(type="text", text=f"Tool sconosciuto: {name}")]
    if name in SCRITTURE and _sola_lettura():
        return [types.TextContent(type="text", text="Le scritture su Bman sono disattivate (BMAN_SOLA_LETTURA è attiva "
                                                   "nelle variabili d'ambiente del server).")]
    try:
        result = await handler(arguments or {})
        return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False, default=str))]
    except (ConfigError, BmanError, ValueError) as exc:
        return [types.TextContent(type="text", text=_sanitize(str(exc)))]
    except httpx.RequestError as exc:
        safe = _sanitize(str(exc))
        logger.warning("Tool '%s': Bman irraggiungibile: %s", name, safe)
        if name in SCRITTURE and not (arguments or {}).get("simula") and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            # La richiesta può essere arrivata: rifare l'invio potrebbe duplicare un documento o un movimento.
            return [types.TextContent(type="text", text=f"ESITO INCERTO: la connessione con Bman è caduta ({safe}) dopo l'invio, "
                                                       "quindi l'operazione potrebbe essere stata eseguita. NON riprovare subito: "
                                                       "verifica prima in Bman (con gli strumenti di lettura) se i dati sono stati scritti.")]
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
    parser = argparse.ArgumentParser(description="Server MCP Bman (gestionale)")
    parser.add_argument("--server-id", default="bman", help="ID del server nell'hub (per il file con il token)")
    SERVER_ID = parser.parse_args().server_id
    asyncio.run(_run())


if __name__ == "__main__":
    main()
