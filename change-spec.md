Oprávnění pro pluginy nemusí mít tak velkou granularitu - pro uživatele i programátora je to nepřehledné. Uprav oprávnění takto:

nové oprávnění
- Show notifications
odpovídá oprávnění
- `ui.notifications` — Show notifications in Norman Mail


nové oprávnění:
	Synchronize with authorized servers

zahrnuje stará oprávnění:
- Derive pairing keys with scrypt
- Send HTTPS requests to approved server addresses


toto oprávnění ponech:
- Run periodically in the background


nové oprávnění:
- Export accounts settings (without credentials)
nahradí staré oprávnění:
- Export accounts (without passwords) data


nové oprávnění:
- Modify and delete accounts data
nahradí staré oprávnění:
- Import and merge accounts (without passwords) data


nové oprávnění:
- Export folder and filtering rules

zahrnuje stará oprávnění:
- Export learned filter data data
- Export category rules data
- Export folder rules data
- Export spam rules data
- Export user folders data



nové oprávnění:
- Modify and delete folder and filtering rules

zahrnuje stará oprávnění:
- Import and merge learned filter data data
- Import and merge category rules data
- Import and merge folder rules data
- Import and merge spam rules data
- Import and merge user folders data



nové oprávnění:
- Export message metadata

zahrnuje stará oprávnění:
- Export message marks data
- Export resolved tags data
- Export snoozed messages data
- Export ToDo items data



nové oprávnění:
- Modify and delete message metadata

zahrnuje stará oprávnění:
- Import and merge ToDo items data
- Import and merge message marks data
- Import and merge resolved tags data
- Import and merge snoozed messages data
- `mail.outgoing.headers` — Add custom headers to outgoing messages

nové oprávnění
- Access message metadata
zahrnuje staré oprávnění
- `mail.outgoing.read` — Outgoing message subjects, senders and all recipients



nové oprávnění:
- Export settings

je stará oprávnění:
- Export settings data



nové oprávnění:
- Modify and delete settings

je stará oprávnění:
- Import and merge settings data


nové oprávnění
- Read, store and delete plugins credentials in the system store

je staré oprávnění
- Store plugin credentials in the system credential store





Tato oprávnění by měl mít každý plugin automaticky a není třeba je komunikovat uživateli:
- Notifications when user data changes
- Show a status in the plugin settings
- Read its own settings
- Store private plugin state
- `accounts.changes` — Account change events and account IDs
- `settings.changes` — Names of changed application settings
- `app.activity` — Types and results of actions in Norman Mail
- `sync.activity` — Mail synchronisation events


Zápis v manifestu: skupina skutečně uděluje právo ke všem uvedeným funkcím, nejde jen o zjednodušení na UI. Plugin, který dnes exportuje jen pravidla složek, s novým skupinovým právem získá i uživatelské složky a naučený spamový filtr.

Migrace a nový souhlas: Migraci ani zpětnou kompatibilitu s existujícími pluginy  nepotřebujeme

Smazání účtu dnes vyžaduje, aby import zahrnoval i snoozes. Uprav aplikaci tak, aby mazání účtu snooze oprávnění nevyžadovalo - časovač snooze zůstane v systému a pokud při vyvolání zprávy tato zpráva už není dostupná, vyhodí se interní výjimka, uživateli se zpráva neobjeví ale ani mu nebudeme komunikovat žádnou chybovou hlášku.

„Synchronize with authorized servers“ znamená i odesílání a přijímání dat přes HTTPS. Součástí souhlasu je konkrétní https origin, s kterým se bude synchronizovat.



5. „Message metadata“ zahrnuje i mail.metadata, které zpřístupňuje například předmět a odesílatele. 


Oprávnění `mail.outgoing.block` úplně zruš, to smí dělat jen interní mechanismus aplikace, pluginům ji nezpřístupníme.

