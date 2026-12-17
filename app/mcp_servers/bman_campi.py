"""Campi ammessi dalle operazioni di scrittura delle API Bman.

Ricavati dalla specifica OpenAPI del negozio (https://{dominio}.bman.it/dev/swagger/external/swagger.json).
Servono a controllare PRIMA dell'invio le chiavi di quello che Claude manda: Bman ignora in silenzio
le chiavi che non conosce, quindi un nome sbagliato (es. "ragione_sociale" invece di
"ragioneSociale") produrrebbe un "successo" che non ha scritto quello che si voleva.

Struttura di uno schema:
    None            valore semplice (testo, numero, sì/no, lista di valori semplici)
    "mappa"         oggetto libero chiave -> valore (es. prezzi per listino)
    dict            oggetto con chiavi note
    Lista(schema)   lista di oggetti con quello schema
"""

from __future__ import annotations


class Lista:
    def __init__(self, elemento: dict):
        self.elemento = elemento


_OPZIONALI = {f"opzionale{n}": None for n in range(1, 26)}
_CATEGORIE = {f"strCategoria{n}": None for n in range(1, 11)}

_CODICI_AGGIUNTIVI = Lista({"codice": None, "tipoCodice": None, "qtConfezione": None})

_VARIANTE = Lista({
    "valoriVarianti": Lista({"variante": None, "varianteValore": None}),
    "codice": None, "tipoCodiceFE": None, "altezza": None, "larghezza": None, "profondita": None,
    "peso": None, "attributo": None, "sottoscorta": None, "riordino": None,
    "przA": None, "przB": None, "przC": None, "qt": None,
    "prezziPerListino": "mappa", "provvigioniPerListino": "mappa", "arrFoto": None,
})

# Campi comuni a creazione e aggiornamento di un articolo.
_ARTICOLO_COMUNI = {
    **_OPZIONALI, **_CATEGORIE,
    "deposito": None, "idDeposito": None, "codice": None, "tipoArt": None,
    "codiciAggiuntivi": _CODICI_AGGIUNTIVI, "attributo": None,
    "altezza": None, "larghezza": None, "profondita": None, "peso": None, "durata": None, "rinnovo": None,
    "prza": None, "przb": None, "przc": None, "iva": None, "punti": None, "categoriaSconto": None,
    "sottoscorta": None, "riordino": None, "venditaTouch": None, "raggruppamentoTouch": None,
    "contoAcquisto": None, "contoVendita": None, "ecommerce": None, "descrizioneHtml": None,
    "bmanShop": None, "bmanShopInEvidenza": None, "bmanShopDataInserimento": None, "arrFoto": None,
    "virtuale": None, "unitaDiMisura": None, "tipoCodice": None, "tags": None, "agenteVisualizza": None,
    "percRicarico": None, "gestioneMagazzino": None, "varianti": _VARIANTE,
    "prezziPerListino": "mappa", "provvigioniPerListino": "mappa",
}

ARTICOLO_CREA = {**_ARTICOLO_COMUNI, "qt": None, "seriali": None}

ARTICOLO_AGGIORNA = {
    **_ARTICOLO_COMUNI,
    "idAnagrafica": None, "idAttributo": None, "idIva": None, "idCategoriaSconto": None,
    "idRaggruppamentoTouch": None, "idContoAcquisto": None, "idContoVendita": None,
}

_CLIENTE_SOLO_SISTEMA = (
    "id", "del", "idutenteCreazione", "card", "punti", "dataInserimentoContatto", "idragioneInserimento",
    "visibilita", "idoperazione", "confermatoLoyal", "confermatoLoyalData", "confermatoLoyalSms",
    "confermatoLoyalDataSms",
)

