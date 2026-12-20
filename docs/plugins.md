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
 │    └─ výměna souborů připravených pluginy (stage_file)
 ├─ načtení jádra (databáze, účty, jazyk)
 ├─ událost "ready"            ← databáze je otevřená, synchronizace ještě neběží (nejvýš 60 s)
 ├─ synchronizace a okno aplikace
 │    └─ události, filtry, akce, časovače…
 └─ zavření okna
      ├─ odeslání čekajících zpráv
      ├─ událost "shutdown"    ← databáze je stále otevřená (nejvýš 60 s na plugin)
      └─ instalace aktualizace / restart
```

- **`setup(ctx)`** běží dřív, než aplikace otevře databázi a načte účty. Hodí se na přípravu (stažení dat ze
  serveru, které plugin po `ready` sloučí přes `ctx.import_user_data`). Okno aplikace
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
| `ctx.export_user_data(dest, key, since=None)` | uživatelská data do šifrovaného souboru, vrací kurzor. Viz [Synchronizace uživatelských dat](#synchronizace-uživatelských-dat) |
| `ctx.import_user_data(src, key)` | sloučí uživatelská data z jiného počítače, vrací souhrn |
| `ctx.derive_key(passphrase, salt)` | 32bajtový klíč z hesla (scrypt) pro export a import |
| `ctx.stage_file(relpath, src)` | připraví výměnu souboru datové složky (ne databáze, účtů ani klíče) |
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
| `user_data_changed` | změnila se uživatelská data, která se synchronizují (nastavení, účty, pravidla, ToDo, naučený filtr…), ať už přes rozhraní, nebo samotnou aplikací. Přichází po 3 s klidu, jednou za sérii změn. Import z jiného počítače ji nevyvolá. | — |

Plugin pro synchronizaci pozná, že má co odeslat, podle `user_data_changed`. Na rozdíl od `api_call` zachytí
i změny, které udělá aplikace sama (naučení filtru, konec odložení), a nehlásí přesuny zpráv, které se
nesynchronizují.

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
| `userdata.db` (+ `-wal`, `-shm`) | **uživatelská data** (šifrovaná, SQLCipher): nastavení aplikace, pravidla Spamu, Nedůležitých a Notifikací, složky aplikace a jejich pravidla, ToDo, tag Vyřešený úkol, ruční zařazení zpráv, odložené zprávy, naučený bayesovský filtr | ano, přes `export_user_data` / `import_user_data` |
| `accounts.json` | účty (servery, porty, jména), hesla ne | ano, je součástí `export_user_data` |
| `mailer.db` (+ `-wal`, `-shm`) | **cache tohoto počítače** (šifrovaná): hlavičky a těla zpráv, stav synchronizace se servery, kontakty, zařazení, které si aplikace odvodila sama | **ne**: po smazání se znovu stáhne ze serverů |
| `window.json` | poloha okna a šířky sloupců | ne (patří k obrazovce) |
| `languages/` | překlady uživatele | volitelně |
| `google_client.json` | vlastní OAuth klient Googlu (jen pokud ho uživatel zadal) | volitelně |
| `mailer.key` | polovina klíče k databázím (portable režim / bez klíčenky) | **nikdy** |
| `ca-certificates.pem` | macOS: kořenové certifikáty systému pro TLS (vytváří se při každém spuštění) | ne |
| `plugins/`, `plugins.json`, `plugin-data/`, `plugin-staging/` | pluginy, jejich povolení, nastavení a data | ne (pluginy se nesmí povolovat samy) |
| `webview/` | data prohlížeče okna | ne |

Obě databáze jsou zašifrované klíčem, který je **na každém počítači jiný**, takže samotné soubory na jiný
počítač kopírovat nejde. Nastavení počítače (`auto_update`) zůstává v `userdata.db`, ale nesynchronizuje se.

**Hesla a tokeny k účtům** nejsou v souborech, ale v klíčence počítače (služba `Mailer`, položka = `id` účtu).
Synchronizace je **nepřenáší nikdy**. Účet, který přijde z jiného počítače, vznikne bez hesla a uživatel ho zadá
v Nastavení → Účty (u Googlu se znovu přihlásí).

### Synchronizace uživatelských dat

```python
key = ctx.derive_key(passphrase, salt)                  # 32 bajtů; salt uložte vedle dat (např. na serveru)
cursor = ctx.export_user_data(out, key)                 # všechno
cursor = ctx.export_user_data(out, key, since=cursor)   # jen změny od minulého exportu
summary = ctx.import_user_data(incoming, key)           # sloučení dat z jiného počítače
```

Obojí jde volat až po `ready`, nejlépe z časovače, akce nebo `run_in_background` (ne z obsluhy `ready`, ta má
limit 60 s).

**Jak se slučuje.** Každý záznam (jedno nastavení, jedno pravidlo, jedna složka, jedno ToDo, jedna naučená
zpráva, jeden účet…) má klíč, který je stejný na všech počítačích, a razítko poslední změny. Při importu
u každého záznamu vyhraje novější změna. Smazání se pamatuje (náhrobek), takže se smazaný záznam nevrátí ze
starší kopie. Razítka dávají hybridní hodiny: změna udělaná po importu má vždy novější razítko než všechno
importované, i když hodiny počítače jdou pozadu. Výsledek proto nezávisí na pořadí ani opakování importů:
dva počítače, které si vymění soubory, mají stejná data. Import nikdy nepřepíše celá data, jen jednotlivé
záznamy, a stará kopie nic novějšího nepřepíše.

Výjimkou z pravidla „vyhraje novější“ je naučený filtr: posudky, které si aplikace odvodí sama (první učení
z existujících zpráv, potvrzení zprávy, která 3 dny leží na místě), **vždy prohrají s posudkem uživatele**,
i když jsou novější. Nový počítač, který se naučí dřív, než proběhne první synchronizace, tak nepřepíše ruční
učení z ostatních počítačů. Mezi dvěma ručními (nebo dvěma automatickými) posudky rozhoduje čas.

**Co soubor obsahuje.** Nastavení (kromě nastavení počítače), účty bez hesel, pravidla Spamu, Nedůležitých
a Notifikací, složky aplikace s pravidly, ToDo, Vyřešené, ruční zařazení, odložení a naučený filtr. Účty se
odkazují schránkou (přihlašovací jméno + IMAP server), složky aplikace názvem, takže místní `id` se mezi
počítači liší a nevadí to. **Naučený filtr obsahuje slova ze zpráv**, soubor je proto vždy šifrovaný.

**`export_user_data(dest, key, since=None)`**

- Zapíše soubor `dest` (vzniká jako `dest.part` a přejmenuje se, až je hotový): databáze SQLCipher
  (AES-256, HMAC každé stránky) zašifrovaná klíčem `key`. Bez klíče ho nejde přečíst ani nepozorovaně změnit.
- `since=None` exportuje všechno (i náhrobky). S kurzorem z předchozího exportu jen záznamy změněné od té doby
  (vlastní i převzaté z jiných počítačů). Vrací nový kurzor (text, uložte si ho).
- Soubor bývá malý (kilobajty až jednotky MB s naučeným filtrem). Cache pošty v něm není.

**`import_user_data(src, key)`** vrací souhrn:

```python
{"applied": 12,            # použité záznamy
 "unchanged": 340,         # tady už byly stejné nebo novější
 "skipped": [{"section": "folder_rules", "key": "…", "reason": "unknown folder"}],
 "settings": {"language": "cs"},   # změněná nastavení
 "device": "…", "app_version": "1.2.0"}            # odkud soubor je
