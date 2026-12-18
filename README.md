# Lamela pasūtījumu sync

lamela.lv pasūtījumi no veikala API nonāk Google tabulā. Katrā rindā redzams, kas
pirka, ko, par cik un no kurienes pircējs atnāca (reklāma, Google meklēšana, sociālie
tīkli, tiešs apmeklējums).

## Kā tas darbojas

- GitHub Actions darbplūsma `sync.yml` palaiž `sync.py`.
- Darbplūsmu plānoti ik 15 min palaiž Cloudflare Workeris. GitHub grafiks (8., 23., 38.
  un 53. minūtē) ir rezerve. Abi palaidēji var kavēties, tāpēc precīzs intervāls nav
  garantēts.
- Viens cikls:
  1. Nolasa tabulā esošos ID un kursoru no lapas `_sync`.
  2. Ielādē no API jaunos pasūtījumus un tos, kas mainīti kopš kursora (ar 15 min
     pārklājumu). Visu ielādē pirms jebkāda ieraksta: ja API neatbild, tabula netiek
     aiztikta.
  3. Visas izmaiņas ieraksta ar vienu Google Sheets pieprasījumu: mainītās rindas
     pārraksta savā vietā, pasūtījumu pārvieto uz otru lapu, ja mainījies statuss,
     jaunos ieliek augšā, dublikātus dzēš, rindas sakārto pēc ID (jaunākie augšā).
  4. Tikai pēc veiksmīga ieraksta pārbīda kursoru. Ja cikls pārtrūkst, nākamais tās
     pašas izmaiņas ielādē vēlreiz.
- Pēc īslaicīgām kļūdām (429, 5xx, tīkla kļūdas) pieprasījumu atkārto līdz 3 reizēm.
  Ja ieraksta atbilde pazūd, cikls vispirms pārbauda, vai ieraksts jau notika, un
  tikai tad atkārto.

## Lapas

| Lapa | Saturs |
|---|---|
| Pasūtījumi | Noformētie: statuss `settled`, `payment_on_spot` vai `payment_by_invoice`, un pasūtījums nav dzēsts |
| Nenoformēti | Viss pārējais: neapmaksāti, neizdevušies, pamesti un dzēsti mēģinājumi |
| _sync (slēpta) | Pēdējā atjauninājuma laiks, API kursors un noformējuma versija |

## Kolonnas

| Kolonna | Avots API |
|---|---|
| Datums | `created_at`, Rīgas laikā |
| Vārds, uzvārds; E-pasts | `customer` |
| Preces; Daudzums | `items` |
| Summa ar PVN | `totals.with_vat` (samaksātā summa) |
| Source; Tips; Kampaņa; Landing URL | `source.last` (ja tā nav, `source.first`). Tips: Reklāma, Organiski, Cits vai Tiešā |
| Pirmais avots | `source.first`, piemēram, „google (reklāma)” |
| Dienas no pirmās vizītes | no `source.first.ts` līdz `created_at` |
| Nr.; Uzņēmums; Reģ. nr. | `order_nr`, `customer.company_name`, `customer.reg_no` |
| Summa bez PVN; Piegāde (EUR); Atlaide (EUR); Kupons | `totals`, `coupon` |
| Statuss; Piegādes veids; Valsts | `status`, `deleted`, `shipping` |
| Reklāmas ID; Ierīce | klikšķa ID no saites, `source.user_agent` |
| ID (slēpta) | `id`, pēc kura sync atpazīst rindu |

Ja pasūtījumam nav avota datu, Source, Tips un Pirmais avots ir „nav datu” (tas nav
tas pats, kas „Tiešā”). Kolonnu saraksts ir vienā vietā: `COLUMNS` failā `sync.py`.

## Kas jāzina tabulas lietotājam

- Sync rindas atpazīst pēc slēptās ID kolonnas un pārraksta tās pilnībā. Ja rindā
  kaut ko maini ar roku, izmaiņas tiks pārrakstītas, tiklīdz šis pasūtījums veikalā
  mainīsies.
- Savām piezīmēm izmanto kolonnas pa labi no ID kolonnas. Tās paliek pie savas rindas,
  bet pazūd, ja pasūtījums pāriet uz otru lapu.
- Ar roku izdzēsta rinda atpakaļ neatgriežas, kamēr pasūtījums nemainās.
- Galvenes rindu nemaini: ja galvene atšķiras no gaidītās, nākamais cikls ielādē
  visus pasūtījumus un pārraksta visas rindas. Galvene un lapa `_sync` ir aizsargātas
  ar brīdinājumu.

## Sargi

Klusi apstājies sync izskatās tieši tāpat kā „jaunu pasūtījumu nav”, tāpēc ir divi
sargi dažādos plānotājos, un katrs uzrauga otru:

- Workeris ziņo Telegram, ja pēdējais veiksmīgais sync ir vecāks par 45 min.
- `sargs.py` katrā darbplūsmas palaidienā ziņo, ja vairāk nekā 45 min nav bijis
  neviena Workera palaidiena.

Atkārtots ziņojums par to pašu problēmu tiek sūtīts ne biežāk kā reizi 6 stundās.

## Iestatījumi (GitHub secrets)

| Nosaukums | Kas tas ir |
|---|---|
| `LAMELA_ORDERS_API_TOKEN` | Veikala API tokens |
| `LAMELA_API_URL` | Veikala API adrese |
| `GSA_JSON` | Google servisa konta atslēga (konts ir tabulas redaktors) |
| `SHEET_ID` | Tabulas ID |
| `TG_BOT_TOKEN`, `TG_CHAT_ID` | Kur sūtīt sarga ziņojumus; `TG_CHAT_ID` ir `čats` vai `čats:tēma` |

Repozitorijs ir publisks, tāpēc darbplūsmas žurnālu var redzēt jebkurš. Žurnālā
nonāk tikai skaitļi un laiki: nav vārdu, e-pastu, pasūtījumu numuru, adrešu un tokenu.

Publiskā repozitorijā GitHub izslēdz grafikā plānotās darbplūsmas, ja 60 dienas nav
neviena commit. Workeris to pamana, kad palaišana neizdodas, un darbplūsmu ieslēdz
no jauna.

## Testi

```bash
python3 -m unittest discover -s tests -v
```

Testi strādā bez tīkla. Testu dati ir izdomāti.
