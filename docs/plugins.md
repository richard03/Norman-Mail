# Pluginy WebAssembly · API 3

Norman Mail používá Wasmtime na Windows i macOS. Plugin tvoří `plugin.json` a binární `plugin.wasm` ve složce pojmenované podle `id`. Oba soubory podléhají společnému souhlasu. Změna kteréhokoli souboru vyžaduje nové schválení. Do té doby může běžet naposledy schválená kopie v paměti. Python a pravidla API 2 se zobrazí jako starší formát.

V Nastavení → Pluginy otevřete složku, zkopírujte do ní adresář pluginu a obnovte seznam. Zkontrolujte oprávnění a případné adresy serverů a zapněte plugin. Vypnutí okamžitě odebere přístup k dalším operacím a zahodí čekající události. Již zahájenou operaci může aplikace dokončit. Nouzový režim (`--safe-mode`, `NORMANMAIL_SAFE_MODE=1`) přeskočí aktivaci.

### Běh ze zdrojového kódu

Spouštěcí a sestavovací skripty nainstalují a ověří opravenou nativní knihovnu Wasmtime 51.0.2. Python balíček dodává rozhraní k této knihovně. Při ručním sestavení virtuálního prostředí po instalaci závislostí spusťte `python wasmtime_native.py`. Sestavení odmítne knihovnu bez očekávaného kontrolního součtu.


## Minimální příklad

Ve složce `hello` vytvořte `plugin.json`.

