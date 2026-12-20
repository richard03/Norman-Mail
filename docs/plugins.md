# Pluginy

Pluginy rozšiřují Norman Mail o nové funkce nebo mění jeho chování, aniž by byly součástí aplikace. Fungují
stejně ve verzi pro Windows (`NormanMail.exe`) i pro macOS (`NormanMail.app`), v portable režimu i při spuštění
ze zdrojových kódů. Pluginy se v tomto repozitáři nevyvíjejí. Tady je popsané jen rozhraní, které jim aplikace
nabízí (`plugins.py`, verze rozhraní **1**).

Obsah:

1. [Pro uživatele: instalace a správa](#pro-uživatele-instalace-a-správa)
2. [Struktura pluginu](#struktura-pluginu)
3. [Životní cyklus](#životní-cyklus)
4. [Rozhraní `ctx`](#rozhraní-ctx)
5. [Události](#události)
6. [Filtry](#filtry)
7. [Nastavení a tlačítka](#nastavení-a-tlačítka)
8. [Data aplikace a synchronizace mezi počítači](#data-aplikace-a-synchronizace-mezi-počítači)
9. [Prostředí Pythonu](#prostředí-pythonu)
10. [Bezpečnost](#bezpečnost)
11. [Kompatibilita a verze rozhraní](#kompatibilita-a-verze-rozhraní)

---

## Pro uživatele: instalace a správa

1. **Nastavení → Pluginy → Otevřít složku s pluginy.** Je to podsložka `plugins` datové složky:

   | Instalace | Složka s pluginy |
   |---|---|
   | Windows | `%APPDATA%\NormanMail\plugins` (starší instalace `%APPDATA%\Mailer\plugins`) |
   | macOS | `~/Library/Application Support/NormanMail/plugins` |
   | portable režim | `plugins` vedle `NormanMail.exe` / `NormanMail.app` |
   | vlastní složka dat | `$MAILER_DATA/plugins` |

2. Plugin zkopírujte jako celou složku (např. `plugins/sync/` se soubory `plugin.json` a `plugin.py`).
3. Plugin se objeví v **Nastavení → Pluginy** (při každém otevření se složka prochází znovu). Zaškrtněte
   *Povolit tento plugin* a potvrďte. Aplikace upozorní, že plugin bude mít plný přístup k poště, heslům
   a souborům.
4. Klikněte na **Restartovat aplikaci**. Pluginy se načítají jen při spuštění.

**Otisk pluginu:** při povolení si aplikace uloží otisk (SHA-256) všech souborů pluginu. Když se soubory později
změní (nová verze, nebo je změnil jiný program), plugin se **nenačte** a Nastavení ukáže *soubory pluginu se od
povolení změnily*. Tlačítkem **Povolit novou verzi** novou verzi schválíte. Do otisku se nepočítají jen
`__pycache__` a skryté soubory a složky (`.git`, `.DS_Store`). Kód pluginu se vždy načítá ze zdrojových
souborů `.py`, které v otisku jsou: `__pycache__` aplikace u pluginů nečte ani nezapisuje a samostatné soubory
`.pyc` neimportuje. Symbolické odkazy uvnitř pluginu nejsou povolené (plugin je pak `invalid`).

**Vypnutí a odstranění:** zrušte zaškrtnutí a restartujte aplikaci. Pak můžete složku pluginu smazat. Jeho data
zůstanou v `plugin-data/<id>` a nastavení v `plugins.json`. Smažte je ručně, pokud je už nechcete.

**Nouzový režim:** když aplikace s pluginem nejde spustit, spusťte ji bez pluginů:

- Windows: `NormanMail.exe --safe-mode`
- macOS: `open -a NormanMail --args --safe-mode`
- nebo proměnná prostředí `NORMANMAIL_SAFE_MODE=1`

V nouzovém režimu se nenačte žádný plugin a nevymění se ani soubory, které pluginy připravily
([výměna souborů](#výměna-souborů-při-spuštění)). V Nastavení pak plugin vypnete. Restart z Nastavení spustí
aplikaci znovu v běžném režimu.

**Automatické vypnutí:** pokud aplikace skončí (spadne nebo ji uživatel ukončí) ve chvíli, kdy běží `setup` nebo
událost `ready` některého pluginu, při dalším spuštění se tento plugin vypne. Nastavení u něj ukáže vysvětlení
a plugin jde znovu povolit.

### Stavy pluginu v Nastavení

| Stav | Význam |
|---|---|
| `disabled` | vypnutý |
| `pending` | povolený, spustí se po restartu |
| `pending_disable` | vypnutý, zastaví se po restartu |
| `loaded` | běží |
| `error` | načtení nebo `setup` selhalo, nebo nedoběhlo včas (chyba je vidět v Nastavení i v logu) |
| `changed` | soubory se od povolení změnily, je potřeba povolit novou verzi |
| `incompatible` | plugin potřebuje novější rozhraní (`api`) nebo novější aplikaci (`min_app_version`) |
| `invalid` | chybný `plugin.json`, chybí `plugin.py`, nebo plugin obsahuje symbolický odkaz |
| `safe_mode` | nenačten, protože aplikace běží v nouzovém režimu |
| `removed` | složka pluginu od spuštění zmizela |

---

## Struktura pluginu

```
plugins/
  sync/                ← složka = id pluginu
    plugin.json        ← manifest (povinný)
    plugin.py          ← kód, funkce setup(ctx) (povinný)
    webdav.py          ← další moduly (import přes relativní importy)
    vendor/…           ← přibalené knihovny v čistém Pythonu
```

### `plugin.json`

```json
{
  "id": "sync",
  "name": {"en": "Sync", "cs": "Synchronizace"},
  "version": "1.0.0",
  "api": 1,
  "min_app_version": "1.2.0",
  "author": "Jan Novák",
  "homepage": "https://example.org/norman-sync",
  "description": {"en": "Synchronizes settings and the database between computers.",
                  "cs": "Synchronizuje nastavení a databázi mezi počítači."},
  "settings": [
    {"key": "url", "type": "text", "label": {"en": "Server address", "cs": "Adresa serveru"},
     "placeholder": "https://…", "help": {"en": "WebDAV folder", "cs": "Složka WebDAV"}},
    {"key": "password", "type": "password", "label": {"en": "Password", "cs": "Heslo"}},
    {"key": "interval", "type": "number", "min": 5, "max": 1440, "default": 15,
     "label": {"en": "Upload every (minutes)", "cs": "Odesílat každých (minut)"}},
    {"key": "on_exit", "type": "checkbox", "default": true,
     "label": {"en": "Upload when the app closes", "cs": "Odeslat při zavření aplikace"}},
    {"key": "mode", "type": "select", "default": "newer", "label": "Conflicts",
     "options": [{"value": "newer", "label": "Keep newer"}, {"value": "local", "label": "Keep this computer"}]}
  ],
  "actions": [
    {"id": "sync_now", "label": {"en": "Synchronize now", "cs": "Synchronizovat teď"}}
  ]
}
```

| Pole | Povinné | Popis |
|---|---|---|
| `id` | ano | Musí se shodovat s názvem složky. Malá písmena, číslice, `-` a `_`, nejvýš 40 znaků (`^[a-z0-9][a-z0-9_-]{0,39}$`). |
| `name` | ano | Název v Nastavení. |
| `version` | ano | Verze pluginu (jen se zobrazuje). |
| `api` | ne | Verze rozhraní, pro kterou je plugin napsaný (výchozí 1). Plugin s vyšší verzí, než aplikace zná, se nenačte. |
| `min_app_version` | ne | Nejnižší verze Norman Mail (`X.Y.Z`). |
| `author`, `description`, `homepage` | ne | Zobrazí se v Nastavení. `homepage` musí začínat `http://` nebo `https://`. |
| `settings` | ne | Formulář nastavení ([Nastavení a tlačítka](#nastavení-a-tlačítka)). |
| `actions` | ne | Tlačítka v Nastavení. |

Texty (`name`, `description`, `author`, `label`, `help`, `placeholder`) jsou buď řetězec, nebo slovník
`{kód jazyka: text}`. Použije se jazyk aplikace, pak angličtina, pak první uvedený jazyk. Rozhraní vkládá texty
vždy jako prostý text, HTML se neprovede.

### `plugin.py`

```python
def setup(ctx):
    ctx.log.info("Plugin %s %s startuje", ctx.id, ctx.version)

    @ctx.on("ready")
    def ready(event):
        ctx.set_status("Připraveno")

    @ctx.action("sync_now")
    def sync_now():
        ...
        return "Synchronizace dokončena"   # ukáže se uživateli
```

`plugin.py` se načítá jako balíček, takže další soubory pluginu importujete relativně (`from . import webdav`,
`from .vendor import requests_lite`). Modul dostane jméno `normanmail_plugin_<id>` (pomlčky se nahradí `_`).
Na úrovni modulu nedělejte nic náročného. Veškerá práce patří do `setup` a do obsluh.

---

## Životní cyklus

```
spuštění aplikace
 ├─ zámek jediné instance
 ├─ plugins.startup()          ← databáze, účty ani jazyk ještě NEJSOU načtené
 │    ├─ import plugin.py a setup(ctx) každého povoleného pluginu (nejvýš 60 s na plugin)
 │    └─ výměna souborů připravených pluginy (import_database / stage_file)
 ├─ načtení jádra (databáze, účty, jazyk)
 ├─ událost "ready"            ← databáze je otevřená, synchronizace ještě neběží (nejvýš 60 s)
 ├─ synchronizace a okno aplikace
 │    └─ události, filtry, akce, časovače…
 └─ zavření okna
      ├─ odeslání čekajících zpráv
      ├─ událost "shutdown"    ← databáze je stále otevřená (nejvýš 60 s na plugin)
      └─ instalace aktualizace / restart
```

- **`setup(ctx)`** běží dřív, než aplikace otevře databázi a načte `accounts.json`. Je to jediný okamžik, kdy plugin
  může soubory datové složky měnit přímo (např. stáhnout novější `accounts.json` a zapsat ho). Okno aplikace
  v tu chvíli ještě není vidět, proto `setup` zdržuje spuštění. Síťové operace v něm omezte vlastním timeoutem.
  Po 60 s ho aplikace přestane čekat a plugin označí jako `error`.
- **`ready`** a **`shutdown`** se volají synchronně a s limitem 60 s. Ostatní události, akce a
  `run_in_background` běží ve **vlastním vlákně pluginu** (jedno na plugin, postupně v pořadí, v jakém přišly).
  Pomalý plugin tak nebrzdí aplikaci ani ostatní pluginy.
- **Časovače** (`ctx.every`) mají každý své vlákno a zastaví se při ukončení aplikace.
- Výjimka v kódu pluginu aplikaci neshodí. Zapíše se do logu pluginu a ukáže v Nastavení (*Chyba: …*).

---

## Rozhraní `ctx`

### Údaje

| Atribut | Popis |
|---|---|
| `ctx.id`, `ctx.version`, `ctx.manifest` | id, verze a celý manifest pluginu |
| `ctx.api_version` | verze rozhraní aplikace (1) |
| `ctx.app_version` | verze Norman Mail, např. `"1.2.0"` |
| `ctx.platform` | `"windows"` nebo `"macos"` |
| `ctx.portable` | `True` v portable režimu |
| `ctx.plugin_dir` | složka pluginu (`Path`), **nezapisujte do ní**, změnil by se otisk |
| `ctx.data_dir` | vlastní složka pro data pluginu (`plugin-data/<id>`, `Path`, existuje) |
| `ctx.app_data_dir` | datová složka aplikace (`Path`) |
| `ctx.ready` | `True` po události `ready` |
| `ctx.log` | `logging.Logger`, zapisuje do `data_dir/plugin.log` (od 1 MB se při spuštění odsune do `plugin.log.1`) |

### Registrace

| Metoda | Popis |
|---|---|
| `ctx.on(event, fn)` / `@ctx.on(event)` | obsluha [události](#události), `fn(event)` |
| `ctx.filter(name, fn)` / `@ctx.filter(name)` | [filtr](#filtry), `fn(value, event)` |
| `ctx.action(id, fn)` / `@ctx.action(id)` | obsluha tlačítka z `actions` v manifestu, `fn()`; vrácený řetězec se ukáže uživateli |

Neznámá událost, filtr nebo akce, která není v manifestu, vyvolá `ctx.PluginError`.

### Nastavení a tajné údaje

| Metoda | Popis |
|---|---|
| `ctx.settings` | slovník hodnot nastavení z formuláře (bez polí `password`), doplněný o výchozí hodnoty |
| `ctx.setting(key, default=None)` | jedna hodnota, i pole typu `password` |
| `ctx.set_setting(key, value)` | změna hodnoty z kódu (klíč musí být v manifestu) |
| `ctx.get_secret(name)` / `set_secret(name, value)` / `delete_secret(name)` | tajné údaje pluginu (tokeny, klíče) |

Tajné údaje se ukládají do systémové klíčenky (Správce pověření Windows / Klíčenka macOS, služba
`NormanMail-plugin-<id>`). Bez funkční klíčenky jdou do `data_dir/secrets.json`. Pole nastavení typu `password`
jsou tajné údaje se jménem `setting:<key>`.

### Hlášení

| Metoda | Popis |
|---|---|
| `ctx.set_status(text, level="info")` | stav pluginu v Nastavení (`info`, `ok` zeleně, `error` červeně); `None` stav smaže |
| `ctx.notify(text, error=False)` | krátké hlášení dole v okně aplikace (před `ready` jen do logu) |

### Vlákna

| Metoda | Popis |
|---|---|
| `ctx.every(seconds, fn, delay=None)` | volá `fn()` každých `seconds` sekund (nejméně 1 s), poprvé po `delay` (jinak po `seconds`). Vrací objekt s `cancel()`. |
| `ctx.run_in_background(fn, *args)` | spustí `fn(*args)` ve vlákně pluginu |

### Data aplikace

| Metoda | Popis |
|---|---|
| `ctx.export_database(dest, key=None)` | konzistentní kopie databáze, viz [Databáze](#databáze) |
| `ctx.import_database(src, key=None)` | připraví výměnu databáze za `src` |
| `ctx.stage_file(relpath, src)` | připraví výměnu souboru datové složky |
| `ctx.restart()` | zavře okno a spustí aplikaci znovu (jen po `ready`) |
| `ctx.database` | otevřená databáze (`db.Database`) po `ready`, jinak `None` |
| `ctx.app` | modul `app` (jádro aplikace) po `ready`, jinak `None` |

> `ctx.database` a `ctx.app` dávají přístup k vnitřku aplikace (třídy a funkce z `app.py`, `db.py`, `sync.py`,
> `mail.py`…). **Nejsou stabilním rozhraním** a mezi verzemi aplikace se mohou změnit bez upozornění. Pokud je
> plugin používá, kontrolujte `ctx.app_version`. Stabilní je jen to, co popisuje tento dokument.

### Výjimky

- `ctx.PluginError`: chybné volání rozhraní (neplatný klíč, cesta, neznámá událost…).
- `ctx.Rejected(text)`: filtr odmítá akci, `text` se ukáže uživateli.

---

## Události

Obsluha dostane jeden argument `event` s údaji jako atributy (`event.account_id`) nebo přes
`event.get("account_id")`. **Údaje mohou v dalších verzích přibývat**, proto nečtěte víc, než potřebujete.

| Událost | Kdy | Údaje |
|---|---|---|
| `ready` | jádro je načtené, databáze otevřená, synchronizace ještě neběží (synchronně, limit 60 s) | — |
| `shutdown` | okno je zavřené, čekající zprávy odeslané, databáze ještě otevřená (synchronně, limit 60 s) | `restart` (bool): po ukončení se aplikace spustí znovu |
| `settings_changed` | uživatel změnil nastavení aplikace | `changes` (odeslané změny), `settings` (celé nastavení po změně) |
| `accounts_changed` | účet přidán, upraven nebo smazán | `action` (`created` / `updated` / `deleted`), `account_id` |
| `api_call` | jakákoli úspěšná změna přes rozhraní aplikace (POST / PUT / DELETE na `/api/…`, kromě `/api/plugins…`): pravidla, složky, ToDo, přesuny zpráv, nastavení… | `method`, `path`, `status` |
| `messages_stored` | synchronizace uložila do databáze zprávy, které tam ještě nebyly (nové zprávy i postupně dohrávaná historie) | `account_id`, `folder`, `messages` (seznam slovníků s hlavičkami: `uid`, `subject`, `from`, `to`, `date`, `message_id`, `seen`…; **struktura není stabilní**) |
| `sync_cycle` | skončil jeden cyklus synchronizace (zhruba každých 30 s, při dohrávání historie častěji) | `full` (bool): cyklus prošel všechny složky |
| `config_changed` | uživatel uložil nastavení **tohoto** pluginu | `values` (hodnoty bez hesel), `changed` (seznam změněných klíčů včetně hesel) |

Událost `api_call` je hrubá, ale spolehlivá zpráva o tom, že uživatel něco změnil. Plugin pro synchronizaci
podle ní pozná, že má co odeslat. `path` (např. `/api/categories/notifications/rules`) říká, co se změnilo.

---

## Filtry

Filtr dostane hodnotu, smí ji upravit a vrátí ji (`None` = beze změny). Více pluginů se volá postupně
v abecedním pořadí jejich id. Filtr běží synchronně ve vlákně akce, takže musí být rychlý.

| Filtr | Hodnota | Údaje | Poznámka |
|---|---|---|---|
| `before_send` | `email.message.EmailMessage` připravená k odeslání (i odložené odeslání) | `account` (`id`, `name`, `email`), `to`, `cc`, `bcc` | Smí měnit hlavičky, text i přílohy. Adresáti obálky se berou z formuláře, změna hlaviček `To` / `Cc` je nezmění. `raise ctx.Rejected("…")` odeslání zastaví a uživatel uvidí text. |

```python
@ctx.filter("before_send")
def footer(msg, event):
    if not msg["X-Mailer-Plugin"]:
        msg["X-Mailer-Plugin"] = ctx.id
    return msg
```

Jiná výjimka než `Rejected` se jen zaznamená, zpráva odejde bez úprav tohoto pluginu (chybný plugin nesmí
zablokovat poštu).

---

## Nastavení a tlačítka

Plugin nemůže do rozhraní vložit vlastní HTML ani JavaScript (stránka aplikace povoluje jen vlastní skripty
a přes rozhraní jde i přístup k poště). Formulář nastavení a tlačítka proto aplikace vykreslí sama podle
manifestu.

Pole `settings[]`:

| Klíč | Popis |
|---|---|
| `key` | identifikátor (písmena, číslice, `_ . -`), unikátní |
| `type` | `text` (výchozí), `password`, `number`, `checkbox`, `select` |
| `label`, `help`, `placeholder` | texty |
| `default` | výchozí hodnota (jinak `""`, `0`, `false`) |
| `min`, `max`, `step` | u `number`; hodnota mimo rozsah se neuloží |
| `options` | u `select`: `[{"value": "…", "label": …}]`; jiná hodnota se neuloží |

- Hodnoty se ukládají do `plugins.json` v datové složce (patří k počítači, ne k databázi). Hesla se ukládají jako
  tajné údaje a do rozhraní se nikdy neposílají. Prázdné pole hesla při uložení znamená *beze změny*.
- Formulář jde vyplnit i u vypnutého pluginu, takže uživatel může plugin nastavit ještě před prvním spuštěním.
- Po uložení dostane běžící plugin událost `config_changed`.

Tlačítka `actions[]` (`id`, `label`) se ukážou jen u běžícího pluginu, který má pro ně obsluhu
(`ctx.action`). Obsluha běží ve vlákně pluginu. Vrácený text se ukáže jako hlášení, výjimka jako chybové
hlášení. Průběh hlaste přes `ctx.set_status` – obrazovka pluginu se při otevřeném Nastavení obnovuje každé
3 s.

---

## Data aplikace a synchronizace mezi počítači

### Co je v datové složce

| Soubor / složka | Obsah | Synchronizovat? |
|---|---|---|
| `mailer.db` (+ `-wal`, `-shm`) | šifrovaná databáze (SQLCipher): cache zpráv, **nastavení aplikace**, pravidla (spam, Nedůležité, Notifikace, složky), konfigurace složek, ToDo, odložení, ruční zařazení, kontakty, naučený bayesovský filtr | ano, jen přes `export_database` / `import_database` |
| `accounts.json` | účty (servery, porty, jména) a jejich `id`, na které odkazuje databáze | ano, vždy spolu s databází |
| `window.json` | poloha okna a šířky sloupců | ne (patří k obrazovce) |
| `languages/` | překlady uživatele | volitelně |
| `google_client.json` | vlastní OAuth klient Googlu (jen pokud ho uživatel zadal) | volitelně |
| `mailer.key` | polovina klíče k databázi (portable režim / bez klíčenky) | **nikdy** |
| `plugins/`, `plugins.json`, `plugin-data/`, `plugin-staging/` | pluginy, jejich povolení, nastavení a data | ne (pluginy se nesmí povolovat samy) |
| `webview/` | data prohlížeče okna | ne |

**Hesla a tokeny k účtům** nejsou v souborech, ale v klíčence počítače (služba `Mailer`, položka = `id` účtu).
Po přenesení `accounts.json` na jiný počítač proto účty hesla nemají a uživatel je zadá znovu v Nastavení → Účty.
Totéž platí pro přihlášení přes Google. Plugin může hesla přenášet sám (má přístup ke klíčence přes `keyring`),
ale musí je pak chránit vlastním šifrováním. Doporučujeme to nedělat bez výslovného souhlasu uživatele.

### Databáze

Databáze je zašifrovaná klíčem, který je **na každém počítači jiný** (náhodný klíč v klíčence, nebo
`mailer.key`). Samotný soubor `mailer.db` proto na jiný počítač kopírovat nejde. Plugin k tomu má dvě funkce:

```python
ok = ctx.export_database(dest, key=sync_key)   # key: 32 bajtů, nebo None = nešifrovaný soubor
ctx.import_database(src, key=sync_key)         # přešifruje klíčem tohoto počítače a připraví výměnu
```

- `export_database` vytvoří konzistentní kopii (`sqlcipher_export`) i za běhu aplikace. Zápisy během exportu
  počkají, takže u velké databáze může trvat pár sekund. Jde volat i v `setup` (databáze ještě není otevřená),
  když databáze neexistuje (první spuštění), vrátí `False`. Soubor vzniká jako `dest.part` a přejmenuje se, až je
  hotový.
- `import_database` soubor otevře, ověří (`PRAGMA quick_check`, tabulky Norman Mail) a uloží ho přešifrovaný
  do `plugin-staging`. **Vymění se při příštím spuštění**, a pokud byl import zavolán v `setup`, tak ještě během
  tohoto spuštění (hned po `setup` všech pluginů, před otevřením databáze). Dosavadní databáze zůstane jako
  `mailer.db.bak` (předchozí záloha se přepíše). Špatný klíč nebo poškozený soubor vyvolá `ctx.PluginError`
  a nic se nevymění.
- Klíč `key` je 32 náhodných bajtů. Odvoďte ho z hesla uživatele (např. `hashlib.scrypt(heslo, salt=…, n=2**14,
  r=8, p=1, dklen=32)`), heslo pro synchronizaci si nechte zadat do pole typu `password` a sůl uložte vedle
  synchronizovaných dat. `key=None` vytvoří nešifrovaný soubor s celou poštou, ten neposílejte nikam, kam
  nemá přístup jen uživatel.
- Databáze obsahuje i cache těl zpráv (až desítky MB až GB). Zvažte kompresi (`gzip`, `zlib`) a přenos jen při
  změně (porovnání otisku nebo `ctx.database.version` se nehodí, mění se i se synchronizací pošty).
- Schéma databáze se s verzemi aplikace rozšiřuje. Starší databázi novější aplikace sama převede, novější
  databáze ve starší aplikaci ale nemusí fungovat. Synchronizujte jen mezi stejnými verzemi
  (`ctx.app_version` uložte k datům a při rozdílu import odmítněte nebo uživatele upozorněte).

### Výměna souborů při spuštění

Soubory, které má aplikace za běhu otevřené nebo načtené (`accounts.json`, databáze, překlady), plugin nesmí
přepsat přímo. Aplikace by je při ukončení přepsala zpátky, nebo by si je rozbila. Za běhu je plugin proto jen
**připraví**:

```python
ctx.stage_file("accounts.json", downloaded_bytes)      # bajty, nebo cesta k souboru
ctx.stage_file("languages/de.yaml", Path("…/de.yaml"))
ctx.restart()                                           # nebo nechat na příští spuštění
```

- Cesta je relativní k datové složce. Zakázané jsou `mailer.db*` (na ni je `import_database`), `mailer.key`,
  `plugins…`, `plugin-data`, `plugin-staging`, `webview`, soubory `*.lock` a cesty s `..` nebo absolutní.
- Připravené soubory se vymění při příštím spuštění před načtením jádra. Dosavadní soubor zůstane jako
  `<název>.bak`. Nastavení → Pluginy ukazuje, co čeká na výměnu, a nabízí restart.
- V `setup` můžete soubory zapisovat i přímo (aplikace je ještě nenačetla). Kvůli jednotnosti a zálohám se ale
  doporučuje `stage_file` / `import_database`, které se v `setup` vymění hned po `setup` všech pluginů.

### Doporučený postup pro plugin pro synchronizaci

```python
import gzip, hashlib, json, shutil, time

def setup(ctx):
    def remote():                        # vaše úložiště: WebDAV, sdílená složka, S3…
        ...

    def sync_key():
        pw = ctx.setting("passphrase")
        if not pw:
            return None
        return hashlib.scrypt(pw.encode(), salt=b"norman-sync:" + ctx.id.encode(), n=2**14, r=8, p=1, dklen=32)

    # 1) Při spuštění: je na serveru novější stav, než jaký tento počítač naposledy viděl? Stáhnout a vyměnit
    #    ještě před otevřením databáze.
    def pull():
        key = sync_key()
        if key is None:
            ctx.set_status("Nastavte heslo pro synchronizaci", "error")
            return
        meta = remote().read_meta()                         # {"revision": …, "app_version": …, "computer": …}
        last = json.loads((ctx.data_dir / "state.json").read_text()) if (ctx.data_dir / "state.json").exists() else {}
        if not meta or meta["revision"] == last.get("revision"):
            return
        if meta["app_version"] != ctx.app_version:
            ctx.log.warning("Data jsou z verze %s, tato aplikace je %s – přeskakuji", meta["app_version"], ctx.app_version)
            return
        tmp = ctx.data_dir / "incoming.db"
        with gzip.open(remote().download("mailer.db.gz"), "rb") as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        ctx.import_database(tmp, key)                       # vymění se hned po setup
        ctx.stage_file("accounts.json", remote().download_bytes("accounts.json"))
        (ctx.data_dir / "state.json").write_text(json.dumps({"revision": meta["revision"]}))

    # 2) Odeslání: po změnách (api_call) nejvýš jednou za interval a při zavření aplikace.
    dirty = {"value": False}

    @ctx.on("api_call")
    def changed(event):
        dirty["value"] = True

    def push():
        key = sync_key()
        if key is None:
            return
        out = ctx.data_dir / "outgoing.db"
        if not ctx.export_database(out, key):
            return
        ...                                                  # gzip, nahrát, zapsat meta s novou revizí
        dirty["value"] = False
        ctx.set_status("Odesláno " + time.strftime("%H:%M"), "ok")

    try:
        pull()
    except Exception as e:                                   # bez sítě aplikace musí naběhnout
        ctx.log.exception("Stažení se nepovedlo")
        ctx.set_status(f"Stažení se nepovedlo: {e}", "error")

    ctx.every(ctx.setting("interval", 15) * 60, lambda: dirty["value"] and push())

    @ctx.on("shutdown")
    def on_exit(event):
        if ctx.setting("on_exit", True) and dirty["value"]:
            push()

    @ctx.action("sync_now")
    def sync_now():
        push()
        return "Odesláno"
```

Na co pamatovat:

- **Konflikty:** obě kopie databáze se mohou změnit nezávisle (dva počítače zapnuté zároveň). Databáze se
  vyměňuje celá, nespojuje se. Plugin musí rozhodnout, která kopie vyhraje (revize, čas, dotaz na uživatele),
  a nikdy nesmí potichu přepsat novější data starší kopií.
- **Cache pošty** se po výměně databáze sama srovná se serverem při první synchronizaci. Výměna tak nikdy
  nepřijde o zprávy na serveru, jen o místní údaje z vyměněné kopie (pravidla, ToDo…).
- **`accounts.json` a databáze patří k sobě** (databáze odkazuje na `id` účtů). Vyměňujte je vždy společně.
- **Pořadí:** stahujte v `setup` (před otevřením databáze), odesílejte z časovače, akce nebo `shutdown`. Odeslání
  v `shutdown` zdrží ukončení aplikace (limit 60 s), během něj ale okno už není vidět.

---

## Prostředí Pythonu

- **Verze Pythonu** je ta, se kterou je aplikace sestavená (3.10 nebo novější, sestavení vydání používají
  aktuální Python 3.x). Při spuštění ze zdrojových kódů je to Python z `.venv`.
- **K dispozici** jsou moduly, které používá aplikace (`flask`, `keyring`, `sqlcipher3`, `webview` a moduly
  aplikace), a tato zaručená sada standardní knihovny, kterou sestavení přibaluje kvůli pluginům
  (`PLUGIN_STDLIB` v `NormanMail.spec` a `NormanMail-macOS.spec`):

  `base64`, `binascii`, `calendar`, `concurrent.futures`, `configparser`, `contextlib`, `copy`, `csv`,
  `dataclasses`, `datetime`, `difflib`, `email` (vč. `email.mime.*`, `email.utils`), `enum`, `fnmatch`,
  `functools`, `glob`, `gzip`, `hashlib`, `hmac`, `html`, `html.parser`, `http.client`, `http.cookiejar`,
  `imaplib`, `io`, `ipaddress`, `itertools`, `json`, `logging`, `mimetypes`, `operator`, `pathlib`, `platform`,
  `plistlib`, `queue`, `random`, `re`, `secrets`, `shutil`, `smtplib`, `socket`, `ssl`, `statistics`, `string`,
  `struct`, `subprocess`, `tempfile`, `textwrap`, `threading`, `time`, `traceback`, `typing`, `urllib.error`,
  `urllib.parse`, `urllib.request`, `uuid`, `xml.etree.ElementTree`, `zipfile`, `zlib`.

  Chybí mimo jiné `tkinter`, `unittest`, `multiprocessing`, `bz2`, `lzma` a `sqlite3` (pro databáze použijte
  `sqlcipher3.dbapi2`, má stejné API). Seznam se v dalších verzích jen rozšiřuje.
- **Další knihovny** přibalte do složky pluginu a importujte relativně. Fungují jen knihovny v čistém Pythonu.
  Zkompilované moduly (`.pyd`, `.so`) by musely být zvlášť pro Windows x64, macOS arm64 a macOS x86_64
  a pro konkrétní verzi Pythonu.
- Sestavená aplikace běží s optimalizací `-OO`: **`assert` se neprovádí a docstringy nejsou k dispozici**.
  Kontroly pište jako `if …: raise …`.
- Sestavená aplikace nemá konzoli. Výstup `print` se ztratí, používejte `ctx.log`.
- Moduly pluginu se při každém spuštění kompilují ze zdrojových souborů (žádný `__pycache__`). Distribuujte
  plugin jako `.py`, samostatné `.pyc` se neimportují.

### Vývoj pluginu

- Spouštějte aplikaci ze zdrojových kódů (`start.bat` / `./start.command`) s vlastní datovou složkou, ať si
  nerozbijete skutečná data: `set MAILER_DATA=C:\tmp\nm-dev` (macOS `export MAILER_DATA=/tmp/nm-dev`).
- `NORMANMAIL_PLUGIN_DEV=1` vypne kontrolu otisku: povolený plugin se načte i po změně souborů, takže ho po každé
  úpravě nemusíte znovu povolovat. Nepoužívejte ho mimo vývoj.
- Chyby a výstup `ctx.log` jsou v `plugin-data/<id>/plugin.log`, poslední chyba i v Nastavení → Pluginy.
- Plugin jde testovat i bez okna aplikace: `plugins.set_enabled("id", True)`, `plugins.startup(safe_mode=False)`,
  `import app`, `plugins.ready(app)` (viz `tests/test_plugins.py`).

---

## Bezpečnost

- Plugin běží **ve stejném procesu a se stejnými právy** jako Norman Mail. Má přístup k poště, heslům
  v klíčence, souborům uživatele a k síti. Aplikace ho nijak neizoluje. Ochrana spočívá v tom, že uživatel
  plugin výslovně povolí (s upozorněním) a že se po změně souborů nenačte bez nového souhlasu.
- Plugin se nesmí povolovat sám ani povolovat jiné pluginy (`plugins.json`, `plugins/` nejsou přístupné přes
  `stage_file`). Technicky by mohl, protože má přístup k souborům, ale takový plugin je škodlivý.
- Do rozhraní aplikace se nedostane žádný kód pluginu. Texty z manifestu se vkládají jako prostý text a odkaz
  `homepage` se otevírá ve výchozím prohlížeči (jen `http`/`https`).
- Data, která plugin posílá mimo počítač (databáze s poštou, `accounts.json`), musí šifrovat klíčem, který
  zná jen uživatel. Server pro synchronizaci by neměl mít přístup k obsahu.
- Pluginy se automaticky neaktualizují. Novou verzi plugin nainstaluje uživatel (nebo instalátor pluginu)
  a v Nastavení ji znovu povolí.

---

## Kompatibilita a verze rozhraní

- Rozhraní popsané v tomto dokumentu má verzi `API_VERSION = 1` (`plugins.py`). Do verze 1 mohou přibývat
  nové události, filtry, údaje událostí a metody `ctx`, existující se nemění ani neodebírají.
- Nekompatibilní změna zvýší `API_VERSION`. Plugin s `"api"` vyšším, než aplikace zná, se nenačte (stav
  `incompatible`). Pokud plugin potřebuje funkci přidanou v některé verzi aplikace, uveďte `min_app_version`.
- `ctx.app`, `ctx.database`, struktura zpráv v `messages_stored` a tabulky databáze jsou vnitřní a mohou se
  měnit s každou verzí aplikace.