# Campi di un cliente modificabili con le API (gli altri li gestisce il sistema).
CLIENTE = {k: None for k in (
    "tipoCli", "ragioneSociale", "nome", "cognome", "indirizzo", "civico", "cap", "comune", "provincia",
    "nazione", "telefono1", "telefono2", "email1", "email2", "dataNascita", "sesso", "codicefiscale",
    "partitaiva", "note", "idlistinoSconto", "idgruppoScadenza", "tipo", "banca", "iban", "bicSwift",
    "contoTerzi", "idiva", "idnumerazione", "pubblicaAmministrazione", "indicePa", "lead", "scelta1",
    "scelta2", "pec", "cellulare", "dataRegistrazione", "idconto", "idritenuta", "codiceBindCommerce",
    "inserimentoDaBindCommerce", "url", "prefissoPiva", "userArea", "idprofiloUserArea",
    "userAreaAttivazione", "fattElettronicaPrivati", "codiceFattElettronica", "prefTelefono1",
    "prefTelefono2", "prefCellulare", "unsubscribeMailingList", "splitPayment", "prefissoNazione",
    "lingua", "idmodPagamento", "idivaAcqForn", "idgruppoScadenzaAcqForn", "idmodPagamentoAcqForn",
    "idcontoAcqForn", "idritenutaAcqForn", "idagente", "spedizioneNome", "spedizioneCognome",
    "spedizioneTelefono", "spedizioneEmail", "nickname", "fido", "iddeposito",
)}
CLIENTE_SOLO_SISTEMA = frozenset(k.lower() for k in _CLIENTE_SOLO_SISTEMA)

ORDINE = {
    **{k: None for k in (
        "riferimento", "dataOrdine", "nDecimali", "dataScadenzaPreventivo", "idGruppoOrdine", "idRagione",
        "idNumerazione", "idCorriere", "idAgente", "cliID", "cliCodFiscale", "cliCodiceFatturazioneEletronica",
        "cliTipo", "cliPIva", "cliEmail", "cliPec", "cliRagioneSociale", "cliNome", "cliCognome",
        "cliIndirizzo", "cliCivico", "cliCap", "cliComune", "cliProvincia", "cliNazione", "cliTelefono",
        "cliCellulare", "cliFatturazioneElettronica", "gruppiContatti", "note", "noteInterne", "comprezzi",
        "nonImpegnareArticoli", "spedizioneIDSede", "spedizioneNome", "spedizioneCognome",
        "spedizioneIndirizzo", "spedizioneCivico", "spedizioneCap", "spedizioneComune",
        "spedizioneProvincia", "spedizioneNazione", "spedizioneTelefono", "spedizioneEmail",
        "inviaMailOrdine", "idModalitaPagamento", "statoPagamento", "idCoupon", "totaleIvato",
        "idTemplatePreventivo")},  # solo preventivi: ID da config/templatepreventivi
    "oggetti": Lista({k: None for k in (
        "codice", "descrizione", "qt", "prezzoNetto", "prezzoIvato", "prezzoConfrontoNetto",
        "prezzoConfrontoIvato", "iva", "codiceIva", "idAnagrafica", "idAnagraficaVariante", "taglia",
        "colore")}),
}

DOCUMENTO = {
    **{k: None for k in ("tipoDocumento", "sottotipo", "idUtente", "idDeposito", "idRagione",
                         "idDestinatario", "idNumerazione", "comePrezzi", "fattElettr")},
    "righe": Lista({k: None for k in (
        "codice", "qt", "descrizione", "idAnagrafica", "idAnagraficaVariante", "taglia", "colore", "idIva",
        "prezzo", "scontoPerc", "idAgente", "idLavorante", "perc1", "perc2", "perc3", "note")}),
}

ORDINE_FORNITORE = {
    **{k: None for k in ("idGruppoOrdine", "idUtente", "idFornitore", "riferimento", "dataOrdine", "note",
                         "noteInterne")},
    "fornitore": {k: None for k in (
        "ragioneSociale", "nome", "cognome", "pIva", "codFiscale", "email", "pec", "indirizzo", "civico",
        "cap", "comune", "provincia", "nazione", "telefono", "cellulare")},
    "righe": Lista({k: None for k in (
        "idAnagrafica", "idAnagraficaVariante", "codice", "taglia", "colore", "qt", "prezzoAcquisto",
        "scontoPerc")}),
}

ORDINE_TRA_DEPOSITI = {k: None for k in ("idGruppoMittente", "idGruppoDestinatario", "idUtente", "idRighe")}
ORDINE_TRA_DEPOSITI["righeQuantita"] = "mappa"

# Un pagamento di finalizesale (e di finalizedocument per ricevuta fiscale e nota di credito semplificata).
PAGAMENTI = Lista({k: None for k in ("idModalita", "importo", "modalitaPagamento", "idCassa", "idCc", "idPos", "rispostaPos")})