```json
{
  "id": "hello", "name": "Hello", "version": "1.0",
  "format": "normanmail-wasm", "api": 3,
  "permissions": ["ui.status"],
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

První vstup má tvar `{"event":"ready","data":{},"settings":{}}`. Výstup je jedna žádost, například `{"op":"status","text":"OK"}`. Další vstup má tvar `{"ok":true,"result":null}` nebo `{"ok":false,"error":"denied_or_invalid"}` či `operation_failed`. Stejný cyklus se opakuje až do návratu nuly. Odmítnutí odeslání událost ihned ukončí.

## Oprávnění

| Oprávnění | Zpřístupní |
|---|---|
| `accounts.changes` | `accounts_changed`: typ změny účtu (`created`, `updated`, `deleted`) a ID účtu. |
| `settings.changes` | `settings_changed`: název právě změněného nastavení aplikace. Hodnota se nepředává. |
| `app.activity` | `api_call`: HTTP metoda, šablona trasy a stavový kód úspěšné změny přes rozhraní. Šablona neobsahuje skutečná ID ani parametry požadavku. |
| `sync.activity` | `sync_cycle`: oznámení o skončené synchronizaci pošty a příznak úplného cyklu. |
| `user_data.changes` | `user_data_changed`: signál, že se změnila synchronizovatelná uživatelská data. |
| `mail.metadata` | `messages_stored`: pro každou nově uloženou zprávu předmět, první adresa odesílatele, název složky a ID účtu. |
| `mail.outgoing.read` | `before_send`: předmět, e-mail účtu a adresáti včetně skryté kopie. |
| `mail.outgoing.headers` | `set_header` v `before_send`. Přidá vlastní hlavičku s předponou `X-NormanMail-<id>.`. |
| `mail.outgoing.block` | `reject` v `before_send`. Zastaví odeslání a zobrazí uživateli důvod. |
| `ui.status` | `status`: zobrazí stav v detailu pluginu. |
| `ui.notifications` | `notify`: zobrazí oznámení v aplikaci. |
| `plugin.settings` | Deklaruje vlastní textová pole a předá jejich hodnoty modulu. Nastavení jiných pluginů zůstává oddělené. |
| `plugin.state` | Aplikace čte a zapisuje omezený JSON stav ve vlastním prostoru pluginu. |
| `user_data.export.<skupina>` / `user_data.import.<skupina>` | Aplikace může vytvořit nebo sloučit zašifrovaný balík jen pro výslovně schválené skupiny. |
| `network.https` | Aplikace může posílat omezené HTTPS požadavky na přesné originy schválené uživatelem. Přesměrování se odmítají. |
| `plugin.secrets` | Aplikace ukládá tajné hodnoty do odděleného prostoru pluginu v systémové klíčence. |
| `timer` | Pravidelná událost podle `interval_seconds` (30 až 86400 sekund). |

## Události a nastavení

V `events` uveďte jména požadovaných událostí. Hostitel předá jen pole dostupná pro udělená oprávnění.

- `ready`, `shutdown`, `timer` a `user_data_changed` mají prázdná data. Při ukončení má hostitel na dokončení všech pluginů společně nejvýše 5 sekund. Ukládejte stav průběžně.
- `action` předá `id` tlačítka z `buttons`. Popisky mohou být text nebo slovník jazyků. `settings` je slovník polí, například `{"marker":{"label":"Marker","default":"X"}}`. Uložení vyvolá `plugin_settings_changed`. Textová nastavení jsou uložena otevřeně.
- `accounts_changed` předá `action` a `account_id`, `settings_changed` předá `key`, `api_call` předá `method`, `path`, `status`, `sync_cycle` předá `full`.
- `messages_stored` předá `account_id`, `folder`, `subject`, `sender`. `before_send` s právem čtení předá `subject`, `to`, `cc`, `bcc`, `account_email`.
- `network_origin_changed` předá `origin` a `allowed`. Manifest může uvést pole `network_origins` s přesnými HTTPS originy bez cesty. Další origin si modul vyžádá operací `request_origin`.

### Jednorázové vstupy akcí

Volitelný objekt `action_inputs` určuje pole pro konkrétní tlačítko. Například `{"connect":{"code":{"cs":"Párovací kód","en":"Pairing code"}}}` přidá k tlačítku `connect` maskované pole. Každá akce může mít až čtyři povinné hodnoty, každou nejvýše 256 znaků. Aplikace po odeslání formulář vyčistí a zpřístupní hodnoty jen v `data.values` odpovídající události `action`. Hodnoty se nepřidávají k nastavení ani k odpovědi rozhraní. Čekající vstup po 60 sekundách vyprší. Modul zodpovídá za to, kam hodnoty odešle a zda je použije při dalších operacích.

## Operace

- `status`, `notify`, `reject` přijímají `text`, `set_header` přijímá `name` ve tvaru `X-Name` a `value`. Synchronní `before_send` dovoluje pouze tyto čtyři operace. Hlavičky a odmítnutí jsou dostupné jen zde. Chyba běhu filtru s právem blokovat zastaví odeslání.
- `load_state` vrátí objekt, `save_state` uloží objekt `value` atomicky (1 MiB). `set_secret` ukládá řetězec `value` pod `name`, `get_secret` ho vrací a `delete_secret` jej odstraní. Klíčenka je oddělená podle ID pluginu. Modul s právem `plugin.secrets` může číst vlastní tajné údaje. `random` vrací 32 náhodných bajtů v hexadecimálním zápisu.
- `request_origin` přijme `url` a vrátí true pro už schválený origin, jinak požádá uživatele o schválení v detailu pluginu. Povolení platí pro celé schéma, hostitele a port.
- `https` přijímá `method` (GET, POST), `url`, volitelně `headers` a textové `body`. Přesměrování jsou zakázána. Výsledek obsahuje HTTP `status` a textové `body` do 512 KiB. Při `download:true` uloží úspěšnou odpověď do jediného dočasného binárního bufferu události a vrátí `size`, `sha256` a `status`. Pro odeslání části bufferu zadejte místo `body` bajtový `offset` a `size`.
- `export` a `import` vyžadují pole `sections` a `key` se jménem hodnoty v klíčence obsahující 32 bajtů v hexadecimálním zápisu. Export přijme volitelný kurzor `since` pro stejné skupiny, nahradí buffer šifrovaným balíkem a vrátí `cursor`, `size` a `sha256`. Import sloučí povolené skupiny z bufferu a vrátí počty `applied`, `unchanged`, `skipped`. Smazání složky vyžaduje také `folder_rules` a `bayes`, smazání účtu také `snoozes`.
- Skupiny jsou `accounts`, `settings`, `user_folders`, `folder_rules`, `category_rules`, `spam_rules`, `todos`, `resolved`, `marks`, `snoozes` a `bayes`. Přenos účtů vynechává hesla a OAuth tokeny.

- `scrypt` potřebuje oprávnění `crypto.scrypt`. Přijímá textové hodnoty `password` a `salt` (alespoň osm bajtů). Odvodí 96 bajtů v hexadecimálním zápisu s parametry N=32768, r=8, p=1. Je dostupná jednou na událost na pozadí a aplikace požadavky zpracovává postupně.

## Limity

Modul má nejvýše 4 MiB, lineární paměť 32 MiB. Jedna událost má rozpočet 10 milionů jednotek Wasmtime fuel, 256 kroků, 2 MiB na JSON zprávu a 8 MiB v součtu. Aplikace kontroluje čas před každou operací (60 sekund), omezuje velikost balíku i jednotlivého přenosu na 64 MiB a součet HTTP těl na 128 MiB. Limity serveru zohledňuje plugin. Události na pozadí běží postupně ve frontě nejvýše 128 položek na plugin. Filtr odeslání běží samostatně.
