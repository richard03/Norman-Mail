# Pluginy

Norman Mail vyhodnocuje deklarativní pravidla z manifestu JSON. Stejný formát funguje na macOS i Windows.

## Instalace a oprávnění

1. V **Nastavení → Pluginy** otevřete složku s pluginy a zkopírujte do ní adresář s manifestem `plugin.json`. Název adresáře je ID pluginu.
2. Vyberte plugin a zkontrolujte seznam požadovaných oprávnění. Potvrzením schválíte všechna uvedená oprávnění pro tuto konkrétní verzi manifestu. Pokud jste plugin přidali do složky při otevřeném seznamu, použijte **Obnovit seznam pluginů**.
3. Povolení i vypnutí se projeví v otevřené aplikaci. Když se manifest změní, nová verze vyžaduje nový souhlas. Je-li předchozí verze už načtená, používá svou schválenou kopii pravidel až do vypnutí, schválení nové verze nebo ukončení aplikace.

Nouzový režim (`--safe-mode` nebo `NORMANMAIL_SAFE_MODE=1`) ponechá všechny pluginy vypnuté pro aktuální relaci. Uložený souhlas se použije při běžném startu.

Manifesty starých Python pluginů se v seznamu zobrazí jako starší formát. Vyžadují převod na pravidla a nový souhlas. Soubory `plugin.py`, stránky HTML a dříve připravené výměny souborů se z adresářů pluginů nespouštějí ani nepřebírají. Vlastní nastavení deklarativních pluginů je uložené odděleně od hodnot starého rozhraní.

## Funkce a skupiny dat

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
| `plugin.settings` | Deklaruje vlastní textová pole a dovolí jejich využití v podmínkách. Nastavení jiných pluginů zůstává oddělené. |
| `user_data.export.<skupina>` / `user_data.import.<skupina>` | Hostitelská capability může vytvořit nebo sloučit zašifrovaný balík jen pro výslovně schválené skupiny. |
| `network.https` | Hostitelská capability může posílat omezené HTTPS požadavky na přesné originy uvedené v `network_origins`. Přesměrování se odmítají. |
| `plugin.secrets` | Hostitelská capability ukládá tajné hodnoty do odděleného prostoru pluginu v systémové klíčence. |

Události `ready` a `shutdown` jsou dostupné bez oprávnění a nepředávají žádné údaje. Každá akce v nich stále potřebuje své oprávnění.

DSL neposkytuje přímé čtení ani zápis souborů, databází nebo klíčenky, spouštění procesů ani vlastní HTML či JavaScript. Pluginy nemají přístup k heslům účtů, OAuth tokenům, tělům zpráv ani přílohám. Synchronizační funkce se poskytují pouze přes hostitelskou capability, která kontroluje souhlas manifestu při každém volání. `user_data.export.<skupina>` a `user_data.import.<skupina>` jsou samostatná oprávnění pro skupiny `accounts`, `settings`, `user_folders`, `folder_rules`, `category_rules`, `spam_rules`, `todos`, `resolved`, `marks`, `snoozes` a `bayes`. Export i import zachovávají existující šifrování a pravidla slučování aplikace. `network.https` dovoluje jen GET/POST přes HTTPS na přesný origin ze statického seznamu `network_origins`; hostitel nepovolí přesměrování ani neověřenou TLS komunikaci. `plugin.secrets` odděluje klíčenku každého pluginu. Samotné JSON pravidlo tyto metody nevolá; aplikace je zpřístupňuje nativní hostitelské integraci, kterou bude synchronizační plugin používat po převodu.

Příklad manifestu, který si vyžádá jen export a import nastavení a ToDo a přístup k jednomu serveru:

```json
{
  "id": "example-sync",
  "name": "Synchronizace",
  "version": "1.0",
  "format": "normanmail-rules",
  "api": 2,
  "permissions": [
    "user_data.export.settings", "user_data.import.settings",
    "user_data.export.todos", "user_data.import.todos",
    "network.https", "plugin.secrets"
  ],
  "network_origins": ["https://sync.example.org"]
}
```

## Formát manifestu

Následující příklad přidá vlastní hlavičku zprávám s nastavitelnou značkou v předmětu. Uložte ho jako `plugins/project-mark/plugin.json`.

```json
{
  "id": "project-mark",
  "name": "Označení projektové pošty",
  "version": "1.0",
  "format": "normanmail-rules",
  "api": 2,
  "permissions": ["plugin.settings", "mail.outgoing.read", "mail.outgoing.headers"],
  "settings": {
    "marker": {"label": "Značka v předmětu", "default": "[Projekt]"}
  },
  "rules": [
    {
      "event": "before_send",
      "when": [{"field": "subject", "op": "contains", "value": {"setting": "marker"}}],
      "actions": [{"op": "set_header", "name": "X-Project", "value": "yes"}]
    }
  ]
}
```

- Povinné údaje jsou `id`, `name`, `version`, `format` a `api`. Volitelně lze uvést `author`, `description`, `homepage` a `min_app_version`. Název, autor, popis a popisky voleb mohou být překladové slovníky, například `{"cs": "Název", "en": "Name"}`.
- Výchozí seznam oprávnění je prázdný. Neznámé oprávnění, událost, pole nebo akce a použití operace bez požadovaného oprávnění zabrání aktivaci. Při vyhodnocení aplikace zpřístupňuje jen povolená pole a znovu kontroluje oprávnění akcí.
- `rules` je seznam pravidel. Jejich `when` je volitelný seznam podmínek, které musí platit současně. `equals` srovnává text, celé číslo nebo pravdivostní hodnotu. `contains` hledá neprázdný podřetězec nebo přesný prvek v seznamu adres. Místo textové konstanty lze použít odkaz `{"setting": "id-pole"}`.
- Pole podmínek podle událostí jsou `action` a `account_id` pro `accounts_changed`, `key` pro `settings_changed`, `method`, `path` a `status` pro `api_call`, `full` pro `sync_cycle`, `account_id`, `folder`, `subject` a `sender` pro `messages_stored` a `subject`, `account_email`, `to`, `cc`, `bcc` pro `before_send`. K vyhodnocení `before_send` je potřeba alespoň jedno oprávnění z `mail.outgoing.*`. Ke čtení jeho polí je potřeba `mail.outgoing.read`.
- Akce `status`, `notify` a `reject` mají pole `text`. Akce `set_header` má pole `name` ve tvaru `X-Name` s ASCII písmeny, číslicemi a pomlčkami a textové pole `value`. Aplikace přepíše předponu `X-` na předponu pluginu. Akce `reject` a `set_header` patří pouze k `before_send`.
- Manifest má nejvýše 64 KiB, 64 pravidel, 8 podmínek a 8 akcí na pravidlo a 16 vlastních nastavení. Textové hodnoty podmínek, polí a akcí mají nejvýše 256 znaků. DSL nemá smyčky ani vyhodnocování textu jako kódu.

Aplikace si uloží SHA-256 manifestu zobrazeného při schválení. Při startu nebo aktivaci porovnává otisk bajtů, ze kterých získala pravidla i oprávnění. Z adresáře pluginu vyhodnocuje pouze manifest.