```

- Každý záznam se ověří stejně, jako kdyby ho zadal uživatel: typy a povolené hodnoty nastavení, nenainstalovaný
  jazyk, podmínky pravidel, kategorie, server účtu (u účtu Google vždy servery Gmailu)… Neplatný záznam se
  přeskočí, ostatní se použijí.
- Záznam, který tu zatím nejde použít (pravidlo složky, která ještě nepřišla), se přeskočí a použije se při
  dalším importu, ve kterém bude. Proto občas (např. jednou denně) exportujte a importujte všechno (`since=None`).
- Když se u účtu z jiného počítače změnilo, kam nebo pod jakým jménem se přihlašuje (servery, porty,
  zabezpečení, jméno, způsob přihlášení), uložené heslo se na tomto počítači **zahodí**. Heslo se tak nikdy
  nepošle na server, který určil soubor.
- Smazaný účet se smaže i s cache. Změny se v rozhraní projeví hned, synchronizace pošty se spustí.
- Špatný klíč, poškozený soubor nebo soubor z novější verze formátu vyvolá `ctx.PluginError` a nic se nezmění.
- Import nevyvolá `user_data_changed`, `settings_changed` ani `accounts_changed`. Převzaté změny se tak
  neposílají zpátky jako vlastní. V dalším přírůstkovém exportu ale budou, takže je dostanou i další počítače.

**Klíč.** `ctx.derive_key(passphrase, salt)` odvodí klíč z hesla pro synchronizaci (scrypt, n=2^15, r=8, p=1).
Heslo si nechte zadat do pole typu `password` v nastavení pluginu. Sůl (aspoň 8 bajtů, náhodná, např.
`secrets.token_bytes(16)`) vytvořte jednou a uložte vedle synchronizovaných dat, aby ji našly všechny počítače.

### Výměna souborů při spuštění

Soubory, které má aplikace za běhu načtené (např. překlady), plugin nesmí přepsat přímo. Aplikace by je
při ukončení přepsala zpátky. Za běhu je plugin proto jen **připraví**:

```python
ctx.stage_file("languages/de.yaml", Path("…/de.yaml"))  # bajty, nebo cesta k souboru
ctx.restart()                                           # nebo nechat na příští spuštění
```

- Cesta je relativní k datové složce. Zakázané jsou databáze (`mailer.db*`, `userdata.db*`), `accounts.json`
  (obojí jen přes `import_user_data`, který každý záznam ověří), `mailer.key`, `ca-certificates.pem`, `plugins…`, `plugin-data`,
  `plugin-staging`, `webview`, soubory `*.lock` a cesty s `..` nebo absolutní.
- Připravené soubory se vymění při příštím spuštění před načtením jádra. Dosavadní soubor zůstane jako
  `<název>.bak`. Nastavení → Pluginy ukazuje, co čeká na výměnu, a nabízí restart.

### Doporučený postup pro plugin pro synchronizaci

Každý počítač má na serveru vlastní soubor (`<počítač>.nmsync`) a čte soubory ostatních. Nic se nepřepisuje,
takže dva počítače zapnuté zároveň si nepřekážejí.

```python
import json, secrets, socket

