# Pluginy WebAssembly · API 4

Norman Mail používá Wasmtime na Windows i macOS. Plugin tvoří `plugin.json` a binární `plugin.wasm` ve složce pojmenované podle `id`. Oba soubory podléhají společnému souhlasu. Změna kteréhokoli souboru vyžaduje nové schválení. Do té doby může běžet naposledy schválená kopie v paměti. Python a pravidla API 2 se zobrazí jako starší formát.

V Nastavení → Pluginy otevřete složku, zkopírujte do ní adresář pluginu a obnovte seznam. Zkontrolujte oprávnění a případné adresy serverů a zapněte plugin. Vypnutí okamžitě odebere přístup k dalším operacím a zahodí čekající události. Již zahájenou operaci může aplikace dokončit. Nouzový režim (`--safe-mode`, `NORMANMAIL_SAFE_MODE=1`) přeskočí aktivaci.

### Běh ze zdrojového kódu

Spouštěcí a sestavovací skripty nainstalují a ověří opravenou nativní knihovnu Wasmtime 51.0.2. Python balíček dodává rozhraní k této knihovně. Při ručním sestavení virtuálního prostředí po instalaci závislostí spusťte `python wasmtime_native.py`. Sestavení odmítne knihovnu bez očekávaného kontrolního součtu.


## Minimální příklad

Ve složce `hello` vytvořte `plugin.json`.

```json
{
  "id": "hello", "name": "Hello", "version": "1.0",
  "format": "normanmail-wasm", "api": 4,
  "events": ["ready", "action"],
  "buttons": {"hello": {"cs": "Pozdravit", "en": "Say hello"}}
}
```

Uložte následující modul do `hello.wat`. Na první volání vrátí požadavek na zobrazení stavu, na druhé ukončí událost.

```wat
(module
  (memory (export "memory") 2)
  (data (i32.const 0) "{\"op\":\"status\",\"text\":\"Hello\"}")
  (global $done (mut i32) (i32.const 0))
  (func (export "nm_alloc") (param i32) (result i32) i32.const 1024)
  (func (export "nm_step") (param i32 i32) (result i64)
    global.get $done
    if (result i64) i64.const 0
    else i32.const 1 global.set $done i64.const 30
    end))
```

V prostředí Pythonu se závislostmi aplikace spusťte ve složce příkladu

```sh
python -c "from pathlib import Path; import wasmtime; Path('plugin.wasm').write_bytes(wasmtime.wat2wasm(Path('hello.wat').read_text()))"
```

## Rozhraní modulu

Použijte binární core Wasm32 bez importů včetně WASI. Pro každou událost vznikne nová instance. Hostitel zavolá `nm_alloc(len: i32) -> i32` a na vrácenou adresu v exportované `memory` zapíše `len` bajtů JSON v UTF-8. Volání `nm_step(ptr: i32, len: i32) -> i64` vrátí nulu pro konec, jinak adresu výstupního JSON v horních 32 bitech a délku v dolních 32 bitech. Modul spravuje oba buffery a smí je při dalším volání znovu použít.

První vstup má tvar `{"event":"ready","data":{},"settings":{}}`. Výstup je jedna žádost, například `{"op":"status","text":"OK"}`. Další vstup má tvar `{"ok":true,"result":null}` nebo `{"ok":false,"error":"denied_or_invalid"}` či `operation_failed`. Stejný cyklus se opakuje až do návratu nuly.

## Oprávnění

| Oprávnění manifestu | Rozsah |
|---|---|
| `ui.notifications` | Zobrazovat oznámení |
| `server.sync` | Synchronizovat se schválenými servery |
| `timer` | Pravidelně spouštět na pozadí |
| `accounts.export` | Exportovat nastavení účtů (bez přihlašovacích údajů) |
| `accounts.modify` | Měnit a mazat údaje účtů |
| `rules.export` | Exportovat složky a pravidla filtrování |
| `rules.modify` | Měnit a mazat složky a pravidla filtrování |
| `messages.export` | Exportovat metadata zpráv |
| `messages.modify` | Měnit a mazat metadata zpráv |
| `messages.access` | Číst metadata zpráv |
| `settings.export` | Exportovat nastavení |
| `settings.modify` | Měnit a mazat nastavení |
| `plugin.secrets` | Číst, ukládat a mazat vlastní přihlašovací údaje pluginu v systémové klíčence |

Skupina `rules` zahrnuje složky, jejich pravidla, pravidla kategorií a spamu i naučený filtr. Export a import skupiny `messages` pracují s příznaky, odloženími, úkoly a vyřešenými tagy. `messages.modify` dovoluje také přidat vlastní hlavičku odchozí zprávy. `messages.access` zpřístupňuje metadata příchozích zpráv a odchozí předmět, účet a adresáty včetně skryté kopie.

