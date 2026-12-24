# Kolumella

[English](README.md) · **Italiano**

Editor PDF leggero per Linux. Lavora in locale: i documenti non vengono inviati a servizi online.

## Funzioni

- Riordinare, ruotare, ritagliare, eliminare, estrarre e dividere pagine
- Unire PDF, immagini e documenti
- Compilare moduli, aggiungere testo e immagini, numeri di pagina e timbri
- Coprire parti della pagina (whiteout), in modo vettoriale o rasterizzato
- Cercare testo, usare segnalibri e link, mostrare solo testo e vettoriale
- Comprimere, stampare, esportare come immagini, proteggere con password
- Firmare in formato PAdES (.pdf), CAdES (.p7m) o ASiC-S (.asics) con smart card o token
  PKCS#11, comprese le tessere con doppio PIN, cioè PIN scheda + PIN firma (componente opzionale)
- Firma grafica con immagine nel punto scelto della pagina (solo PAdES) e marca temporale

A quanto ci risulta, è la prima app open source per Linux che firma in CAdES con tessere con
doppio PIN (PIN scheda + PIN firma).

![Finestra principale](docs/main-window.png)
![Finestra di firma](docs/sign-dialog.png)

**Attenzione:** il whiteout "Layer sopra" e il ritaglio nascondono il contenuto, ma non lo
eliminano dal file. Per dati riservati usa "Rasterizza".

## Requisiti

Dai pacchetti della distribuzione: Python 3, PyQt6, PyGObject, Poppler con interfaccia GLib,
pycairo, Pillow.

Facoltativi: Ghostscript (compressione migliore), LibreOffice e pandoc (conversione di documenti).

## Installazione

Nella cartella del progetto, con [uv](https://docs.astral.sh/uv/):

```bash
uv venv --system-site-packages
uv pip install -r requirements.txt
bash install_local.sh
```

Per la firma digitale:

```bash
uv pip install -r requirements-firma.txt
```

Immagini della firma e server di marca temporale (TSU) si impostano in File → Impostazioni e
si scelgono al momento della firma. Le password dei server non vengono salvate.

Kolumella distingue i certificati che si dichiarano qualificati per la firma (norma ETSI EN
319 412-5), con chiave in un dispositivo qualificato. Nelle impostazioni si sceglie un'immagine
predefinita per la firma qualificata e una per quella avanzata, oppure una sola per tutte. È una
lettura di ciò che il certificato dichiara, non un controllo sugli elenchi di fiducia europei.

## Lingue

Italiano e inglese. Kolumella segue la lingua del sistema (inglese se non è italiano), oppure
quella scelta in File → Impostazioni. I testi sono in italiano nel codice, dentro `tr(...)`;
le traduzioni sono in `strings_en.py`. I test segnalano quelle mancanti.

La cartella deve restare dov'è: il comando `kolumella` avvia i file che contiene.

## Test

```bash
.venv/bin/python test_engine.py
```

I test della firma richiedono il componente opzionale. Uno controlla anche che Aruba Sign sia installato.

## Licenza

Copyright (C) 2026 Enzo

Kolumella è software libero, distribuito con la GNU General Public License versione 3
(`GPL-3.0-only`). È fornito senza alcuna garanzia. Il testo completo è nel file [LICENSE](LICENSE).

Le librerie usate mantengono le rispettive licenze. Tra le principali: PyQt6 (GPL-3.0),
Poppler (GPL), pypdf (BSD-3-Clause), pyHanko (MIT).