def setup(ctx):
    me = socket.gethostname()
    state_file = ctx.data_dir / "state.json"

    def remote():                        # vaše úložiště: WebDAV, sdílená složka, S3…
        ...

    def state():
        return json.loads(state_file.read_text()) if state_file.exists() else {}

    def key():
        pw = ctx.setting("passphrase")
        if not pw:
            return None
        salt = remote().read_bytes("salt")
        if salt is None:
            salt = secrets.token_bytes(16)
            remote().write_bytes("salt", salt)
        return ctx.derive_key(pw, salt)

    def sync(full=False):
        k = key()
        if k is None:
            ctx.set_status("Nastavte heslo pro synchronizaci", "error")
            return
        st = state()
        # 1) převzít změny ostatních počítačů (jen soubory, které se od minula změnily)
        for name, etag in remote().list("*.nmsync"):
            if name != f"{me}.nmsync" and (full or st.get(name) != etag):
                path = ctx.data_dir / "incoming.nmsync"
                remote().download(name, path)
                summary = ctx.import_user_data(path, k)
                ctx.log.info("%s: %s", name, summary)
                st[name] = etag
        # 2) odeslat vlastní stav (celý: soubor nahrazuje předchozí soubor tohoto počítače)
        out = ctx.data_dir / "outgoing.nmsync"
        ctx.export_user_data(out, k)
        remote().upload(out, f"{me}.nmsync")
        state_file.write_text(json.dumps(st))
        ctx.set_status("Synchronizováno", "ok")

    def safe_sync(full=False):
        try:
            sync(full)
        except Exception as e:                       # bez sítě aplikace běží dál
            ctx.log.exception("Synchronizace se nepovedla")
            ctx.set_status(f"Synchronizace se nepovedla: {e}", "error")

    @ctx.on("ready")
    def ready(event):
        ctx.run_in_background(safe_sync, True)       # ne přímo: ready má limit 60 s

    @ctx.on("user_data_changed")
    def changed(event):
        safe_sync()

    ctx.every(5 * 60, safe_sync)                     # změny z ostatních počítačů

    @ctx.action("sync_now")
    def sync_now():
        sync(full=True)
        return "Synchronizováno"