Vlastní nastavení, stav a stavový text jsou dostupné automaticky. V `events` lze bez zvláštního oprávnění odebírat `accounts_changed`, `settings_changed`, `plugin_settings_changed`, `api_call`, `sync_cycle` a `user_data_changed`.

## Události a nastavení

V `events` uveďte jména požadovaných událostí. Hostitel předá jen pole dostupná pro udělená oprávnění.

- `ready`, `shutdown`, `timer` a `user_data_changed` mají prázdná data. Při ukončení má hostitel na dokončení všech pluginů společně nejvýše 5 sekund. Ukládejte stav průběžně.
- `action` předá `id` tlačítka z `buttons`. Popisky mohou být text nebo slovník jazyků. `settings` je slovník polí, například `{"marker":{"label":"Marker","default":"X"}}`. Uložení vyvolá `plugin_settings_changed`. Textová nastavení jsou uložena otevřeně.
- `accounts_changed` předá `action` a `account_id`, `settings_changed` předá `key`, `api_call` předá `method`, `path`, `status`, `sync_cycle` předá `full`.
- `messages_stored` předá `account_id`, `folder`, `subject`, `sender`. `before_send` s právem čtení předá `subject`, `to`, `cc`, `bcc`, `account_email`.
- `network_origin_changed` předá `origin` a `allowed`. Plugin uvádí adresy svých serverů v manifestu v poli `network_origins` jako přesné HTTPS originy bez cesty.

### Jednorázové vstupy akcí

Volitelný objekt `action_inputs` určuje až čtyři pole pro konkrétní tlačítko. Například `{"connect":{"code":{"cs":"Párovací kód","en":"Pairing code"}}}` přidá k tlačítku `connect` maskované pole. Pro další typy použijte objekt s `type` a `label`. Popisky mohou být text nebo slovník překladů.

| `type` | Prvek | Hodnota v události |
|---|---|---|
| `text`, `password` | Jednořádkové nebo maskované pole | Text do 256 znaků |
| `textarea` | Víceřádkové pole | Text do 4096 znaků |
| `number` | Číselné pole | Číslo v rozsahu ±(2⁵³ − 1) |
| `checkbox`, `switch` | Zaškrtávátko nebo přepínač | `true` nebo `false` |
| `select`, `radio` | Rozbalovací seznam nebo výběr jedné možnosti | Klíč vybrané možnosti z objektu `options` |
| `file` | Výběr jednoho souboru do 64 KiB | Objekt `{"name":"data.txt","base64":"YWJj"}` |

U `select` a `radio` přidejte `options` s jednou až šestnácti možnostmi. Například `{"type":"radio","label":"Formát","options":{"text":"Text","json":"JSON"}}`. Akce může obsahovat jeden výběr souboru. Plugin dostane název a obsah vybraného souboru bez místní cesty.

Aplikace po odeslání formulář vyčistí a zpřístupní hodnoty jen v `data.values` odpovídající události `action`. Hodnoty se nepřidávají k nastavení ani k odpovědi rozhraní. Čekající vstup po 60 sekundách vyprší.

### Záložky a nabídky akcí

Volitelný objekt `action_groups` seskupuje akce v detailu pluginu. Každá skupina má `type` (`tab` nebo `menu`), popisek `label` a pole `actions` s ID akcí z `buttons`. Akce bez skupiny se zobrazí samostatně. Každá akce může být v jedné skupině. Rozložení respektuje `action_visibility` a skupiny bez viditelných akcí se skryjí.

```json
{
  "action_groups": {
    "import": {"type":"tab","label":"Import","actions":["load"]},
    "export": {"type":"menu","label":"Export","actions":["save","preview"]}
  }
}
```

### Dialog po akci

V reakci na kliknutí může plugin odeslat jednu operaci `dialog`. Po úspěšném dokončení akce aplikace zobrazí název pluginu, dodaný obsah a tlačítko **Zavřít**. Dialog vykresluje aplikace z deklarovaných prvků.

```json
{
  "op": "dialog",
  "title": {"cs": "Výsledek", "en": "Result"},
  "items": [
    {"type": "text", "text": "Operace dokončena."},
    {"type": "code", "text": "ABCDE-FGHJK"},
    {"type": "separator"},
    {"type": "text_field", "label": "Adresa serveru", "value": "https://example.cz"}
  ]
}
```

`items` obsahuje 1 až 12 prvků. `text` zobrazí odstavec, `code` zvýrazní krátkou hodnotu, `separator` vytvoří vodorovný oddělovač a `text_field` zobrazí pole s hodnotou určenou ke čtení a kopírování. Nadpis, popisky a texty mohou mít překlady. Pro editovatelný vstup použijte `action_inputs`.

Prvek `{"type":"file","file":{"name":"data.txt","base64":"YWJj"}}` přidá tlačítko **Uložit** pro jeden soubor do 64 KiB. V desktopové aplikaci uživatel vybere cílovou cestu v systémovém dialogu. Vývojový server použije stažení v prohlížeči.

Volitelné `confirm` změní dialog na potvrzení s volbami **Pokračovat** a **Zrušit**. Například `{"action":"apply","label":"Použít","cancel_action":"discard","cancel_label":"Zahodit"}` spustí při potvrzení akci `apply` a při zrušení akci `discard`. Povinné je pouze `action`. Odkázaná ID (nejvýše 16 na plugin) deklarujte v manifestu v poli `dialog_actions`, odděleně od obyčejných tlačítek. Výsledek dorazí jednou jako nová událost `action` s příslušným ID a prázdným `values`. Volbu lze odeslat do deseti minut od doručení dialogu.

### Viditelnost akcí

Volitelný objekt `action_visibility` přepíná akce podle uloženého stavu pluginu. Obsahuje `state_key` (klíč v objektu stavu) a seznamy ID tlačítek `when_empty` a `when_set`. Druhý seznam platí, když daný klíč obsahuje neprázdný řetězec. Volitelný `when_set_message` zobrazuje v tomto stavu text nebo lokalizované potvrzení nad tlačítky. Aplikace načte stav při aktivaci a změní nabídku až po úspěšném `save_state`. Skryté akce nelze odeslat.

## Operace

- V `before_send` jsou dostupné `status`, `notify` a `set_header`. První dvě operace přijímají `text`. Hlavička vyžaduje `name` ve tvaru `X-Name` a `value`.
- `load_state` vrátí objekt, `save_state` uloží objekt `value` atomicky (1 MiB). `set_secret` ukládá řetězec `value` pod `name`, `get_secret` ho vrací a `delete_secret` jej odstraní. Klíčenka je oddělená podle ID pluginu. Modul s právem `plugin.secrets` může číst vlastní tajné údaje. `random` vrací 32 náhodných bajtů v hexadecimálním zápisu.
- `request_origin` přijme `url` a vrátí true pro už schválený origin. U ostatních originů zaznamená žádost o schválení a vrátí false. Pro běžnou konfiguraci serverů použijte `network_origins` v manifestu. Povolení platí pro celé schéma, hostitele a port.
- `https` přijímá `method` (GET, POST), `url`, volitelně `headers` a textové `body`. Přesměrování jsou zakázána. Výsledek obsahuje HTTP `status` a textové `body` do 512 KiB. Při `download:true` uloží úspěšnou odpověď do jediného dočasného binárního bufferu události a vrátí `size`, `sha256` a `status`. Pro odeslání části bufferu zadejte místo `body` bajtový `offset` a `size`.
- `export` a `import` vyžadují pole `sections` a `key` se jménem hodnoty v klíčence obsahující 32 bajtů v hexadecimálním zápisu. Export přijme volitelný kurzor `since` pro stejné skupiny, nahradí buffer šifrovaným balíkem a vrátí `cursor`, `size` a `sha256`. Import sloučí povolené skupiny z bufferu a vrátí počty `applied`, `unchanged`, `skipped`. Smazání složky vyžaduje také `folder_rules` a `bayes`.
- Skupiny jsou `accounts`, `settings`, `user_folders`, `folder_rules`, `category_rules`, `spam_rules`, `todos`, `resolved`, `marks`, `snoozes` a `bayes`. Přenos účtů vynechává hesla a OAuth tokeny.

- `scrypt` potřebuje oprávnění `server.sync`. Přijímá textové hodnoty `password` a `salt` (alespoň osm bajtů). Odvodí 96 bajtů v hexadecimálním zápisu s parametry N=32768, r=8, p=1. Je dostupná jednou na událost na pozadí a aplikace požadavky zpracovává postupně.

## Limity

Modul má nejvýše 4 MiB, lineární paměť 32 MiB. Jedna událost má rozpočet 10 milionů jednotek Wasmtime fuel, 256 kroků, 2 MiB na JSON zprávu a 8 MiB v součtu. Aplikace kontroluje čas před každou operací (60 sekund), omezuje velikost balíku i jednotlivého přenosu na 64 MiB a součet HTTP těl na 128 MiB. Limity serveru zohledňuje plugin. Události na pozadí běží postupně ve frontě nejvýše 128 položek na plugin. Filtr odeslání běží samostatně.