```

Na co pamatovat:

- **Celý soubor, nebo přírůstky:** v příkladu každý počítač nahrává celý svůj stav (malý soubor, nejjednodušší).
  Při velkém naučeném filtru můžete nahrávat přírůstky (`since=cursor`) jako další soubory a občas je nahradit
  celým exportem.
- **Cache pošty se nepřenáší.** Na novém počítači se pošta stáhne ze serverů, pravidla, složky aplikace, ToDo
  a další uživatelská data přijdou ze synchronizace.
- **Verze aplikace:** formát souboru je stabilní. Novější aplikace starší soubor přečte. Záznamy, kterým
  starší aplikace nerozumí (nová sekce, nové nastavení), přeskočí a použije je až po aktualizaci. Formát,
  který aplikace nezná, odmítne (`PluginError`).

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
- Data z jiného počítače jsou pro aplikaci nedůvěryhodná: `import_user_data` je dešifruje (špatný klíč nebo
  změněný soubor se odmítne), ověří každý záznam a hesla k účtům nikdy nepošle na server, který určil soubor.
- Do rozhraní aplikace se nedostane žádný kód pluginu. Texty z manifestu se vkládají jako prostý text a odkaz
  `homepage` se otevírá ve výchozím prohlížeči (jen `http`/`https`).
- Data, která plugin posílá mimo počítač, musí být šifrovaná klíčem, který zná jen uživatel. `export_user_data`
  šifruje vždy. Server pro synchronizaci k obsahu přístup nemá, vidí jen velikost souborů a čas změny.
- Pluginy se automaticky neaktualizují. Novou verzi plugin nainstaluje uživatel (nebo instalátor pluginu)
  a v Nastavení ji znovu povolí.

---

## Kompatibilita a verze rozhraní

- Rozhraní popsané v tomto dokumentu má verzi `API_VERSION = 1` (`plugins.py`). Do verze 1 mohou přibývat
  nové události, filtry, údaje událostí a metody `ctx`, existující se nemění ani neodebírají.
- Nekompatibilní změna zvýší `API_VERSION`. Plugin s `"api"` vyšším, než aplikace zná, se nenačte (stav
  `incompatible`). Pokud plugin potřebuje funkci přidanou v některé verzi aplikace, uveďte `min_app_version`.
- `ctx.app`, `ctx.database`, struktura zpráv v `messages_stored` a tabulky databáze jsou vnitřní a mohou se
  měnit s každou verzí aplikace. Formát souboru `export_user_data` je stabilní (verze formátu v souboru).
